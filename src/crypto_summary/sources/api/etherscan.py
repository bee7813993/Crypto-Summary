"""Etherscan V2 マルチチェーン API アダプタ（read-only）

Etherscan V2 API は単一の API キー + `chainid` パラメータで Ethereum / Arbitrum /
Polygon / Base / Optimism など 50+ チェーンの取引履歴を取得できる。
CSV のダウンロードが不要になり、ウォレットアドレスだけで自動取得できる。

必要な API キー権限:
  ✅ 読み取りのみ（ブロックエクスプローラーのデータは公開情報）
  ❌ 出金・送金権限という概念は存在しない（鍵の流出リスクが低い）
  api キーは https://etherscan.io/myapikey で無料発行。
  .env の ETHERSCAN_API_KEY か OS 環境変数で渡し、リポジトリには含めないこと。

取得アクション（module=account）:
  txlist          — 通常トランザクション（ETH 送受信・コントラクト呼び出し）
  txlistinternal  — 内部トランザクション（コントラクト内 ETH 転送）
  tokentx         — ERC-20 転送（スワップ内容）

API の JSON を Arbiscan CSV と同じ列名の dict に変換し、ArbiscanCsvSource の
分類ロジック（_build）をそのまま再利用する。

レート制限・ページング:
  無料枠は 5 calls/sec、かつ 2026-07-01 以降は 1 リクエスト最大 1,000 件に
  縮小される（https://docs.etherscan.io/changelog）。これに対応するため
  リクエスト間隔を空け、ブロック窓ページングで全件取得する。
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import httpx

from ...core.models import CanonicalTx
from ..evm.arbiscan import ArbiscanCsvSource

_BASE = "https://api.etherscan.io/v2/api"

# CLI のチェーン名 → Etherscan V2 chainid
CHAIN_IDS: dict[str, int] = {
    "ethereum": 1,
    "arbitrum": 42161,
    "polygon": 137,
    "base": 8453,
    "optimism": 10,
}

# chainid → ネイティブガストークンシンボル
# Polygon は 2024年9月に MATIC → POL に改名されたが、表示は MATIC のまま維持
_NATIVE_CURRENCY: dict[int, str] = {
    1: "ETH",
    42161: "ETH",
    137: "MATIC",
    8453: "ETH",
    10: "ETH",
}

_WEI = Decimal(10) ** 18
# 無料枠レート制限: 5 calls/sec → 安全側に 0.21 秒間隔（約 4.7 req/s）。
_RATE_LIMIT_SLEEP = 0.21
# 1 リクエストの待ち時間。Etherscan は初回（キャッシュ未ヒット）の応答が重く、
# polygon で 26〜30 秒かかることを実測している（応答後は 0.5 秒程度に落ち着く）。
# 30 秒だとその初回にぶつかって取りこぼすため、余裕を持たせる。
_TIMEOUT = 60.0
# タイムアウト・接続断・サーバエラー・一時的な API エラー時の試行回数（初回を含む）。
_MAX_ATTEMPTS = 3
# リトライ前の待機秒数（2 回目・3 回目…の順に使い、足りなければ最後の値を繰り返す）。
_RETRY_WAIT = (1.0, 3.0)
# 契約プランではそのチェーンを読めないときに API が返す文言の一部。
# 例: "Free API access is not supported for this chain. Please upgrade your api plan..."
_UNSUPPORTED_CHAIN_HINT = "not supported for this chain"
# 呼び出し回数の上限に当たったときに API が返す文言の一部。
# 例: "Max calls per sec rate limit reached (5/sec)"
_RATE_LIMIT_HINT = "rate limit"


class ChainNotSupportedError(RuntimeError):
    """契約中の API プランでは取得できないチェーン（無料枠の Base / Optimism など）。

    キーのプランを上げない限り毎回同じ応答になるため、呼び出し側は
    「失敗」ではなく「対象外」として扱う。毎回エラーとして見せない。
    """
# 1 リクエストあたりの最大取得件数。
# 2026-07-01 以降、無料枠は 10,000 → 1,000 件/リクエストに縮小されるため
# ブロック窓ページングで 1,000 件ずつ取得する。
# https://docs.etherscan.io/changelog
_PAGE_SIZE = 1000
# ページング暴走の上限（1,000 件 × 1,000 ページ = 100 万件で打ち切り）。
_MAX_PAGES = 1000
# 取得範囲の上限ブロック。どのチェーンの現在のブロック番号よりも十分大きくする。
# 以前は 99,999,999 を渡していたが、Arbitrum One はすでに 4 億ブロックを超えており、
# 範囲としてはそれより手前で切れていた。2026-12 時点の Etherscan はこの値を超える
# ブロックも返しているが、それは API 側の寛容な扱いに頼っているだけなので、
# 範囲そのものを正しく指定する。
_END_BLOCK = 9_999_999_999


def _ts(unix: str) -> str:
    """Unix 秒 → Arbiscan CSV と同じ "YYYY-MM-DD HH:MM:SS" (UTC)。"""
    return datetime.fromtimestamp(int(unix), tz=timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


def _method_name(rec: dict[str, Any]) -> str:
    """functionName ("claimTo(address)") から呼び出しメソッド名を取り出す。"""
    fn = (rec.get("functionName") or "").strip()
    if fn:
        return fn.split("(")[0]
    return (rec.get("methodId") or "").strip()


def _transient_api_error(data: dict[str, Any]) -> str | None:
    """応答は返ったが、時間を置けば直る類のエラーなら理由を返す。それ以外は None。

    - result が空（null・欠落）: 2026-12 に polygon で、同じウォレットの直前の
      リクエストは通っているのに次だけ `result: null` が返ることがあった。
      リスト（取引あり・取引なし）でもエラー文でもないので、取引が無いのか
      取れなかったのかが分からない。
    - 呼び出し回数の上限: 別の同期と重なると 5 calls/sec を超えることがある。

    無料プラン非対応・アドレス不正・キー不正などのエラー文は、待っても
    変わらないので対象にしない。
    """
    result = data.get("result")
    if result is None:
        return (
            f"結果が空のエラー応答が続きました"
            f"（status={data.get('status')!r}, message={data.get('message')!r}）"
        )
    if data.get("status") != "1" and isinstance(result, str) and _RATE_LIMIT_HINT in result.lower():
        return f"呼び出し回数の上限に当たり続けました: {result}"
    return None


class EtherscanApiSource(ArbiscanCsvSource):
    """Etherscan V2 API で EVM ウォレットの取引履歴を取得するアダプタ。"""

    def __init__(
        self,
        source_id: str,
        wallet_address: str,
        api_key: str,
        chainid: int,
        timeout: float = _TIMEOUT,
    ) -> None:
        super().__init__(source_id, wallet_address, _NATIVE_CURRENCY.get(chainid, "ETH"))
        self.api_key = api_key
        self.chainid = chainid
        self.timeout = timeout

    # ------------------------------------------------------------------
    # Public
    # ------------------------------------------------------------------

    def fetch_all(self, record_gas: bool = True) -> list[CanonicalTx]:
        """3 アクションを取得して CanonicalTx リストを返す。"""
        normal = self._to_normal_rows(self._get("txlist"))
        internal = self._to_internal_rows(self._get("txlistinternal"))
        erc20 = self._to_erc20_rows(self._get("tokentx"))
        return self._build(normal, erc20, internal, record_gas)

    # ------------------------------------------------------------------
    # HTTP
    # ------------------------------------------------------------------

    def _get(self, action: str) -> list[dict[str, Any]]:
        """account モジュールの 1 アクションを全件取得する（ページング込み）。

        無料枠の 1,000 件/リクエスト上限を超える履歴に対応するため、
        ブロック窓ページングを行う。startblock を直前ページ最終ブロックに
        進めながら、1 ページ未満が返るまで繰り返し全件を集約する。

        page/offset 方式はページ深度に上限（合計 10,000 件）があるため使わず、
        startblock を進める方式で件数無制限に取得できるようにしている。
        境界ブロックのレコードは次ページと重複しうるため重複排除する。
        """
        all_records: list[dict[str, Any]] = []
        seen: set[tuple] = set()
        startblock = 0
        for _ in range(_MAX_PAGES):
            page = self._request(action, startblock)
            if not page:
                break
            for rec in page:
                key = tuple(sorted(rec.items()))
                if key in seen:
                    continue
                seen.add(key)
                all_records.append(rec)
            if len(page) < _PAGE_SIZE:
                break  # 最終ページ
            last_block = int(page[-1].get("blockNumber", startblock) or startblock)
            if last_block <= startblock:
                # 同一ブロックに 1,000 件超 → これ以上ブロック窓を進められない。
                # 通常は起こり得ないため安全に打ち切る。
                break
            startblock = last_block
        return all_records

    def _fetch(self, params: dict[str, Any], action: str) -> dict[str, Any]:
        """一時的な失敗はリトライして、応答の JSON を返す。

        リトライするのは、タイムアウト・接続断・5xx・429 と、応答は返ったが
        時間を置けば直る API エラー（結果が空・呼び出し回数の上限。
        `_transient_api_error` を参照）。

        1 回の失敗で諦めると、そのチェーンの取引が丸ごと欠ける。
        しかも他チェーンが 1 件でも取れていれば同期は成功として報告されるため、
        欠けたことに気づけない。時間を置けば直る類の失敗は再試行する。

        それ以外の API エラー（無料プラン非対応など）は待っても変わらないので
        リトライしない。呼び出し元がそのまま例外にする。
        """
        last_error = ""
        for attempt in range(_MAX_ATTEMPTS):
            if attempt:
                time.sleep(_RETRY_WAIT[min(attempt - 1, len(_RETRY_WAIT) - 1)])
            time.sleep(_RATE_LIMIT_SLEEP)
            no_response = f"応答がありませんでした（1 回あたり {self.timeout:.0f} 秒待機）"
            try:
                resp = httpx.get(_BASE, params=params, timeout=self.timeout)
            except httpx.TransportError as e:  # タイムアウト・接続断など
                last_error = f"{no_response}: {e}"
                continue
            if resp.status_code == 429 or resp.status_code >= 500:
                last_error = f"{no_response}: HTTP {resp.status_code}"
                continue
            resp.raise_for_status()
            data = resp.json()
            reason = _transient_api_error(data)
            if reason:
                last_error = reason
                continue
            return data

        raise RuntimeError(
            f"Etherscan API error ({action}): {_MAX_ATTEMPTS} 回試行しても{last_error}"
        )

    def _request(self, action: str, startblock: int) -> list[dict[str, Any]]:
        """1 ページ分（最大 _PAGE_SIZE 件）を HTTP で取得する。"""
        params = {
            "chainid": self.chainid,
            "module": "account",
            "action": action,
            "address": self.wallet,
            "startblock": startblock,
            "endblock": _END_BLOCK,
            "page": 1,
            "offset": _PAGE_SIZE,
            "sort": "asc",
            "apikey": self.api_key,
        }
        data = self._fetch(params, action)
        result = data.get("result")
        # status="0" は「取引なし」(message="No transactions found") かエラー
        if data.get("status") != "1":
            if isinstance(result, list):
                return []
            # result が文字列ならエラーメッセージ
            if _UNSUPPORTED_CHAIN_HINT in str(result).lower():
                raise ChainNotSupportedError(str(result))
            raise RuntimeError(f"Etherscan API error ({action}): {result}")
        return result if isinstance(result, list) else []

    # ------------------------------------------------------------------
    # JSON → CSV列名 dict 変換
    # ------------------------------------------------------------------

    def _to_normal_rows(self, recs: list[dict]) -> list[dict[str, str]]:
        rows = []
        for r in recs:
            value = Decimal(r.get("value", "0")) / _WEI
            to = (r.get("to") or "").lower()
            frm = (r.get("from") or "").lower()
            gas_used = Decimal(r.get("gasUsed", "0"))
            gas_price = Decimal(r.get("gasPrice", "0"))
            fee = gas_used * gas_price / _WEI
            rows.append({
                "Transaction Hash": r.get("hash", ""),
                "DateTime (UTC)": _ts(r.get("timeStamp", "0")),
                "From": frm,
                "To": to,
                "Value_IN(ETH)": str(value) if to == self.wallet else "0",
                "Value_OUT(ETH)": str(value) if frm == self.wallet else "0",
                "TxnFee(ETH)": str(fee),
                "ErrCode": "execution reverted" if r.get("isError") == "1" else "",
                "Method": _method_name(r),
            })
        return rows

    def _to_internal_rows(self, recs: list[dict]) -> list[dict[str, str]]:
        rows = []
        for r in recs:
            if r.get("isError") == "1":
                continue  # 失敗した内部呼び出しは ETH 移動なし
            value = Decimal(r.get("value", "0")) / _WEI
            to = (r.get("to") or "").lower()
            frm = (r.get("from") or "").lower()
            rows.append({
                "Transaction Hash": r.get("hash", ""),
                "DateTime (UTC)": _ts(r.get("timeStamp", "0")),
                "From": frm,
                "TxTo": to,
                "Value_IN(ETH)": str(value) if to == self.wallet else "0",
                "Value_OUT(ETH)": str(value) if frm == self.wallet else "0",
            })
        return rows

    def _to_erc20_rows(self, recs: list[dict]) -> list[dict[str, str]]:
        rows = []
        for r in recs:
            try:
                dec = int(r.get("tokenDecimal") or 0)
            except ValueError:
                dec = 0
            raw = Decimal(r.get("value", "0"))
            amount = raw / (Decimal(10) ** dec) if dec else raw
            rows.append({
                "Transaction Hash": r.get("hash", ""),
                "DateTime (UTC)": _ts(r.get("timeStamp", "0")),
                "From": (r.get("from") or "").lower(),
                "To": (r.get("to") or "").lower(),
                "TokenValue": str(amount),
                "ContractAddress": (r.get("contractAddress") or "").lower(),
                "TokenName": r.get("tokenName") or "",
                "TokenSymbol": r.get("tokenSymbol") or "",
            })
        return rows
