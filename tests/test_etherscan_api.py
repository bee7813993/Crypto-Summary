"""EtherscanApiSource のテスト（HTTP はモック）

API JSON → CanonicalTx 変換と、ArbiscanCsvSource の分類ロジック再利用を検証する。
"""
from decimal import Decimal

from crypto_summary.sources.api.etherscan import EtherscanApiSource, CHAIN_IDS
from crypto_summary.core.models import TxType

WALLET = "0xaabbccdd00000000000000000000000000000002"
OTHER = "0xaabbccdd00000000000000000000000000000001"
WBTC = "0x2f2a2543b76a4166549f7aab2e75bef0aefc5b0f"
WETH = "0x82af49447d8a07e3bd95bd0d56f35241523fbab1"
USDC = "0xaf88d065e77c8cc2239327c5edb3a432268e5831"


class FakeEtherscan(EtherscanApiSource):
    """_get をモックして固定の JSON を返すテスト用サブクラス。"""

    def __init__(self, responses):
        super().__init__("arb", WALLET, "FAKEKEY", 42161)
        self._responses = responses

    def _get(self, action):
        return self._responses.get(action, [])


def test_chain_ids():
    assert CHAIN_IDS["ethereum"] == 1
    assert CHAIN_IDS["arbitrum"] == 42161
    assert CHAIN_IDS["polygon"] == 137


def test_native_asset_arbitrum():
    """Arbitrum (chainid=42161) のネイティブ通貨は ETH。"""
    src = EtherscanApiSource("arb", WALLET, "KEY", 42161)
    assert src.native_asset == "ETH"


def test_native_asset_polygon():
    """Polygon (chainid=137) のネイティブ通貨は MATIC。"""
    src = EtherscanApiSource("poly", WALLET, "KEY", 137)
    assert src.native_asset == "MATIC"


def test_eth_deposit_from_api():
    """value (wei) が ETH に変換され DEPOSIT になる。"""
    src = FakeEtherscan({
        "txlist": [{
            "hash": "0x01", "timeStamp": "1759062315",
            "from": OTHER, "to": WALLET,
            "value": "1500000000000000000",  # 1.5 ETH
            "gasUsed": "21000", "gasPrice": "100000000",
            "isError": "0", "functionName": "", "methodId": "0x",
        }],
    })
    txs = src.fetch_all()
    assert len(txs) == 1
    tx = txs[0]
    assert tx.type == TxType.DEPOSIT
    assert tx.received_asset == "ETH"
    assert tx.received_amount == Decimal("1.5")


def test_no_gas_for_incoming_tx():
    """受取のみの取引はガスを払っていない（送信者でない）ので FEE を出さない。"""
    src = FakeEtherscan({
        "txlist": [{
            "hash": "0x01", "timeStamp": "1759062315",
            "from": OTHER, "to": WALLET,
            "value": "1500000000000000000",
            "gasUsed": "21000", "gasPrice": "100000000",
            "isError": "0", "functionName": "", "methodId": "0x",
        }],
    })
    txs = src.fetch_all(record_gas=True)
    assert all(t.type != TxType.FEE for t in txs)


def test_gas_for_outgoing_tx():
    """送出取引はウォレットがガスを払うので FEE を出す。"""
    src = FakeEtherscan({
        "txlist": [{
            "hash": "0x02", "timeStamp": "1759062315",
            "from": WALLET, "to": OTHER,
            "value": "500000000000000000",  # 0.5 ETH
            "gasUsed": "21000", "gasPrice": "1000000000",  # 0.000021 ETH
            "isError": "0", "functionName": "", "methodId": "0x",
        }],
    })
    txs = src.fetch_all(record_gas=True)
    fee = [t for t in txs if t.type == TxType.FEE]
    assert len(fee) == 1
    assert fee[0].fee_asset == "ETH"
    assert fee[0].fee_amount == Decimal("0.000021")


def test_erc20_decimals_applied():
    """tokenDecimal に従って raw value が人間可読量に変換される。"""
    src = FakeEtherscan({
        "txlist": [{
            "hash": "0x03", "timeStamp": "1759063378",
            "from": WALLET, "to": OTHER, "value": "200000000000000000",  # 0.2 ETH out
            "gasUsed": "100000", "gasPrice": "100000000",
            "isError": "0", "functionName": "swap(uint256)", "methodId": "0x5f57",
        }],
        "tokentx": [{
            "hash": "0x03", "timeStamp": "1759063378",
            "from": OTHER, "to": WALLET,
            "value": "721708",  # 8 decimals → 0.00721708
            "tokenDecimal": "8", "contractAddress": WBTC,
            "tokenName": "Wrapped BTC", "tokenSymbol": "WBTC",
        }],
    })
    txs = src.fetch_all(record_gas=False)
    trade = [t for t in txs if t.type == TxType.TRADE]
    assert len(trade) == 1
    tx = trade[0]
    assert tx.sent_asset == "ETH"
    assert tx.sent_amount == Decimal("0.2")
    assert tx.received_asset == "WBTC"
    assert tx.received_amount == Decimal("0.00721708")


def test_claim_function_is_reward():
    """functionName に claim を含む単一トークン受取は REWARD。"""
    src = FakeEtherscan({
        "txlist": [{
            "hash": "0x04", "timeStamp": "1768218824",
            "from": WALLET, "to": OTHER, "value": "0",
            "gasUsed": "50000", "gasPrice": "100000000",
            "isError": "0", "functionName": "claimTo(address)", "methodId": "0x",
        }],
        "tokentx": [{
            "hash": "0x04", "timeStamp": "1768218824",
            "from": OTHER, "to": WALLET,
            "value": "102963878870591118", "tokenDecimal": "18",
            "contractAddress": "0xsolv", "tokenName": "Solv BTC",
            "tokenSymbol": "SolvBTC",
        }],
    })
    txs = src.fetch_all(record_gas=False)
    reward = [t for t in txs if t.type == TxType.REWARD]
    assert len(reward) == 1
    assert reward[0].received_asset == "SOLVBTC"


def test_reverted_tx_with_token_recorded():
    """isError=1 でもトークン転送は実際に成立しているため記録する。"""
    src = FakeEtherscan({
        "txlist": [{
            "hash": "0x05", "timeStamp": "1768222032",
            "from": WALLET, "to": OTHER, "value": "0",
            "gasUsed": "50000", "gasPrice": "100000000",
            "isError": "1", "functionName": "createRedemption()", "methodId": "0x",
        }],
        "tokentx": [{
            "hash": "0x05", "timeStamp": "1768222032",
            "from": WALLET, "to": OTHER,
            "value": "102963878870591118", "tokenDecimal": "18",
            "contractAddress": "0xsolv", "tokenName": "Solv BTC",
            "tokenSymbol": "SolvBTC",
        }],
    })
    txs = src.fetch_all(record_gas=False)
    wd = [t for t in txs if t.type == TxType.WITHDRAW]
    assert len(wd) == 1
    assert wd[0].sent_asset == "SOLVBTC"


def test_cctp_deposit_for_burn_is_bridge_out():
    """CCTP 送信（USDC + ETH リレイヤー手数料、受取なし）は lp_add ではなく bridge_out。

    functionName "depositForBurn(uint256,uint32,bytes32,address)" から
    _method_name() でメソッド名を取り出し、既知ブリッジメソッドと照合する。
    TxType は TRANSFER のまま、資産ごとの行も lp_add と同じ構成。
    """
    src = FakeEtherscan({
        "txlist": [{
            "hash": "0x06", "timeStamp": "1788948000",  # 2026-09-09 10:00 UTC
            "from": WALLET, "to": OTHER,
            "value": "300000000000000",  # 0.0003 ETH（リレイヤー手数料）
            "gasUsed": "150000", "gasPrice": "100000000",
            "isError": "0",
            "functionName": "depositForBurn(uint256,uint32,bytes32,address)",
            "methodId": "0x6fd3504e",
        }],
        "tokentx": [{
            "hash": "0x06", "timeStamp": "1788948000",
            "from": WALLET, "to": OTHER,
            "value": "212851555", "tokenDecimal": "6",  # 212.851555 USDC
            "contractAddress": USDC, "tokenName": "USD Coin", "tokenSymbol": "USDC",
        }],
    })
    txs = src.fetch_all(record_gas=False)
    assert len(txs) == 2
    assert {t.label for t in txs} == {"bridge_out"}
    assert {t.type for t in txs} == {TxType.TRANSFER}
    usdc = next(t for t in txs if t.sent_asset == "USDC")
    assert usdc.sent_amount == Decimal("212.851555")
    eth = next(t for t in txs if t.sent_asset == "ETH")
    assert eth.sent_amount == Decimal("0.0003")


def test_add_liquidity_stays_lp_add():
    """通常の addLiquidity（トークン 2 種を送出、受取なし）は引き続き lp_add。"""
    src = FakeEtherscan({
        "txlist": [{
            "hash": "0x07", "timeStamp": "1759062315",
            "from": WALLET, "to": OTHER, "value": "0",
            "gasUsed": "200000", "gasPrice": "100000000",
            "isError": "0",
            "functionName": (
                "addLiquidity(address,address,uint256,uint256,"
                "uint256,uint256,address,uint256)"
            ),
            "methodId": "0xe8e33700",
        }],
        "tokentx": [
            {
                "hash": "0x07", "timeStamp": "1759062315",
                "from": WALLET, "to": OTHER,
                "value": "1000000000", "tokenDecimal": "6",  # 1000 USDC
                "contractAddress": USDC, "tokenName": "USD Coin", "tokenSymbol": "USDC",
            },
            {
                "hash": "0x07", "timeStamp": "1759062315",
                "from": WALLET, "to": OTHER,
                "value": "250000000000000000", "tokenDecimal": "18",  # 0.25 WETH
                "contractAddress": WETH, "tokenName": "Wrapped Ether", "tokenSymbol": "WETH",
            },
        ],
    })
    txs = src.fetch_all(record_gas=False)
    assert len(txs) == 2
    assert {t.label for t in txs} == {"lp_add"}
    assert {t.type for t in txs} == {TxType.TRANSFER}
    assert {t.sent_asset for t in txs} == {"USDC", "WETH"}


def test_empty_result():
    src = FakeEtherscan({})
    assert src.fetch_all() == []


# ── ページング（無料枠 1,000 件/リクエスト上限への対応）────────────────

from crypto_summary.sources.api import etherscan as _es


class PagingEtherscan(EtherscanApiSource):
    """_request をモックし、ブロック窓ページングの挙動を検証する。"""

    def __init__(self, pages):
        super().__init__("arb", WALLET, "FAKEKEY", 42161)
        # pages: action -> list[list[record]]（呼び出し順に返すページ群）
        self._pages = {a: list(p) for a, p in pages.items()}
        self.requests: list[tuple[str, int]] = []

    def _request(self, action, startblock):
        self.requests.append((action, startblock))
        queue = self._pages.get(action, [])
        return queue.pop(0) if queue else []


def _rec(block, h):
    return {
        "hash": h, "blockNumber": str(block), "timeStamp": "1759062315",
        "from": OTHER, "to": WALLET, "value": "1000000000000000000",
        "gasUsed": "21000", "gasPrice": "100000000",
        "isError": "0", "functionName": "", "methodId": "0x",
    }


def test_pagination_advances_startblock(monkeypatch):
    """1 ページ満杯が返る限り startblock を進めて次ページを取得する。"""
    monkeypatch.setattr(_es, "_PAGE_SIZE", 2)  # テスト簡略化のためページサイズ 2
    monkeypatch.setattr(_es.time, "sleep", lambda *_: None)
    full = [_rec(10, "0x01"), _rec(20, "0x02")]  # 2 件 = ページ満杯
    tail = [_rec(30, "0x03")]                    # 1 件 = 最終ページ
    src = PagingEtherscan({"txlist": [full, tail]})
    records = src._get("txlist")
    assert [r["hash"] for r in records] == ["0x01", "0x02", "0x03"]
    # 2 回目のリクエストは直前ページ最終ブロック(20)から開始
    assert src.requests == [("txlist", 0), ("txlist", 20)]


def test_pagination_dedupes_boundary_block(monkeypatch):
    """境界ブロックのレコードが次ページと重複しても排除される。"""
    monkeypatch.setattr(_es, "_PAGE_SIZE", 2)
    monkeypatch.setattr(_es.time, "sleep", lambda *_: None)
    page1 = [_rec(10, "0x01"), _rec(20, "0x02")]
    # 次ページは startblock=20 から。ブロック20の 0x02 が再掲される。
    page2 = [_rec(20, "0x02"), _rec(30, "0x03")]
    src = PagingEtherscan({"txlist": [page1, page2]})
    records = src._get("txlist")
    assert [r["hash"] for r in records] == ["0x01", "0x02", "0x03"]


def test_pagination_stops_when_block_not_advancing(monkeypatch):
    """同一ブロックがページを満たし続けても無限ループしない。"""
    monkeypatch.setattr(_es, "_PAGE_SIZE", 2)
    monkeypatch.setattr(_es.time, "sleep", lambda *_: None)
    # 全件同じブロック10。startblock が進まないため打ち切られる。
    page = [_rec(10, "0x01"), _rec(10, "0x02")]
    src = PagingEtherscan({"txlist": [page, page, page]})
    records = src._get("txlist")
    assert len(records) == 2  # 重複排除で 2 件のみ
    # 1 回進めた後 startblock が同じブロックに留まるため 2 回で打ち切り（無限ループしない）
    assert len(src.requests) == 2


# ── タイムアウトとリトライ ────────────────────────────────────────────
#
# Etherscan は初回（キャッシュ未ヒット）の応答が重く、polygon で 26〜30 秒
# かかることを実測している。1 回のタイムアウトで諦めるとそのチェーンの取引が
# 丸ごと欠け、しかも他チェーンが取れていれば同期は成功として報告されるため
# 欠落に気づけない。

import httpx
import pytest


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code}", request=None, response=None
            )


def _install_fake_get(monkeypatch, outcomes):
    """httpx.get を差し替える。outcomes は応答か送出する例外を順に返す。"""
    calls = []

    def fake_get(url, params=None, timeout=None):
        calls.append({"timeout": timeout, "action": (params or {}).get("action")})
        outcome = outcomes[min(len(calls) - 1, len(outcomes) - 1)]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(_es.httpx, "get", fake_get)
    monkeypatch.setattr(_es.time, "sleep", lambda *_: None)
    return calls


_OK = {"status": "1", "message": "OK", "result": [{"hash": "0x01"}]}


def test_default_timeout_has_headroom_over_cold_response():
    """既定タイムアウトは実測の初回応答（26〜30秒）より十分長いこと。"""
    src = EtherscanApiSource("poly", WALLET, "KEY", 137)
    assert src.timeout >= 60.0


def test_retries_after_timeout(monkeypatch):
    """タイムアウトしても再試行し、次が通れば取得できる。"""
    calls = _install_fake_get(monkeypatch, [
        httpx.ReadTimeout("The read operation timed out"),
        _FakeResponse(_OK),
    ])
    src = EtherscanApiSource("poly", WALLET, "KEY", 137)
    assert src._request("txlist", 0) == [{"hash": "0x01"}]
    assert len(calls) == 2


def test_gives_up_after_max_attempts(monkeypatch):
    """繰り返しタイムアウトしたら試行回数と待ち時間が分かるエラーにする。"""
    calls = _install_fake_get(
        monkeypatch, [httpx.ReadTimeout("The read operation timed out")]
    )
    src = EtherscanApiSource("poly", WALLET, "KEY", 137)
    with pytest.raises(RuntimeError, match=r"3 回試行しても応答がありませんでした"):
        src._request("txlist", 0)
    assert len(calls) == _es._MAX_ATTEMPTS


def test_retries_server_error(monkeypatch):
    """5xx も時間を置けば直る可能性があるのでリトライする。"""
    calls = _install_fake_get(monkeypatch, [
        _FakeResponse({}, status_code=502),
        _FakeResponse(_OK),
    ])
    src = EtherscanApiSource("poly", WALLET, "KEY", 137)
    assert src._request("txlist", 0) == [{"hash": "0x01"}]
    assert len(calls) == 2


def test_does_not_retry_plan_limitation(monkeypatch):
    """無料プラン非対応など API が返したエラーは待っても変わらないので即座に落とす。

    呼び出し側が「失敗」ではなく「対象外」と区別できるよう専用の例外にする。
    """
    calls = _install_fake_get(monkeypatch, [_FakeResponse({
        "status": "0", "message": "NOTOK",
        "result": "Free API access is not supported for this chain.",
    })])
    src = EtherscanApiSource("base", WALLET, "KEY", 8453)
    with pytest.raises(_es.ChainNotSupportedError, match="Free API access is not supported"):
        src._request("txlist", 0)
    assert len(calls) == 1  # リトライで無駄打ちしない


def test_other_api_errors_are_plain_runtime_errors(monkeypatch):
    """プラン以外の API エラーは従来通り RuntimeError（対象外扱いにしない）。"""
    _install_fake_get(monkeypatch, [_FakeResponse({
        "status": "0", "message": "NOTOK", "result": "Invalid API Key",
    })])
    src = EtherscanApiSource("eth", WALLET, "KEY", 1)
    with pytest.raises(RuntimeError, match="Invalid API Key") as exc:
        src._request("txlist", 0)
    assert not isinstance(exc.value, _es.ChainNotSupportedError)


def test_no_transactions_is_not_retried(monkeypatch):
    """「取引なし」は正常応答。リトライせず空リストを返す。"""
    calls = _install_fake_get(monkeypatch, [_FakeResponse({
        "status": "0", "message": "No transactions found", "result": [],
    })])
    src = EtherscanApiSource("eth", WALLET, "KEY", 1)
    assert src._request("txlist", 0) == []
    assert len(calls) == 1


def test_bridge_out_by_selector_when_function_name_empty():
    """functionName が空でも methodId（4 バイトセレクタ）が既知なら bridge_out。

    Portal Bridge の CCTPv2WithExecutor 経由の送信は、コントラクトが検証済みでも
    Etherscan の txlist が functionName を空で返す（実例: Ethereum
    0xdd68aba3e04cb1a05082402b9325753314803005、methodId 0xd01cbba9）。
    _method_name() は methodId にフォールバックするので、セレクタで照合する。
    """
    src = FakeEtherscan({
        "txlist": [{
            "hash": "0x08", "timeStamp": "1789647527",  # 2026-09-17 02:18:47 UTC
            "from": WALLET, "to": "0xdd68aba3e04cb1a05082402b9325753314803005",
            "value": "90512240415280",  # 0.00009051224041528 ETH（Executor 手数料）
            "gasUsed": "180000", "gasPrice": "100000000",
            "isError": "0",
            "functionName": "",
            "methodId": "0xd01cbba9",
        }],
        "tokentx": [{
            "hash": "0x08", "timeStamp": "1789647527",
            "from": WALLET, "to": "0xdd68aba3e04cb1a05082402b9325753314803005",
            "value": "505247212", "tokenDecimal": "6",  # 505.247212 USDC
            "contractAddress": USDC, "tokenName": "USD Coin", "tokenSymbol": "USDC",
        }],
    })
    txs = src.fetch_all(record_gas=False)
    assert len(txs) == 2
    assert {t.label for t in txs} == {"bridge_out"}
    assert {t.type for t in txs} == {TxType.TRANSFER}
    usdc = next(t for t in txs if t.sent_asset == "USDC")
    assert usdc.sent_amount == Decimal("505.247212")
    eth = next(t for t in txs if t.sent_asset == "ETH")
    assert eth.sent_amount == Decimal("0.00009051224041528")


def test_unknown_selector_stays_lp_add():
    """functionName が空で methodId も未知なら従来どおり lp_add。"""
    src = FakeEtherscan({
        "txlist": [{
            "hash": "0x09", "timeStamp": "1789647527",
            "from": WALLET, "to": OTHER,
            "value": "300000000000000",
            "gasUsed": "180000", "gasPrice": "100000000",
            "isError": "0",
            "functionName": "",
            "methodId": "0x12345678",
        }],
        "tokentx": [{
            "hash": "0x09", "timeStamp": "1789647527",
            "from": WALLET, "to": OTHER,
            "value": "1000000", "tokenDecimal": "6",
            "contractAddress": USDC, "tokenName": "USD Coin", "tokenSymbol": "USDC",
        }],
    })
    txs = src.fetch_all(record_gas=False)
    assert len(txs) == 2
    assert {t.label for t in txs} == {"lp_add"}


# ── 内部明細だけの TxID（通常取引にも ERC-20 にも載らない受取）────────────
#
# 他人が実行したコントラクト呼び出し（例: WETH の unwrap → 送金）の中で ETH だけが
# 届いた TxID は、txlist にも tokentx にも載らず txlistinternal にしか現れない。
# 以前は日時を取る行が無いとして捨てていたため、受取が丸ごと欠けていた。

ROUTER = "0xaabbccdd00000000000000000000000000000003"


def _internal_rec(h, to, value, ts="1787000000", block="450000000", frm=ROUTER, is_error="0"):
    return {
        "hash": h, "blockNumber": block, "timeStamp": ts,
        "from": frm, "to": to, "value": value,
        "type": "call", "isError": is_error,
    }


def test_internal_only_tx_is_deposit_at_internal_time():
    """内部明細だけの TxID は、その明細の日時でネイティブ通貨の受取として残る。"""
    src = FakeEtherscan({
        "txlist": [{  # 別の TxID の通常取引（同じ同期で一緒に返る）
            "hash": "0x10", "timeStamp": "1786000000",
            "from": OTHER, "to": WALLET, "value": "1000000000000000",
            "gasUsed": "21000", "gasPrice": "100000000",
            "isError": "0", "functionName": "", "methodId": "0x",
        }],
        "txlistinternal": [
            # WETH → ルーター（自分宛てではない明細。txhash で引くと一緒に返る）
            _internal_rec("0x11", ROUTER, "2600000000000000", frm=WETH),
            # ルーター → 自分（これが受取）
            _internal_rec("0x11", WALLET, "2512345678901234"),
        ],
    })
    txs = src.fetch_all(record_gas=True)
    got = [t for t in txs if t.tx_hash == "0x11"]
    assert len(got) == 1
    tx = got[0]
    assert tx.type == TxType.DEPOSIT
    assert tx.received_asset == "ETH"
    assert tx.received_amount == Decimal("0.002512345678901234")
    assert tx.sent_asset is None and tx.fee_amount is None  # 送信者ではないのでガス代も無い
    assert tx.timestamp.isoformat() == "2026-08-17T20:53:20+00:00"  # 内部明細の日時
    assert tx.label == "internal_eth_in"
    # 別 TxID の通常取引は従来どおり
    assert [t.type for t in txs if t.tx_hash == "0x10"] == [TxType.DEPOSIT]


def test_internal_only_failed_call_is_not_recorded():
    """失敗した内部呼び出しは ETH が動いていないので、内部明細だけでも記録しない。"""
    src = FakeEtherscan({
        "txlistinternal": [_internal_rec("0x12", WALLET, "2512345678901234", is_error="1")],
    })
    assert src.fetch_all(record_gas=True) == []


def test_internal_only_dust_is_not_recorded():
    """ダスト以下（0 を含む）の内部明細だけの TxID は従来どおり記録しない。"""
    src = FakeEtherscan({
        "txlistinternal": [
            _internal_rec("0x13", WALLET, "0"),
            _internal_rec("0x14", WALLET, "1000"),  # 1e-15 ETH
        ],
    })
    assert src.fetch_all(record_gas=True) == []


def test_internal_only_resync_keeps_one_row(tmp_path):
    """同じ内部明細を 2 回同期しても台帳の受取は 1 件で、残高も 1 回分だけ増える。"""
    from crypto_summary.core.ledger import Ledger

    responses = {
        "txlistinternal": [_internal_rec("0x15", WALLET, "2512345678901234")],
    }
    led = Ledger(tmp_path / "evm.db")
    try:
        for _ in range(2):
            led.upsert_many(FakeEtherscan(responses).fetch_all(record_gas=True))
        assert led.count("arb") == 1
        assert led.balances("arb") == {"ETH": Decimal("0.002512345678901234")}
    finally:
        led.close()


def test_request_range_reaches_current_arbitrum_blocks(monkeypatch):
    """取得範囲の上限ブロックは Arbitrum One の現在の高さ（4 億超）より上にある。

    以前は endblock=99,999,999 を渡しており、範囲としては 1 億ブロックで切れていた。
    """
    sent = []

    def fake_get(url, params=None, timeout=None):
        sent.append(dict(params))
        return _FakeResponse({"status": "1", "message": "OK", "result": [
            _internal_rec("0x16", WALLET, "2512345678901234", block="450000000"),
        ]})

    monkeypatch.setattr(_es.httpx, "get", fake_get)
    monkeypatch.setattr(_es.time, "sleep", lambda *_: None)
    src = EtherscanApiSource("arb", WALLET, "KEY", 42161)
    recs = src._get("txlistinternal")
    assert [r["blockNumber"] for r in recs] == ["450000000"]
    assert sent[0]["startblock"] == 0
    assert sent[0]["endblock"] > 450_000_000 * 10


# ── 応答は返ったが時間を置けば直る API エラー ─────────────────────────────
#
# polygon で、同じウォレットの直前のリクエストは通っているのに次だけ
# `status: "0"` かつ `result: null` が返ることがあった。リトライしないと、
# そのチェーンの取引が丸ごと欠けたまま同期が終わる。

_NULL = {"status": "0", "message": "NOTOK", "result": None}


def test_retries_null_result(monkeypatch):
    """result が null の応答はリトライし、次が通れば取得できる。"""
    calls = _install_fake_get(monkeypatch, [_FakeResponse(_NULL), _FakeResponse(_OK)])
    src = EtherscanApiSource("poly", WALLET, "KEY", 137)
    assert src._request("txlist", 0) == [{"hash": "0x01"}]
    assert len(calls) == 2


def test_retries_missing_result(monkeypatch):
    """result そのものが無い応答も、取引なしとは区別してリトライする。"""
    calls = _install_fake_get(monkeypatch, [
        _FakeResponse({"status": "0", "message": "NOTOK"}),
        _FakeResponse(_OK),
    ])
    src = EtherscanApiSource("poly", WALLET, "KEY", 137)
    assert src._request("txlist", 0) == [{"hash": "0x01"}]
    assert len(calls) == 2


def test_null_result_with_ok_status_is_not_treated_as_no_transactions(monkeypatch):
    """status が "1" でも result が null なら取引なし（空リスト）にせずリトライする。"""
    calls = _install_fake_get(monkeypatch, [
        _FakeResponse({"status": "1", "message": "OK", "result": None}),
        _FakeResponse(_OK),
    ])
    src = EtherscanApiSource("poly", WALLET, "KEY", 137)
    assert src._request("txlist", 0) == [{"hash": "0x01"}]
    assert len(calls) == 2


def test_gives_up_on_repeated_null_result(monkeypatch):
    """null が続いたら、空の応答だったと分かるエラーにする（"None" だけにしない）。"""
    calls = _install_fake_get(monkeypatch, [_FakeResponse(_NULL)])
    src = EtherscanApiSource("poly", WALLET, "KEY", 137)
    with pytest.raises(RuntimeError, match=r"3 回試行しても結果が空のエラー応答が続きました") as exc:
        src._request("txlistinternal", 0)
    assert "txlistinternal" in str(exc.value)
    assert "NOTOK" in str(exc.value)
    assert not isinstance(exc.value, _es.ChainNotSupportedError)
    assert len(calls) == _es._MAX_ATTEMPTS


def test_retries_rate_limit_message(monkeypatch):
    """呼び出し回数の上限に当たった応答も、待てば通るのでリトライする。"""
    calls = _install_fake_get(monkeypatch, [
        _FakeResponse({
            "status": "0", "message": "NOTOK",
            "result": "Max calls per sec rate limit reached (5/sec)",
        }),
        _FakeResponse(_OK),
    ])
    src = EtherscanApiSource("eth", WALLET, "KEY", 1)
    assert src._request("txlist", 0) == [{"hash": "0x01"}]
    assert len(calls) == 2


def test_does_not_retry_permanent_api_error(monkeypatch):
    """アドレス不正など待っても変わらないエラー文はリトライしない。"""
    calls = _install_fake_get(monkeypatch, [_FakeResponse({
        "status": "0", "message": "NOTOK", "result": "Error! Invalid address format",
    })])
    src = EtherscanApiSource("poly", WALLET, "KEY", 137)
    with pytest.raises(RuntimeError, match="Invalid address format"):
        src._request("tokentx", 0)
    assert len(calls) == 1


def test_null_result_mid_fetch_does_not_drop_chain(monkeypatch):
    """txlist は通り、txlistinternal だけ一度 null が返っても、そのチェーンの取引が揃う。"""
    normal = {
        "hash": "0x20", "blockNumber": "100", "timeStamp": "1787000000",
        "from": OTHER, "to": WALLET, "value": "1000000000000000000",
        "gasUsed": "21000", "gasPrice": "1000000000", "isError": "0", "functionName": "",
    }
    calls = _install_fake_get(monkeypatch, [
        _FakeResponse({"status": "1", "message": "OK", "result": [normal]}),
        _FakeResponse(_NULL),
        _FakeResponse({"status": "1", "message": "OK",
                       "result": [_internal_rec("0x21", WALLET, "2512345678901234", block="101")]}),
        _FakeResponse({"status": "0", "message": "No transactions found", "result": []}),
    ])
    src = EtherscanApiSource("poly", WALLET, "KEY", 137)
    txs = src.fetch_all()
    assert [c["action"] for c in calls] == ["txlist", "txlistinternal", "txlistinternal", "tokentx"]
    by_hash = {t.tx_hash: t for t in txs}
    assert set(by_hash) == {"0x20", "0x21"}
    assert by_hash["0x21"].type == TxType.DEPOSIT
    assert by_hash["0x21"].received_asset == "MATIC"
    assert by_hash["0x21"].received_amount == Decimal("0.002512345678901234")
