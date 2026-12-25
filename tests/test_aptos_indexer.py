"""AptosIndexerSource のテスト（HTTP はモック）

Aptos ウォレット取引の分類ロジックとアドレス正規化を検証する。
"""
import json
from decimal import Decimal

import httpx
import pytest

import crypto_summary.sources.aptos.indexer as indexer_mod
from crypto_summary.core.models import TxType
from crypto_summary.sources.aptos.indexer import (
    AptosIndexerSource,
    _APT_FA_ADDRESS,
    _PAGE_SIZE,
    _masked_key,
    normalize_address,
)

# 先頭ゼロを含むアドレス（短縮表記との差が出るもの）
WALLET_SHORT = "0xaabbccddaabbccddaabbccddaabbccddaabbccddaabbccddaabbccddaabbccd"
WALLET = "0x0aabbccddaabbccddaabbccddaabbccddaabbccddaabbccddaabbccddaabbccd"

APT_COIN = "0x1::aptos_coin::AptosCoin"
USDC = "0xbae207659db88bea0cbead6da0ed00aac12edcdda169e591cd41c94180b46f3b"
SPAM = "0xdeadbeef00000000000000000000000000000000000000000000000000000001"

_TS = "2026-08-18T23:17:53"


class FakeAptos(AptosIndexerSource):
    """HTTP を伴うメソッドをすべてモックするテスト用サブクラス。

    pages: このウォレットが owner のアクティビティ（ページ単位）
    account_versions: account_transactions が返す version
    gas_rows: version → ガス代の行（他人が送信した取引の分）
    sig_types: version → 署名種別。None なら問い合わせた version はすべて通常署名
    originals: version → 取引原本（dict）か、取得時に投げる例外
    """

    def __init__(self, pages: list[list[dict]], wallet: str = WALLET, *,
                 account_versions=(), gas_rows=None, sig_types=None,
                 originals=None, own_wallets=None, source_id="aptos"):
        super().__init__(source_id, wallet, own_wallets=own_wallets)
        self._pages = list(pages)
        self.drained: list[int] = []
        self._account = list(account_versions)
        self._gas_by_version = dict(gas_rows or {})
        self._sig_types = sig_types
        self._originals = dict(originals or {})
        self.calls: list[tuple] = []

    def _request(self, from_version):
        return self._pages.pop(0) if self._pages else []

    def _drain_version(self, version):
        self.drained.append(version)
        return []

    def _account_versions(self):
        self.calls.append(("account",))
        return list(self._account)

    def _gas_rows(self, versions):
        self.calls.append(("gas_rows", tuple(versions)))
        return [self._gas_by_version[v] for v in versions if v in self._gas_by_version]

    def _signature_types(self, versions):
        self.calls.append(("sig", tuple(versions)))
        if self._sig_types is None:
            return {v: "ed25519_signature" for v in versions}
        return {v: self._sig_types[v] for v in versions if v in self._sig_types}

    def _fetch_original(self, version):
        self.calls.append(("original", version))
        found = self._originals.get(version)
        if found is None:
            raise RuntimeError("Ledger version has been pruned")
        if isinstance(found, Exception):
            raise found
        return found


def _act(version, event_index, asset, amount, kind, *, symbol, decimals,
         name=None, gas=False, refund=0, entry="0x1::aptos_account::transfer",
         owner=None, payer=None):
    return {
        "transaction_version": version,
        "event_index": event_index,
        "owner_address": owner or WALLET,
        "asset_type": asset,
        "amount": amount,
        "type": kind,
        "is_gas_fee": gas,
        "gas_fee_payer_address": payer,
        "storage_refund_amount": refund,
        "entry_function_id_str": entry,
        "transaction_timestamp": _TS,
        "metadata": {"symbol": symbol, "name": name or symbol, "decimals": decimals},
    }


def _deposit(version, idx, asset, amount, **kw):
    return _act(version, idx, asset, amount, "0x1::fungible_asset::Deposit", **kw)


def _withdraw(version, idx, asset, amount, **kw):
    return _act(version, idx, asset, amount, "0x1::fungible_asset::Withdraw", **kw)


def _gas(version, octas, refund=0, *, owner=None, payer=None, entry=None):
    """ガス代の行。Indexer は owner_address に送信元、支払者は gas_fee_payer_address。"""
    kw = {"entry": entry} if entry else {}
    return _act(version, -1, APT_COIN, octas, "0x1::aptos_coin::GasFeeEvent",
                symbol="APT", name="Aptos Coin", decimals=8, gas=True, refund=refund,
                owner=owner, payer=payer, **kw)


# ── アドレス正規化 ───────────────────────────────────────────────────

def test_normalize_pads_short_address():
    """短縮表記のアドレスは Indexer 保存形式（0x + 64桁）にゼロ埋めされる。"""
    assert normalize_address(WALLET_SHORT) == WALLET
    assert len(normalize_address("0x1")) == 66


def test_normalize_accepts_missing_prefix_and_uppercase():
    assert normalize_address("0xABCD") == "0x" + "0" * 60 + "abcd"
    assert normalize_address("ABCD") == "0x" + "0" * 60 + "abcd"


def test_normalize_rejects_non_hex():
    with pytest.raises(ValueError):
        normalize_address("SoLaNaAddress")
    with pytest.raises(ValueError):
        normalize_address("0x")


def test_constructor_normalizes_wallet():
    assert AptosIndexerSource("aptos", WALLET_SHORT).wallet == WALLET


# ── USDC 受取・送出 ─────────────────────────────────────────────────

def test_usdc_deposit():
    """USDC を受け取った場合は DEPOSIT になる（小数6桁で換算）。"""
    src = FakeAptos([[
        _deposit(100, 5, USDC, 3_999_838, symbol="USDC", decimals=6),
    ]])
    txs = src.fetch_all(record_gas=True)
    assert len(txs) == 1
    tx = txs[0]
    assert tx.type is TxType.DEPOSIT
    assert tx.received_asset == "USDC"
    assert tx.received_amount == Decimal("3.999838")
    assert tx.tx_hash == "100"
    assert tx.label == "transfer"


def test_usdc_withdraw_with_gas():
    """USDC 送出はガス（APT）と本体の 2 件になる。"""
    src = FakeAptos([[
        _withdraw(101, 0, USDC, 1_500_000, symbol="USDC", decimals=6),
        _gas(101, 6_300),
    ]])
    txs = src.fetch_all(record_gas=True)
    assert len(txs) == 2
    fee = next(t for t in txs if t.type is TxType.FEE)
    body = next(t for t in txs if t.type is TxType.WITHDRAW)
    assert fee.fee_asset == "APT"
    assert fee.fee_amount == Decimal("0.000063")
    assert body.sent_asset == "USDC"
    assert body.sent_amount == Decimal("1.5")


def test_no_gas_option_drops_fee():
    src = FakeAptos([[
        _withdraw(101, 0, USDC, 1_500_000, symbol="USDC", decimals=6),
        _gas(101, 6_300),
    ]])
    txs = src.fetch_all(record_gas=False)
    assert [t.type for t in txs] == [TxType.WITHDRAW]


def test_gas_is_net_of_storage_refund():
    """ガス代はストレージ返金を差し引いた正味を記録する。"""
    src = FakeAptos([[_gas(102, 100_000, refund=40_000)]])
    txs = src.fetch_all(record_gas=True)
    assert len(txs) == 1
    assert txs[0].fee_amount == Decimal("0.0006")


# ── APT（Coin v1 / FA v2 の統合）────────────────────────────────────

def test_apt_fa_and_coin_types_merge_into_one_symbol():
    """APT は FA アドレスでも Coin 型でも同じ APT として扱う。

    転送は FA(0x…0a)、ガスは Coin 型で来るのが実際の Indexer の形。
    """
    src = FakeAptos([[
        _deposit(200, 1, _APT_FA_ADDRESS, 507_000, symbol="APT",
                 name="Aptos Coin", decimals=8),
        _gas(200, 6_300),
    ]])
    txs = src.fetch_all(record_gas=True)
    assert {t.type for t in txs} == {TxType.DEPOSIT, TxType.FEE}
    dep = next(t for t in txs if t.type is TxType.DEPOSIT)
    assert dep.received_asset == "APT"
    assert dep.received_amount == Decimal("0.00507")


def test_self_transfer_nets_to_zero():
    """同一ウォレット内の出入りは相殺され、ガスだけが残る。"""
    src = FakeAptos([[
        _withdraw(201, 0, _APT_FA_ADDRESS, 1, symbol="APT", decimals=8),
        _deposit(201, 1, _APT_FA_ADDRESS, 1, symbol="APT", decimals=8),
        _gas(201, 37_400),
    ]])
    txs = src.fetch_all(record_gas=True)
    assert [t.type for t in txs] == [TxType.FEE]


# ── スワップ・複合 ──────────────────────────────────────────────────

def test_swap_becomes_trade():
    """1送出 + 1受取 は TRADE（swap）になる。"""
    src = FakeAptos([[
        _withdraw(300, 0, _APT_FA_ADDRESS, 100_000_000, symbol="APT", decimals=8,
                  entry="0x1c32::panora_swap::router_entry"),
        _deposit(300, 5, USDC, 4_000_000, symbol="USDC", decimals=6,
                 entry="0x1c32::panora_swap::router_entry"),
    ]])
    txs = src.fetch_all(record_gas=False)
    assert len(txs) == 1
    tx = txs[0]
    assert tx.type is TxType.TRADE
    assert tx.label == "swap"
    assert tx.sent_asset == "APT"
    assert tx.sent_amount == Decimal("1")
    assert tx.received_asset == "USDC"
    assert tx.received_amount == Decimal("4")


def test_multi_out_is_lp_add():
    src = FakeAptos([[
        _withdraw(301, 0, _APT_FA_ADDRESS, 100_000_000, symbol="APT", decimals=8),
        _withdraw(301, 1, USDC, 4_000_000, symbol="USDC", decimals=6),
    ]])
    txs = src.fetch_all(record_gas=False)
    assert len(txs) == 2
    assert all(t.type is TxType.TRANSFER and t.label == "lp_add" for t in txs)


def test_multi_in_is_lp_remove():
    src = FakeAptos([[
        _deposit(302, 0, _APT_FA_ADDRESS, 100_000_000, symbol="APT", decimals=8),
        _deposit(302, 1, USDC, 4_000_000, symbol="USDC", decimals=6),
    ]])
    txs = src.fetch_all(record_gas=False)
    assert len(txs) == 2
    assert all(t.type is TxType.TRANSFER and t.label == "lp_remove" for t in txs)


def test_mixed_multi_flows_recorded_individually():
    """複数送出 + 複数受取 は資産ごとに個別記録する。"""
    src = FakeAptos([[
        _withdraw(303, 0, _APT_FA_ADDRESS, 100_000_000, symbol="APT", decimals=8),
        _withdraw(303, 1, USDC, 4_000_000, symbol="USDC", decimals=6),
        _deposit(303, 2, "0xaaa", 1_000_000, symbol="USDT", decimals=6),
        _deposit(303, 3, "0xbbb", 2_000_000, symbol="THL", decimals=6),
    ]])
    txs = src.fetch_all(record_gas=False)
    assert sorted(t.label for t in txs) == [
        "token_in", "token_in", "token_out", "token_out"]


# ── 除外ルール ──────────────────────────────────────────────────────

def test_spam_token_is_skipped():
    """URL / 宣伝文句を含むトークンは取り込まない。"""
    src = FakeAptos([[
        _deposit(400, 0, SPAM, 1_000_000, symbol="CLAIM", decimals=6,
                 name="Claim at https://evil.example/"),
    ]])
    assert src.fetch_all(record_gas=False) == []


def test_non_ascii_token_is_skipped():
    src = FakeAptos([[
        _deposit(401, 0, SPAM, 1_000_000, symbol="USDС", decimals=6),  # 'С' はキリル文字
    ]])
    assert src.fetch_all(record_gas=False) == []


def test_unknown_decimals_is_skipped():
    """小数桁が分からない資産は数量を確定できないので取り込まない。"""
    rec = _deposit(402, 0, "0xccc", 1_000_000, symbol="???", decimals=6)
    rec["metadata"] = None
    src = FakeAptos([[rec]])
    assert src.fetch_all(record_gas=False) == []


def test_symbol_is_uppercased():
    """Aptos ネイティブ Tether の "USDt" は USDT に寄せる（取引所側と揃える）。"""
    src = FakeAptos([[
        _deposit(405, 0, "0x357b", 55_000_000, symbol="USDt", name="Tether USD",
                 decimals=6),
    ]])
    txs = src.fetch_all(record_gas=False)
    assert txs[0].received_asset == "USDT"
    assert txs[0].received_amount == Decimal("55")


def test_missing_symbol_falls_back_to_short_asset_type():
    """シンボルだけ空なら asset_type の短縮形で名付けて数量は活かす。"""
    rec = _deposit(403, 0, "0x" + "c" * 64, 1_000_000, symbol="", decimals=6)
    rec["metadata"] = {"symbol": "", "name": "", "decimals": 6}
    txs = FakeAptos([[rec]]).fetch_all(record_gas=False)
    assert len(txs) == 1
    assert "…" in txs[0].received_asset
    assert txs[0].received_amount == Decimal("1")


def test_balance_neutral_event_is_ignored():
    """Frozen など残高が動かないイベントは無視する。"""
    src = FakeAptos([[
        _act(404, 0, USDC, 0, "0x1::fungible_asset::Frozen",
             symbol="USDC", decimals=6),
    ]])
    assert src.fetch_all(record_gas=False) == []


# ── ページング ──────────────────────────────────────────────────────

def _page(start_version, count):
    return [
        _deposit(start_version + i, 0, USDC, 1_000_000, symbol="USDC", decimals=6)
        for i in range(count)
    ]


def test_pagination_follows_version_cursor():
    """満杯のページが続く限り次ページを取りにいく。"""
    src = FakeAptos([_page(1000, _PAGE_SIZE), _page(2000, 3)])
    txs = src.fetch_all(record_gas=False)
    assert len(txs) == _PAGE_SIZE + 3


def test_pagination_dedupes_boundary_records():
    """ページ境界で重複したレコードは 1 件に畳まれる。"""
    first = _page(1000, _PAGE_SIZE)
    second = [first[-1]] + _page(2000, 2)  # 境界の 1 件が再登場
    src = FakeAptos([first, second])
    assert len(src.fetch_all(record_gas=False)) == _PAGE_SIZE + 2


# ── エラー応答 ──────────────────────────────────────────────────────

class _FakeResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload

    def raise_for_status(self):
        pass


def _stub_http(monkeypatch, status_code: int, payload: dict):
    monkeypatch.setattr(indexer_mod.time, "sleep", lambda *_: None)
    monkeypatch.setattr(
        indexer_mod.httpx, "post",
        lambda *a, **kw: _FakeResponse(status_code, payload),
    )


def test_auth_error_reports_server_reason(monkeypatch):
    """401 のときサーバーの説明をそのまま見せる（原因の切り分けに要る）。"""
    _stub_http(monkeypatch, 401,
               {"errors": [{"message": "Unauthorized: API key not found"}]})
    src = AptosIndexerSource("aptos", WALLET, "aptoslabs_verySecretValue_abcdef")
    with pytest.raises(RuntimeError) as e:
        src.fetch_all()
    msg = str(e.value)
    assert "Unauthorized: API key not found" in msg
    # キーの種別と桁数は分かるが、値そのものは出さない
    assert "aptoslabs_" in msg
    assert "verySecretValue" not in msg


def test_rate_limit_error_reports_server_reason(monkeypatch):
    _stub_http(monkeypatch, 429,
               {"errors": [{"message": "Per anonymous IP rate limit exceeded."}]})
    with pytest.raises(RuntimeError, match="rate limit exceeded"):
        AptosIndexerSource("aptos", WALLET).fetch_all()


_TIMEOUT_BODY = {"errors": [{"message": "Request Timed Out: Upstream took longer"}]}


def _script_http(monkeypatch, *steps):
    """httpx.post が steps を順に返す（例外なら投げる）。(呼び出し回数, 待機秒) を記録する。"""
    remaining = list(steps)
    calls: list[int] = []
    sleeps: list[float] = []

    def fake_post(*a, **kw):
        calls.append(1)
        step = remaining.pop(0)
        if isinstance(step, Exception):
            raise step
        return _FakeResponse(*step)

    monkeypatch.setattr(indexer_mod.time, "sleep", sleeps.append)
    monkeypatch.setattr(indexer_mod.httpx, "post", fake_post)
    return calls, sleeps


@pytest.mark.parametrize("failure", [
    (408, _TIMEOUT_BODY),
    (504, _TIMEOUT_BODY),
    (502, {"message": "Bad Gateway"}),
    httpx.ReadTimeout("timed out"),
    httpx.ConnectError("connection refused"),
])
def test_transient_failure_is_retried(monkeypatch, failure):
    """一時的な失敗のあとに成功すれば、同期は失敗しない。"""
    ok = (200, {"data": {"fungible_asset_activities": [{"event_index": 1}]}})
    calls, sleeps = _script_http(monkeypatch, failure, failure, ok)
    assert AptosIndexerSource("aptos", WALLET)._request(0) == [{"event_index": 1}]
    assert len(calls) == 3
    # 毎回の間隔に加えて、再試行の前は間隔を広げて待つ
    assert [s for s in sleeps if s >= 1] == list(indexer_mod._RETRY_WAIT)


def test_timeout_error_blames_indexer_not_the_address(monkeypatch):
    """試行を使い切ったら、アドレスではなく Indexer 側の遅延として伝える。"""
    calls, _ = _script_http(
        monkeypatch, *[(408, _TIMEOUT_BODY)] * indexer_mod._MAX_ATTEMPTS)
    with pytest.raises(RuntimeError) as e:
        AptosIndexerSource("aptos", WALLET).fetch_all()
    msg = str(e.value)
    assert len(calls) == indexer_mod._MAX_ATTEMPTS
    assert "Request Timed Out" in msg
    assert "Indexer 側の応答が一時的に遅い" in msg
    assert "極端に多い" not in msg


@pytest.mark.parametrize("status", [401, 429])
def test_permanent_failure_is_not_retried(monkeypatch, status):
    """認証エラーとレート制限は、すぐ投げ直しても変わらないので 1 回で諦める。"""
    calls, _ = _script_http(monkeypatch, (status, {"errors": [{"message": "no"}]}))
    with pytest.raises(RuntimeError):
        AptosIndexerSource("aptos", WALLET)._request(0)
    assert len(calls) == 1


def test_masked_key_shows_type_and_length_only():
    masked = _masked_key("aptoslabs_verySecretValue_abcdef")
    assert masked.startswith("aptoslabs_")
    assert "verySecretValue" not in masked
    assert "32" in masked  # 桁数が出るのでコピー欠けに気づける
    assert _masked_key(None) == "なし（匿名アクセス）"


def test_pagination_drains_stuck_version():
    """1 version にページ上限を超えるイベントがあってもカーソルが止まらない。

    カーソルを last_version に進めても同じ version で埋まったページが返る状況。
    その version だけ一括取得してから次へ進める。
    """
    stuck = [
        _deposit(1000, i, USDC, 1_000_000, symbol="USDC", decimals=6)
        for i in range(_PAGE_SIZE)
    ]
    src = FakeAptos([stuck, list(stuck), _page(2000, 1)])
    src.fetch_all(record_gas=False)
    assert src.drained == [1000]


# ── ガス代の支払者 ──────────────────────────────────────────────────
#
# Indexer はガス代の行を常に送信元（owner_address）で記録し、スポンサー付き取引の
# 支払者は gas_fee_payer_address に別に持つ。実際に払ったアドレスにだけ計上する。

# 外部スポンサー（先頭ゼロを省いた短縮形。Indexer はゼロ埋め、原本は短縮形で返す）
SPONSOR_SHORT = "0x" + "1234abcd" * 7 + "1234abc"   # 63 桁
SPONSOR = "0x0" + SPONSOR_SHORT[2:]
# 利用者が登録している別の Aptos ウォレット
OTHER = "0x" + "b" * 64


def _original(version, *, sender=WALLET, fee_payer=None, sig_type=None,
              gas_used=17_582, gas_unit_price=100, refund=0):
    """フルノード REST の /transactions/by_version の応答（必要な部分だけ）。"""
    if fee_payer is not None or sig_type == "fee_payer_signature":
        sig = {"type": "fee_payer_signature", "sender": {}, "fee_payer_signer": {}}
        if fee_payer is not None:
            sig["fee_payer_address"] = fee_payer
    else:
        sig = {"type": sig_type or "ed25519_signature"}
    return {
        "type": "user_transaction",
        "version": str(version),
        "sender": sender,
        "gas_used": str(gas_used),
        "gas_unit_price": str(gas_unit_price),
        "signature": sig,
        "events": [{
            "type": "0x1::transaction_fee::FeeStatement",
            "data": {"storage_fee_refund_octas": str(refund),
                     "total_charge_gas_units": str(gas_used)},
        }],
    }


def test_sponsored_gas_is_not_charged_to_sender():
    """外部スポンサーが払ったガス代は送信元に計上せず、支払者つきで控える。"""
    src = FakeAptos([[
        _withdraw(500, 0, USDC, 1_500_000, symbol="USDC", decimals=6),
        _gas(500, 1_758_200, payer=SPONSOR),
    ]])
    txs = src.fetch_all(record_gas=True)
    assert [t.type for t in txs] == [TxType.WITHDRAW]
    assert txs[0].sent_amount == Decimal("1.5")       # 送出は原本どおり

    [ex] = src.excluded_gas
    assert ex.tx.id == indexer_mod.CanonicalTx.make_id("aptos", "500|gas")
    assert ex.tx.fee_asset == "APT"
    assert ex.tx.fee_amount == Decimal("0.017582")
    assert ex.payer_wallet is None
    assert "外部のアドレス" in ex.reason and SPONSOR in ex.reason
    ev = ex.evidence
    assert ev["gas_payer"] == SPONSOR
    assert ev["sender"] == WALLET
    assert ev["gas_octas"] == 1_758_200
    assert ev["net_octas"] == 1_758_200
    assert ev["signature_type"] == "fee_payer_signature"
    assert ev["payer_source"] == "indexer"
    assert src.unresolved_gas == []


def test_sponsored_gas_only_transaction_records_nothing():
    """残高が動かないスポンサー付き取引（名前の取得など）は何も計上しない。"""
    src = FakeAptos([[
        _gas(501, 1_758_200, payer=SPONSOR,
             entry="0xabc::names::claim_name"),
    ]])
    assert src.fetch_all(record_gas=True) == []
    assert len(src.excluded_gas) == 1
    assert src.excluded_gas[0].evidence["entry_function"].endswith("claim_name")


def test_sponsored_swap_keeps_amounts():
    """スポンサー付きでも両替の数量はそのまま。ガス代だけ外す。"""
    src = FakeAptos([[
        _withdraw(502, 0, _APT_FA_ADDRESS, 100_000_000, symbol="APT", decimals=8),
        _deposit(502, 5, USDC, 4_000_000, symbol="USDC", decimals=6),
        _gas(502, 660_900, payer=SPONSOR),
    ]])
    txs = src.fetch_all(record_gas=True)
    assert len(txs) == 1
    assert txs[0].type is TxType.TRADE
    assert txs[0].sent_amount == Decimal("1")
    assert txs[0].received_amount == Decimal("4")
    assert len(src.excluded_gas) == 1


def test_payer_address_is_normalized_before_matching():
    """支払者の短縮形・大文字表記もゼロ埋め小文字にしてから照合する。"""
    # 自分自身が fee payer として払った取引（表記ゆれあり）→ 自分のガス代
    me_upper = "0x" + WALLET_SHORT[2:].upper()
    src = FakeAptos([[_gas(503, 6_609 * 100, payer=me_upper)]])
    [fee] = src.fetch_all(record_gas=True)
    assert fee.type is TxType.FEE
    assert fee.fee_amount == Decimal("0.006609")
    assert fee.raw["gas_payer"] == WALLET
    # 外部スポンサーの短縮形は、ゼロ埋めした形で控える
    src = FakeAptos([[_gas(504, 1_000, payer=SPONSOR_SHORT.upper().replace("0X", "0x"))]])
    assert src.fetch_all(record_gas=True) == []
    assert src.excluded_gas[0].charge.payer == SPONSOR


def test_normal_gas_is_charged_to_sender_with_evidence():
    """通常の取引（支払者が空・通常署名）は送信元＝このウォレットのガス代。"""
    src = FakeAptos([[
        _withdraw(505, 0, USDC, 1_500_000, symbol="USDC", decimals=6),
        _gas(505, 660_900),
    ]])
    txs = src.fetch_all(record_gas=True)
    fee = next(t for t in txs if t.type is TxType.FEE)
    assert fee.id == indexer_mod.CanonicalTx.make_id("aptos", "505|gas")
    assert fee.fee_amount == Decimal("0.006609")
    assert fee.label == "gas"
    assert fee.raw["gas_payer"] == WALLET
    assert fee.raw["sender"] == WALLET
    assert fee.raw["signature_type"] == "ed25519_signature"
    assert ("sig", (505,)) in src.calls          # 署名種別で確かめている
    assert not any(c[0] == "original" for c in src.calls)


def test_gas_is_integer_octas_net_of_refund():
    """gas_used × gas_unit_price − storage_fee_refund_octas を整数で計算する。"""
    src = FakeAptos([[_gas(506, 1_758_200, refund=40_000)]])
    [fee] = src.fetch_all(record_gas=True)
    assert fee.fee_amount == Decimal("0.017182")
    assert fee.raw["gas_octas"] == 1_758_200
    assert fee.raw["storage_refund_octas"] == 40_000
    assert fee.raw["net_octas"] == 1_718_200


def test_refund_exceeding_charge_records_no_fee():
    src = FakeAptos([[_gas(507, 10_000, refund=50_000)]])
    assert src.fetch_all(record_gas=True) == []
    assert src.excluded_gas == [] and src.unresolved_gas == []


def test_gas_paid_by_own_other_wallet_is_marked():
    """送信元とは別の自己所有ウォレットが払った分は、送信元では外して支払側を記す。"""
    src = FakeAptos([[
        _withdraw(508, 0, USDC, 1_500_000, symbol="USDC", decimals=6),
        _gas(508, 37_400, payer=OTHER),
    ]], own_wallets={OTHER: "other_wallet"})
    txs = src.fetch_all(record_gas=True)
    assert [t.type for t in txs] == [TxType.WITHDRAW]
    [ex] = src.excluded_gas
    assert ex.payer_wallet == "other_wallet"
    assert "自分の別ウォレット「other_wallet」" in ex.reason
    assert ex.evidence["payer_wallet"] == "other_wallet"


def test_gas_paid_for_another_sender_is_charged_to_payer():
    """他のアドレスが送信した取引のガス代をこのウォレットが払っていれば計上する。"""
    sender = "0x" + "c" * 64
    src = FakeAptos(
        [[_deposit(600, 1, USDC, 2_000_000, symbol="USDC", decimals=6)]],
        account_versions=[600, 601],
        gas_rows={
            600: _gas(600, 37_400, owner=sender, payer=WALLET),   # 受取 + ガス負担
            601: _gas(601, 50_000, owner=sender, payer=WALLET),   # ガス負担だけ
        },
    )
    txs = src.fetch_all(record_gas=True)
    fees = sorted((t for t in txs if t.type is TxType.FEE), key=lambda t: t.tx_hash)
    assert [f.tx_hash for f in fees] == ["600", "601"]
    assert fees[0].fee_amount == Decimal("0.000374")
    assert fees[0].raw["sender"] == sender
    assert fees[0].raw["gas_payer"] == WALLET
    dep = next(t for t in txs if t.type is TxType.DEPOSIT)
    assert dep.received_amount == Decimal("2")   # 受取は原本どおり
    assert src.excluded_gas == []


def test_gas_lookup_skips_own_sender_versions_and_others_payers():
    """自分が送信元の version は引き直さない。他人が払った行は拾わない。"""
    sender = "0x" + "c" * 64
    src = FakeAptos(
        [[_withdraw(700, 0, USDC, 1_000_000, symbol="USDC", decimals=6), _gas(700, 1_000)]],
        account_versions=[700, 701],
        gas_rows={701: _gas(701, 9_999, owner=sender, payer=SPONSOR)},
    )
    txs = src.fetch_all(record_gas=True)
    assert ("gas_rows", (701,)) in src.calls
    assert [t.tx_hash for t in txs if t.type is TxType.FEE] == ["700"]


def test_blank_payer_on_sponsored_tx_refetches_original():
    """スポンサー付きなのに支払者が空なら、取引原本の fee_payer_address で決める。"""
    src = FakeAptos(
        [[_gas(800, 1_758_200)]],
        sig_types={800: "fee_payer_signature"},
        originals={800: _original(800, fee_payer=SPONSOR_SHORT, refund=0)},
    )
    assert src.fetch_all(record_gas=True) == []
    assert ("original", 800) in src.calls
    [ex] = src.excluded_gas
    assert ex.charge.payer == SPONSOR
    assert ex.charge.payer_source == "original"
    assert "signature.fee_payer_address" in ex.evidence["check"]
    assert ex.tx.fee_amount == Decimal("0.017582")


def test_unknown_signature_type_is_checked_against_original():
    """署名種別が引けないときも原本で確かめる（通常署名なら送信元が支払者）。"""
    src = FakeAptos(
        [[_gas(801, 999_999)]],
        sig_types={},
        originals={801: _original(801, gas_used=6_609, gas_unit_price=100, refund=9)},
    )
    [fee] = src.fetch_all(record_gas=True)
    # 金額も原本の gas_used × gas_unit_price − storage_fee_refund_octas
    assert fee.fee_amount == Decimal("0.00660891")
    assert fee.raw["payer_source"] == "original"


def test_unresolved_payer_is_left_for_review():
    """原本も取れず支払者を特定できなければ、計上も除外もせず要確認として警告する。"""
    src = FakeAptos(
        [[
            _withdraw(802, 0, USDC, 1_000_000, symbol="USDC", decimals=6),
            _gas(802, 1_758_200),
        ]],
        sig_types={802: "fee_payer_signature"},
        originals={802: RuntimeError("HTTP 503")},
    )
    txs = src.fetch_all(record_gas=True)
    assert [t.type for t in txs] == [TxType.WITHDRAW]
    assert src.excluded_gas == []
    [c] = src.unresolved_gas
    assert c.version == 802 and c.payer is None
    assert "HTTP 503" in c.note
    assert any("要確認" in w and "802" in w for w in src.warnings)


def test_original_without_fee_payer_address_is_unresolved():
    src = FakeAptos(
        [[_gas(803, 1_000)]],
        sig_types={803: "fee_payer_signature"},
        originals={803: _original(803, sig_type="fee_payer_signature")},
    )
    assert src.fetch_all(record_gas=True) == []
    assert len(src.unresolved_gas) == 1
    assert "支払者アドレスがありません" in src.unresolved_gas[0].note


def test_no_gas_option_skips_payer_lookups():
    src = FakeAptos([[
        _withdraw(804, 0, USDC, 1_000_000, symbol="USDC", decimals=6),
        _gas(804, 1_000, payer=SPONSOR),
    ]], account_versions=[900])
    txs = src.fetch_all(record_gas=False)
    assert [t.type for t in txs] == [TxType.WITHDRAW]
    assert src.calls == []
    assert src.excluded_gas == []


def test_account_lookup_failure_keeps_results_and_warns():
    class Broken(FakeAptos):
        def _account_versions(self):
            raise RuntimeError("Aptos Indexer がタイムアウトしました")

    src = Broken([[
        _withdraw(805, 0, USDC, 1_000_000, symbol="USDC", decimals=6),
        _gas(805, 1_000),
    ]])
    txs = src.fetch_all(record_gas=True)
    assert {t.type for t in txs} == {TxType.WITHDRAW, TxType.FEE}
    assert any("確かめられませんでした" in w for w in src.warnings)


def test_fetch_original_falls_back_to_archive(monkeypatch):
    """フルノードで刈り込み済み（410）の version はアーカイブノードから取る。"""
    calls = []

    def fake_get(url, **kw):
        calls.append(url)
        if url.startswith(indexer_mod._REST_ENDPOINT):
            return _FakeResponse(410, {"error_code": "version_pruned",
                                       "message": "Ledger version(1) has been pruned"})
        return _FakeResponse(200, _original(1))

    monkeypatch.setattr(indexer_mod.time, "sleep", lambda *_: None)
    monkeypatch.setattr(indexer_mod.httpx, "get", fake_get)
    got = AptosIndexerSource("aptos", WALLET)._fetch_original(1)
    assert got["type"] == "user_transaction"
    assert calls[0].startswith(indexer_mod._REST_ENDPOINT)
    assert calls[1].startswith(indexer_mod._ARCHIVE_REST_ENDPOINT)
    assert calls[1].endswith("/transactions/by_version/1")


def test_fetch_original_reports_when_archive_also_fails(monkeypatch):
    monkeypatch.setattr(indexer_mod.time, "sleep", lambda *_: None)
    monkeypatch.setattr(
        indexer_mod.httpx, "get",
        lambda url, **kw: _FakeResponse(410, {"message": "has been pruned"}))
    with pytest.raises(RuntimeError, match="アーカイブノードでも取得できません"):
        AptosIndexerSource("aptos", WALLET)._fetch_original(1)
