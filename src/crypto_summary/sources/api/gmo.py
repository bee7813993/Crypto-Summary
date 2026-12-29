"""GMOコイン（暗号資産）Private API アダプタ（read-only）

必要な API キーの機能: 参照系のみ
  ✅ 資産残高を取得 / 最新の約定一覧 / 約定情報取得
  ✅ 日本円の入金履歴・出金履歴 / 暗号資産の預入履歴・送付履歴
  ✅ 取引所のレバレッジ手数料・取引手数料返金履歴
  ❌ 注文・口座振替・暗号資産の送付依頼 は付与しないこと（セキュリティ要件）

環境変数（CLI 用。`.env` または OS 環境変数）:
  GMO_API_KEY    : APIキー
  GMO_API_SECRET : APIシークレット

取得エンドポイントと制約（https://api.coin.z.com/docs/）:
  /v1/latestExecutions               銘柄ごと。**直近 1 日分だけ**
  /v1/executions?orderId=            注文 1 件の約定（1 日より前の約定も含めて揃える）
  /v1/account/fiatDeposit|fiatWithdrawal/history   日本円。1 回 30 分幅まで
  /v1/account/deposit|withdrawal/history           暗号資産。銘柄ごと・1 回 30 分幅まで
  /v1/account/exchangeFee/history    手数料の返金。1 回 7 日幅まで

約定は過去へ遡る方法が無く、1 日より前の売買は取引レポート CSV（sources/jp/gmo.py）で
入れる。入出金と返金は 1 回の幅に上限があるだけなので、期間を区切れば過去も取れる。
販売所の取引は API に無い。レバレッジ取引の約定と手数料は API で取れるが、まだ取り込まない
（CSV アダプタも未対応で、取れなかった期間を補う手段が無いため）。

認証: API-KEY / API-TIMESTAMP(ms) / API-SIGN
  sign = HMAC_SHA256(secret, timestamp + method + path)。path は /v1 から始め、
  /private とクエリ文字列は含めない。
"""
from __future__ import annotations

import hashlib
import hmac
import time
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from typing import Any, Callable, Iterable

import httpx

from ...core.models import CanonicalTx, TxType
from ..jp.gmo_match import API_KIND, API_MARK, trade_key

_BASE = "https://api.coin.z.com"
_JST = timezone(timedelta(hours=9))

#: 約定 API が返す期間。これより前の売買は API では取れない。
EXECUTION_WINDOW = timedelta(days=1)
#: 入出金の履歴 API が 1 回で受け付ける幅（超えると ERR-846）。
_TRANSFER_STEP = timedelta(minutes=30)
#: 手数料返金の履歴 API が 1 回で受け付ける幅（日）。
_FEE_DAYS = 7
_PAGE_LIMIT = 100
_MAX_PAGES = 200          # 安全弁（無限ループ防止）

# 上限は 1 秒 20 回（口座単位。自動売買などと共有）。半分に抑えて呼ぶ。
_MIN_INTERVAL = 0.1
_RETRY_WAITS = (1.0, 3.0, 8.0)

# 時間をおけば通るエラー: 呼出上限・サーバー利用不可・混雑・履歴取得のタイムアウト
_TRANSIENT_CODES = frozenset({"ERR-5003", "ERR-554", "ERR-626", "ERR-5016"})
_HINTS: dict[str, str] = {
    "ERR-5010": "APIシークレットが正しいか確認してください",
    "ERR-5011": "APIキーが正しいか確認してください",
    "ERR-5012": "APIキーが有効か、必要な機能が許可されているか、IP制限の対象になっていないか"
                "確認してください",
    "ERR-5008": "サーバーの時計が遅れています",
    "ERR-5009": "サーバーの時計が進んでいます",
    "ERR-5201": "定期メンテナンス中です。終わってから同期してください",
    "ERR-5202": "緊急メンテナンス中です。終わってから同期してください",
}


class GmoApiError(ValueError):
    """GMOコイン API のエラー（利用者に見せる文）。"""

    def __init__(self, message: str, codes: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.codes = codes


def _d(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def _parse_ts(value: str) -> datetime:
    """"2024-01-15T12:34:56.789Z"（UTC）→ aware datetime。"""
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def _fmt_ts(value: datetime) -> str:
    u = value.astimezone(timezone.utc)
    return u.strftime("%Y-%m-%dT%H:%M:%S.") + f"{u.microsecond // 1000:03d}Z"


# ---------------------------------------------------------------------------
# クライアント
# ---------------------------------------------------------------------------

class GmoApiClient:
    """署名・呼び出し間隔・再試行だけを受け持つ薄いクライアント。"""

    def __init__(
        self, api_key: str, api_secret: str, *,
        base_url: str = _BASE,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._key = api_key
        self._secret = api_secret.encode()
        self._http = httpx.Client(base_url=base_url, timeout=30, transport=transport)
        self._sleep = sleep
        self._last_call: float | None = None

    def _headers(self, path: str) -> dict[str, str]:
        ts = str(int(time.time() * 1000))
        sign = hmac.new(self._secret, (ts + "GET" + path).encode(), hashlib.sha256).hexdigest()
        return {"API-KEY": self._key, "API-TIMESTAMP": ts, "API-SIGN": sign}

    def _throttle(self) -> None:
        if self._last_call is not None:
            wait = _MIN_INTERVAL - (time.monotonic() - self._last_call)
            if wait > 0:
                self._sleep(wait)
        self._last_call = time.monotonic()

    def _call(self, url: str, params: dict | None, path: str | None) -> Any:
        """1 回呼ぶ。path があれば署名を付ける。status != 0 は GmoApiError。"""
        self._throttle()
        # 署名の時刻は呼び出しの直前に取る（再試行でも取り直す）
        headers = self._headers(path) if path else None
        resp = self._http.get(url, params=params, headers=headers)
        try:
            body = resp.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or "status" not in body:
            code = "ERR-626" if resp.status_code in (429, 502, 503, 504) else ""
            raise GmoApiError(f"HTTP {resp.status_code}（{url}）", (code,) if code else ())
        if body["status"] == 0:
            return body.get("data")
        messages = [m for m in body.get("messages") or [] if isinstance(m, dict)]
        codes = tuple(str(m.get("message_code") or "") for m in messages)
        detail = " / ".join(
            f"{m.get('message_code')} {m.get('message_string') or ''}".strip() for m in messages
        ) or f"status={body['status']}"
        hints = [_HINTS[c] for c in codes if c in _HINTS]
        raise GmoApiError(f"{detail}（{url}）" + ("。" + "。".join(hints) if hints else ""), codes)

    def _get(self, url: str, params: dict | None, path: str | None) -> Any:
        for wait in (*_RETRY_WAITS, None):
            try:
                return self._call(url, params, path)
            except GmoApiError as e:
                if wait is None or not _TRANSIENT_CODES.intersection(e.codes):
                    raise
            except httpx.TransportError as e:
                if wait is None:
                    raise GmoApiError(f"通信に失敗しました（{url}）: {e or type(e).__name__}") from e
            self._sleep(wait)
        raise AssertionError("unreachable")

    def private(self, path: str, params: dict | None = None) -> Any:
        return self._get("/private" + path, params, path)

    def public(self, path: str, params: dict | None = None) -> Any:
        return self._get("/public" + path, params, None)

    def close(self) -> None:
        self._http.close()


def _rows(data: Any) -> list[dict]:
    """data の行。配列のまま返る API と {"list": [...]} の API がある（0 件では list が無い）。"""
    if isinstance(data, dict):
        data = data.get("list")
    return [r for r in data or [] if isinstance(r, dict)]


# ---------------------------------------------------------------------------
# CanonicalTx 変換
# ---------------------------------------------------------------------------

def executions_to_txs(items: Iterable[dict], source_id: str) -> list[CanonicalTx]:
    """現物の約定 → TRADE。取引レポート CSV と同じ単位・同じ金額・同じ ID にする。

    CSV アダプタは (日時の分, 注文ID, 銘柄, 売買) ごとに約定を合算し、手数料込みの
    日本円受渡金額を正味の JPY として使う。API でも同じになるよう組み立てる:
      約定金額 = 数量 × レート（円未満は 買=切り上げ・売=切り捨て。約定ごと）
      受渡金額 = 買: 約定金額 + 手数料 / 売: 約定金額 - 手数料（Maker の手数料は負）
    """
    groups: dict[tuple[str, str, str, str], list[dict]] = {}
    for it in items:
        symbol = str(it.get("symbol") or "").upper()
        side = {"BUY": "買", "SELL": "売"}.get(str(it.get("side") or "").upper())
        if not symbol or "_" in symbol or side is None:
            continue  # BTC_JPY などはレバレッジ取引（未対応）
        minute = _parse_ts(it["timestamp"]).astimezone(_JST).strftime("%Y/%m/%d %H:%M")
        groups.setdefault((minute, str(it.get("orderId") or ""), symbol, side), []).append(it)

    txs: list[CanonicalTx] = []
    for (minute, order_id, symbol, side), fills in groups.items():
        qty = jpy = Decimal(0)
        for f in fills:
            size, price = Decimal(str(f["size"])), Decimal(str(f["price"]))
            fee = _d(f.get("fee")) or Decimal(0)
            qty += size
            if side == "買":
                jpy += (size * price).to_integral_value(ROUND_CEILING) + fee
            else:
                jpy += (size * price).to_integral_value(ROUND_FLOOR) - fee
        crypto, yen = (symbol, qty), ("JPY", jpy)
        received, sent = (crypto, yen) if side == "買" else (yen, crypto)
        ts = datetime.strptime(minute, "%Y/%m/%d %H:%M").replace(tzinfo=_JST)
        txs.append(CanonicalTx(
            id=CanonicalTx.make_id(
                source_id, trade_key("取引所現物取引", minute, order_id, symbol, side)),
            source=source_id,
            timestamp=ts.astimezone(timezone.utc),
            type=TxType.TRADE,
            received_asset=received[0], received_amount=received[1],
            sent_asset=sent[0], sent_amount=sent[1],
            raw={API_MARK: "gmo", API_KIND: "execution", "order_id": order_id,
                 "fills": len(fills), "executions": fills},
        ))
    return txs


def transfer_to_tx(item: dict, source_id: str, *, deposit: bool) -> CanonicalTx | None:
    """入出金（日本円・暗号資産）1 件 → DEPOSIT / WITHDRAW。"""
    asset = str(item.get("symbol") or "").upper()
    amount = _d(item.get("amount"))
    if not asset or not amount or amount <= 0 or not item.get("timestamp"):
        return None
    if item.get("status") not in (None, "EXECUTED"):
        return None
    fee = _d(item.get("fee"))
    tx_hash = item.get("txHash") or None
    kind = "deposit" if deposit else "withdrawal"
    flow = (
        {"received_asset": asset, "received_amount": amount} if deposit
        else {"sent_asset": asset, "sent_amount": amount}
    )
    return CanonicalTx(
        id=CanonicalTx.make_id(
            source_id, f"api|{kind}|{asset}|{item['timestamp']}|{item['amount']}|{tx_hash or ''}"),
        source=source_id,
        timestamp=_parse_ts(item["timestamp"]),
        type=TxType.DEPOSIT if deposit else TxType.WITHDRAW,
        fee_asset=asset if fee else None,
        fee_amount=abs(fee) if fee else None,
        tx_hash=tx_hash,
        raw={**item, API_MARK: "gmo", API_KIND: kind},
        **flow,
    )


def fee_refund_to_tx(item: dict, source_id: str) -> CanonicalTx | None:
    """現物の取引手数料の返金（営業日 × 銘柄で 1 行）→ REWARD。"""
    if item.get("feeType") != "SPOT_FEE_REFUND":
        return None  # レバレッジ手数料とその返金は未対応
    amount = _d(item.get("deliveryAmount"))
    if not amount or amount <= 0:
        return None
    symbol = str(item.get("symbol") or "").upper()
    return CanonicalTx(
        id=CanonicalTx.make_id(source_id, f"api|fee_refund|{symbol}|{item['deliveryDate']}"),
        source=source_id,
        timestamp=_parse_ts(item["deliveryDatetime"]),
        type=TxType.REWARD,
        received_asset="JPY",
        received_amount=amount,
        label=f"手数料返金({symbol})",
        raw={**item, API_MARK: "gmo", API_KIND: "fee_refund"},
    )


# ---------------------------------------------------------------------------
# API ソース
# ---------------------------------------------------------------------------

class GmoApiSource:
    """GMOコイン API から直近の履歴を取得して CanonicalTx にする（read-only）。

    取得できなかったが同期は続けられるものは warnings に積む。
    """

    def __init__(
        self, source_id: str, api_key: str, api_secret: str, *,
        client: GmoApiClient | None = None,
    ) -> None:
        self.source_id = source_id
        self.warnings: list[str] = []
        self._client = client or GmoApiClient(api_key, api_secret)

    def close(self) -> None:
        self._client.close()

    # -- 売買 ---------------------------------------------------------------

    def fetch_trades(self) -> list[CanonicalTx]:
        """直近 1 日の現物の売買。"""
        symbols = [
            str(r.get("symbol") or "") for r in _rows(self._client.public("/v1/symbols"))
        ]
        found: dict[Any, dict] = {}
        for symbol in symbols:
            if symbol and "_" not in symbol:
                for it in self._latest_executions(symbol):
                    found[it.get("executionId")] = it

        # 1 日の境目にかかった注文は約定の一部しか返らない。注文ごとに引き直して揃える
        # （1 日より前の約定も、その注文の分は取れる）。
        for order_id in sorted({str(it["orderId"]) for it in found.values() if it.get("orderId")}):
            try:
                rows = _rows(self._client.private("/v1/executions", {"orderId": order_id}))
            except GmoApiError as e:
                self.warnings.append(
                    f"注文 {order_id} の約定の全件を確認できませんでした（直近1日分だけ反映）: {e}")
                continue
            for it in rows:
                found[it.get("executionId")] = it
        return executions_to_txs(found.values(), self.source_id)

    def _latest_executions(self, symbol: str) -> list[dict]:
        out: list[dict] = []
        for page in range(1, _MAX_PAGES + 1):
            rows = _rows(self._client.private(
                "/v1/latestExecutions", {"symbol": symbol, "page": page, "count": _PAGE_LIMIT}))
            out.extend(rows)
            if len(rows) < _PAGE_LIMIT:
                break
        return out

    # -- 入出金 -------------------------------------------------------------

    def transfer_symbols(self, seen: Iterable[str]) -> list[str]:
        """入出金を調べる銘柄。

        30 分幅 × 銘柄ごとにしか引けず、全銘柄だと 1 日分で 2,000 回を超える。
        いま残高のある銘柄と、この口座で動いたことのある銘柄（seen）に絞る。
        """
        balances = {
            str(r.get("symbol") or "").upper(): _d(r.get("amount")) or Decimal(0)
            for r in _rows(self._client.private("/v1/account/assets"))
        }
        balances.pop("JPY", None)
        known = {s.upper() for s in seen}
        # 取り扱いの終わった銘柄は残高の一覧に無い。渡すとエラーになるので外す
        return sorted(s for s, amount in balances.items() if s and (amount or s in known))

    def fetch_transfers(
        self, since: datetime, until: datetime, symbols: Iterable[str],
    ) -> list[CanonicalTx]:
        """since〜until に完了した日本円・暗号資産の入出金。"""
        targets: list[tuple[str, dict, bool]] = [
            ("/v1/account/fiatDeposit/history", {}, True),
            ("/v1/account/fiatWithdrawal/history", {}, False),
        ]
        for s in symbols:
            targets.append(("/v1/account/deposit/history", {"symbol": s}, True))
            targets.append(("/v1/account/withdrawal/history", {"symbol": s}, False))

        txs: dict[str, CanonicalTx] = {}   # 区間の境目で重なった行は ID でまとまる
        start = since
        while start < until:
            end = min(start + _TRANSFER_STEP, until)
            window = {"fromTimestamp": _fmt_ts(start), "toTimestamp": _fmt_ts(end)}
            for path, params, deposit in targets:
                for item in _rows(self._client.private(path, {**params, **window})):
                    tx = transfer_to_tx(item, self.source_id, deposit=deposit)
                    if tx:
                        txs[tx.id] = tx
            start = end
        return list(txs.values())

    # -- 手数料の返金 -------------------------------------------------------

    def fetch_fee_refunds(self, since: datetime, now: datetime) -> list[CanonicalTx]:
        """since 以降（最低でも直近 7 日）の現物の取引手数料の返金。"""
        # 営業日は 6:00〜翌 5:59（日本時間）。未来の営業日を渡すとエラーになる
        last, first = ((t.astimezone(_JST) - timedelta(hours=6)).date() for t in (now, since))
        # 明細は営業日が終わってから作られるので、since の少し前の営業日から見る
        first = min(first - timedelta(days=2), last - timedelta(days=_FEE_DAYS))
        txs: list[CanonicalTx] = []
        while first <= last:
            end = min(first + timedelta(days=_FEE_DAYS), last)
            txs.extend(self._fee_refunds(first, end))
            first = end + timedelta(days=1)
        return txs

    def _fee_refunds(self, first: date, last: date) -> list[CanonicalTx]:
        params: dict[str, Any] = {
            "fromDate": f"{first:%Y%m%d}", "toDate": f"{last:%Y%m%d}", "count": _PAGE_LIMIT}
        txs: list[CanonicalTx] = []
        for _ in range(_MAX_PAGES):
            data = self._client.private("/v1/account/exchangeFee/history", params) or {}
            txs.extend(
                tx for it in _rows(data) if (tx := fee_refund_to_tx(it, self.source_id)))
            cursor = (data.get("pagination") or {}).get("cursor") if isinstance(data, dict) else None
            if not cursor:
                break
            params = {**params, "cursor": cursor}
        return txs
