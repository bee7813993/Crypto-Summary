"""Aptos Indexer GraphQL API アダプタ（Aptos ウォレット用、read-only）

Aptos Labs の Indexer（Hasura GraphQL）から `fungible_asset_activities` を取得し
CanonicalTx に変換する。フルノード REST の `/accounts/{addr}/transactions` は
「そのアカウントが送信した」トランザクションしか返さず受取が漏れるため、
残高変動イベントをそのまま持つ Indexer を採用している。

`fungible_asset_activities` は Coin (v1) と Fungible Asset (v2) の残高変動を
1つのテーブルに統合しているため、APT のような旧 Coin 資産と
Aptos ネイティブ USDC のような FA 資産を同じクエリで拾える。

API キー権限:
  ✅ 読み取りのみ（ブロックチェーンデータは公開情報）
  ❌ 送金・出金権限は存在しない（秘密鍵と無関係）
  キーは任意。未設定でも動作するが、匿名アクセスは IP 単位の厳しい
  レート制限（40,000 CU / 300 秒）があり、履歴が多いと 429 で失敗する。
  https://geomi.dev （Aptos Build）で無料発行し、.env の APTOS_API_KEY に設定。

アドレス表記:
  Indexer は Aptos アドレスを「0x + 64桁ゼロ埋め」に正規化して保存する。
  ウォレットが短縮形（先頭ゼロ省略）で表示するアドレスをそのまま渡すと
  1件もヒットしないため、問い合わせ前に必ずゼロ埋めする。

トランザクション識別子:
  `fungible_asset_activities` はトランザクションハッシュを持たず
  `transaction_version`（チェーン全体で一意の連番）で識別する。
  Aptos Explorer も version で参照できる（explorer.aptoslabs.com/txn/<version>）ため
  これを tx_hash として記録する。

ページング:
  transaction_version 昇順のキーセットページング。1ページ最大 _PAGE_SIZE 件を
  取得し、最後の version を次ページの下限（_gte）にする。境界の version は
  次ページと重複しうるので (version, event_index) で重複排除する。

ガス代の支払者:
  ガス代は「実際に支払ったアドレス」に計上する。通常の取引は送信元（sender）、
  スポンサー付き取引（署名が fee_payer_signature）は署名の fee_payer_address が払う。
  Indexer はガス代の行を常に送信元の owner_address で記録し、支払者は
  gas_fee_payer_address に別に持つ（通常の取引では空）。そのため送信元の履歴に
  ガス代の行が出ても、スポンサー付きなら送信元の支出ではない。

  - 支払者がこのウォレット → このウォレットのガス代として記録する
  - 支払者が別のアドレス → 記録しない。台帳の照合記録（excluded_transactions）に
    支払者つきで残せるよう excluded_gas に控える。支払者が自分の別ウォレットなら、
    そのウォレットの同期で計上される
  - 支払者を特定できない → 記録も除外もせず unresolved_gas に控えて警告する（要確認）

  gas_fee_payer_address での絞り込みは Indexer に索引が無くタイムアウトするため、
  「このウォレットが他人の取引のガス代を払った」分は account_transactions
  （支払者も含めて関わったアカウントを持つ）から version を集め、その version の
  ガス代の行の支払者を見て拾う。

  支払者が空のときは、署名種別（user_transactions.parent_signature_type）が
  fee_payer_signature でないことを確かめてから送信元を支払者とする。スポンサー付き
  なのに支払者が空、または署名種別が分からないときは取引原本（フルノード REST。
  古い version は刈り込まれているのでアーカイブノード）を取り直して決める。

  金額は octa（10^-8 APT）の整数で `gas_used × gas_unit_price −
  storage_fee_refund_octas` を求めてから APT に直す。Indexer のガス代の行の
  amount は gas_used × gas_unit_price、storage_refund_amount は
  storage_fee_refund_octas そのもの。
"""
from __future__ import annotations

import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

import httpx

from ...core.models import CanonicalTx, TxType

if TYPE_CHECKING:
    from ...core.ledger import Ledger

_ENDPOINT = "https://api.mainnet.aptoslabs.com/v1/graphql"
# 取引原本（フルノード REST API）。フルノードは古い version を刈り込むので、
# 410（version_pruned）が返ったらアーカイブノードに聞き直す。
_REST_ENDPOINT = "https://api.mainnet.aptoslabs.com/v1"
_ARCHIVE_REST_ENDPOINT = "https://archive.mainnet.aptoslabs.com/v1"
_ZERO = Decimal("0")
_DUST = Decimal("0.000001")
_OCTAS_PER_APT = Decimal(10) ** 8
_PAGE_SIZE = 100
_MAX_PAGES = 500      # 100 件 × 500 ページ = 最大 50,000 件
# 1つの version に _PAGE_SIZE 件超のアクティビティがあるとキーセットが進まなくなる。
# そのときだけ version 指定で一括取得して次へ進む（下記 _drain_version）。
_DRAIN_LIMIT = 1000
# version を _in で並べて問い合わせるときの 1 回あたりの上限
_IN_BATCH = 100
_RATE_LIMIT_SLEEP = 0.2
# タイムアウト・接続断・サーバエラー時の試行回数（初回を含む）。
# Indexer は 1 回の問い合わせを 10 秒で打ち切って 408 を返す。同じ問い合わせが
# すぐ返ることも打ち切られることもあるため、1 回の失敗では諦めない。
_MAX_ATTEMPTS = 3
# リトライ前の待機秒数（2 回目・3 回目…の順に使い、足りなければ最後の値を繰り返す）。
_RETRY_WAIT = (2.0, 5.0)

# スポンサー付き取引（ガス代を送信元以外が払う）の署名種別
_FEE_PAYER_SIGNATURE = "fee_payer_signature"

# APT のネイティブ資産。Coin(v1) 型と FA(v2) メタデータアドレスは同一資産なので統合する。
# Indexer は移行済み Coin のアクティビティを Coin 型（0x1::aptos_coin::AptosCoin）
# 側に寄せて記録するが、FA アドレスで来ても APT として扱えるようにしておく。
_APT_COIN_TYPE = "0x1::aptos_coin::AptosCoin"
_APT_FA_ADDRESS = "0x" + "0" * 63 + "a"

# metadata が引けなかったときのフォールバック（ネイティブ APT のみ確実に名付ける）
_KNOWN_ASSETS: dict[str, tuple[str, int]] = {
    _APT_COIN_TYPE: ("APT", 8),
    _APT_FA_ADDRESS: ("APT", 8),
}

# スパム判定: 非 ASCII 文字（ホモグラフ攻撃）or URL / 宣伝文句。EVM / Solana 版と同じ方針。
_PHISHING_RE = re.compile(
    r"t\.me/|https?://|\.(com|io|net|org|xyz|top)/|"
    r"get\s+reward|claim\s+at|visit\s+|free\s*airdrop",
    re.IGNORECASE,
)

_HEX_RE = re.compile(r"^[0-9a-f]{1,64}$")

_ACTIVITY_FIELDS = """
    transaction_version
    event_index
    owner_address
    asset_type
    amount
    type
    is_gas_fee
    gas_fee_payer_address
    storage_refund_amount
    entry_function_id_str
    transaction_timestamp
    metadata { symbol name decimals }
"""

# 並べ替えは transaction_version だけにする。event_index の第2キーを足すと
# アクティビティの多いアドレスで Indexer 側がソートしきれず 408 になることがあり、
# こちらは version 単位で集計するので同一 version 内の順序に依存しない。
# 1 version が 1 ページに収まらない場合だけ _drain_version で取り切る。
_QUERY = """
query WalletActivities($owner: String!, $from: bigint!, $limit: Int!) {
  fungible_asset_activities(
    where: {owner_address: {_eq: $owner}, transaction_version: {_gte: $from}}
    order_by: {transaction_version: asc}
    limit: $limit
  ) {%s}
}
""" % _ACTIVITY_FIELDS

_DRAIN_QUERY = """
query VersionActivities($owner: String!, $version: bigint!, $limit: Int!) {
  fungible_asset_activities(
    where: {owner_address: {_eq: $owner}, transaction_version: {_eq: $version}}
    order_by: [{event_index: asc}]
    limit: $limit
  ) {%s}
}
""" % _ACTIVITY_FIELDS

# このウォレットが関わった version の一覧。送信元・受取先に加えて、
# ガス代を払っただけのアカウント（fee payer）もここに出る。
_ACCOUNT_VERSIONS_QUERY = """
query AccountVersions($owner: String!, $after: bigint!, $limit: Int!) {
  account_transactions(
    where: {account_address: {_eq: $owner}, transaction_version: {_gt: $after}}
    order_by: {transaction_version: asc}
    limit: $limit
  ) { transaction_version }
}
"""

# 指定 version のガス代の行（owner_address は送信元、支払者は gas_fee_payer_address）
_GAS_ROWS_QUERY = """
query GasRows($versions: [bigint!]!) {
  fungible_asset_activities(
    where: {transaction_version: {_in: $versions}, is_gas_fee: {_eq: true}}
  ) {%s}
}
""" % _ACTIVITY_FIELDS

# 指定 version の署名種別（fee_payer_signature ならスポンサー付き）
_SIGNATURE_TYPES_QUERY = """
query SignatureTypes($versions: [bigint!]!) {
  user_transactions(where: {version: {_in: $versions}}) {
    version
    parent_signature_type
  }
}
"""


def _d(v: Any) -> Decimal:
    try:
        return Decimal(str(v))
    except (InvalidOperation, TypeError):
        return _ZERO


def _octas(v: Any) -> int:
    """octa 単位の数量を整数で返す（Indexer は数値・文字列のどちらでも返しうる）。"""
    try:
        return int(Decimal(str(v)))
    except (InvalidOperation, TypeError, ValueError):
        return 0


def normalize_address(addr: str) -> str:
    """Aptos アドレスを Indexer の保存形式（0x + 64桁ゼロ埋め小文字）に正規化する。

    ウォレットは先頭ゼロを省いた短縮形を表示することがあり
    （例: 0x75b4… の実体は 0x075b4…）、そのまま問い合わせるとヒットしない。
    """
    a = addr.strip().lower()
    if a.startswith("0x"):
        a = a[2:]
    if not _HEX_RE.match(a):
        raise ValueError(f"Aptos アドレスとして解釈できません: {addr}")
    return "0x" + a.rjust(64, "0")


def _normalize_or_none(addr: Any) -> str | None:
    """正規化したアドレス。空・解釈できない値なら None（照合に使えないもの）。"""
    if not isinstance(addr, str) or not addr.strip():
        return None
    try:
        return normalize_address(addr)
    except ValueError:
        return None


def _short_asset(asset_type: str) -> str:
    """シンボル未解決時の表示用に asset_type を短縮する。"""
    if not asset_type:
        return "UNKNOWN"
    return asset_type if len(asset_type) <= 13 else f"{asset_type[:8]}…{asset_type[-5:]}"


def _is_spam(symbol: str, name: str) -> bool:
    """スパム / フィッシングトークンを判定する。"""
    for text in (symbol, name):
        if not text:
            continue
        if not text.isascii():
            return True
        if _PHISHING_RE.search(text):
            return True
    return False


def _parse_ts(s: str) -> datetime:
    """Indexer の timestamp（UTC・タイムゾーン表記なし）を aware な datetime にする。"""
    txt = (s or "").strip().replace(" ", "T")
    if txt.endswith("Z"):
        txt = txt[:-1]
    try:
        return datetime.fromisoformat(txt).replace(tzinfo=timezone.utc)
    except ValueError:
        return datetime.fromtimestamp(0, tz=timezone.utc)


def _server_message(resp: httpx.Response) -> str:
    """レスポンスからサーバーの説明を取り出す（GraphQL の errors[].message 優先）。"""
    try:
        data = resp.json()
    except ValueError:
        return resp.text.strip()[:200] or f"HTTP {resp.status_code}"
    if isinstance(data, dict) and data.get("message"):
        return str(data["message"])[:200]  # フルノード REST のエラー形式
    errors = data.get("errors") if isinstance(data, dict) else None
    if isinstance(errors, list) and errors:
        return "; ".join(
            str(e.get("message", e)) if isinstance(e, dict) else str(e)
            for e in errors
        )
    return str(data)[:200]


def _masked_key(api_key: str | None) -> str:
    """キーの取り違えを見分けられる範囲だけ見せる（全体はログに出さない）。

    先頭は種別（aptoslabs_ = サーバー用 / AG- = ブラウザ用）の判別に要る。
    末尾はコピー時の欠けに気づくために要る。
    """
    if not api_key:
        return "なし（匿名アクセス）"
    if len(api_key) <= 12:
        return f"{api_key[:4]}…（{len(api_key)}文字）"
    return f"{api_key[:10]}…{api_key[-4:]}（{len(api_key)}文字）"


def _method_name(entry_function: str) -> str:
    """entry_function_id_str ("0x1::aptos_account::transfer") から関数名を取り出す。"""
    fn = (entry_function or "").strip()
    if not fn:
        return "transfer"
    return fn.rsplit("::", 1)[-1] or "transfer"


def _direction(event_type: str) -> int:
    """イベント型から残高の増減方向を返す（+1 受取 / −1 送出 / 0 変化なし）。

    Coin(v1) は 0x1::coin::DepositEvent / WithdrawEvent と新形式の
    0x1::coin::CoinDeposit / CoinWithdraw、FA(v2) は
    0x1::fungible_asset::Deposit / Withdraw。いずれも型名の末尾で判別できる。
    """
    t = event_type.rsplit("::", 1)[-1]
    if t.endswith("Deposit") or t.endswith("DepositEvent"):
        return 1
    if t.endswith("Withdraw") or t.endswith("WithdrawEvent"):
        return -1
    return 0


# ----------------------------------------------------------------------
# ガス代の支払者
# ----------------------------------------------------------------------

@dataclass(frozen=True)
class GasCharge:
    """1 トランザクションのガス代と、それを実際に支払ったアドレス。"""

    version: int
    timestamp: datetime
    sender: str                 # 送信元（正規化済み）
    payer: str | None           # 支払者（正規化済み）。特定できなければ None
    gas_octas: int              # gas_used × gas_unit_price
    refund_octas: int           # storage_fee_refund_octas
    signature_type: str | None  # fee_payer_signature ならスポンサー付き
    payer_source: str           # 支払者を何で決めたか: indexer / original / unresolved
    entry_function: str = ""
    note: str = ""              # 特定できなかった理由

    @property
    def net_octas(self) -> int:
        """正味のガス代（octa）= gas_used × gas_unit_price − storage_fee_refund_octas。"""
        return self.gas_octas - self.refund_octas

    @property
    def net_apt(self) -> Decimal:
        return Decimal(self.net_octas) / _OCTAS_PER_APT

    def evidence(self) -> dict[str, Any]:
        """照合用の記録（台帳の raw / 照合記録の evidence に残す）。"""
        return {
            "version": self.version,
            "sender": self.sender,
            "gas_payer": self.payer,
            "signature_type": self.signature_type,
            "payer_source": self.payer_source,
            "gas_octas": self.gas_octas,
            "storage_refund_octas": self.refund_octas,
            "net_octas": self.net_octas,
            "entry_function": self.entry_function,
        }


@dataclass(frozen=True)
class ExcludedGas:
    """このウォレットが送信した取引だが、別のアドレスが負担したガス代。

    tx は以前の版が送信元の支出として記録していた FEE 行と同じ id・内容。
    台帳にあれば照合記録つきで集計から外し、無ければ照合記録だけを残す
    （store_gas_exclusions）。
    """

    tx: CanonicalTx
    charge: GasCharge
    payer_wallet: str | None  # 支払者が自分の別ウォレットならその source_id

    @property
    def reason(self) -> str:
        payer = self.charge.payer
        if self.payer_wallet:
            return (
                f"ガス代は自分の別ウォレット「{self.payer_wallet}」（{payer}）が支払った。"
                "支払った側で計上するため、このウォレットの集計から外した"
            )
        return (
            f"ガス代は外部のアドレス（{payer}）が負担した（スポンサー付き取引）。"
            "このウォレットの支出ではないため集計から外した"
        )

    @property
    def evidence(self) -> dict[str, Any]:
        check = (
            "取引原本の signature.fee_payer_address"
            if self.charge.payer_source == "original"
            else "Aptos Indexer のガス代の行の gas_fee_payer_address"
        )
        return {
            **self.charge.evidence(),
            "payer_wallet": self.payer_wallet,
            "check": f"支払者 = {check}。送信元とは別のアドレス",
        }


def store_gas_exclusions(
    ledger: Ledger, excluded: list[ExcludedGas],
) -> dict[str, int]:
    """別のアドレスが負担したガス代を台帳の照合記録に反映する。

    台帳に以前の版の FEE 行があれば照合記録つきで集計から外し（moved）、
    無ければ照合記録だけを残す（recorded）。外し済みなら何もしない（already）。
    どの場合も以後の同期・取り込みで同じ行は台帳に戻らない。
    """
    counts = {"moved": 0, "recorded": 0, "already": 0}
    for item in excluded:
        counts[ledger.record_excluded(item.tx, item.reason, item.evidence)] += 1
    return counts


def _charge_from_original(
    tx: dict[str, Any], fallback_refund: int,
) -> tuple[str, str | None, str | None, int, int]:
    """取引原本（REST の by_version）から (送信元, 支払者, 署名種別, ガス, 返金) を読む。

    スポンサー付きなのに fee_payer_address が無ければ支払者は None。
    FeeStatement イベントが無い古い取引は返金額を Indexer の値で補う。
    """
    if tx.get("type") != "user_transaction":
        raise ValueError(f"利用者の取引ではありません（type={tx.get('type')}）")
    sender = normalize_address(str(tx.get("sender") or ""))
    sig = tx.get("signature") or {}
    sig_type = sig.get("type")
    if sig_type == _FEE_PAYER_SIGNATURE:
        payer = _normalize_or_none(sig.get("fee_payer_address"))
    else:
        payer = sender
    gas = int(tx["gas_used"]) * int(tx["gas_unit_price"])
    refund = fallback_refund
    for ev in tx.get("events") or []:
        if str(ev.get("type", "")).endswith("::transaction_fee::FeeStatement"):
            refund = _octas((ev.get("data") or {}).get("storage_fee_refund_octas"))
            break
    return sender, payer, sig_type, gas, refund


class AptosIndexerSource:
    """Aptos Indexer GraphQL API で Aptos ウォレットの取引履歴を取得するアダプタ。

    fetch_all() のあとに次の属性を読める（record_gas=True のとき）:
      excluded_gas   別のアドレスが負担したため記録しなかったガス代（ExcludedGas）
      unresolved_gas 支払者を特定できず記録も除外もしなかったガス代（GasCharge）
      warnings       利用者に見せる注意書き
    """

    def __init__(
        self,
        source_id: str,
        wallet_address: str,
        api_key: str | None = None,
        timeout: float = 30.0,
        own_wallets: Mapping[str, str] | None = None,
    ) -> None:
        self.source_id = source_id
        self.wallet = normalize_address(wallet_address)
        self.api_key = api_key or None
        self.timeout = timeout
        # 利用者が登録している Aptos ウォレット（アドレス → source_id）。
        # 支払者が自分の別ウォレットか外部スポンサーかを書き分けるのに使う。
        self.own_wallets: dict[str, str] = {}
        for addr, sid in (own_wallets or {}).items():
            norm = _normalize_or_none(addr)
            if norm:
                self.own_wallets[norm] = sid
        self.excluded_gas: list[ExcludedGas] = []
        self.unresolved_gas: list[GasCharge] = []
        self.warnings: list[str] = []

    # ------------------------------------------------------------------
    # Public
    # ------------------------------------------------------------------

    def fetch_all(self, record_gas: bool = True) -> list[CanonicalTx]:
        """全取引履歴を取得して CanonicalTx リストを返す。"""
        self.excluded_gas = []
        self.unresolved_gas = []
        self.warnings = []
        records = self._fetch_all_pages()
        if record_gas:
            records = records + self._gas_paid_for_others(records)
        txs = self._build(records, record_gas)
        if self.unresolved_gas:
            versions = ", ".join(str(c.version) for c in self.unresolved_gas[:10])
            more = "" if len(self.unresolved_gas) <= 10 else f" ほか {len(self.unresolved_gas) - 10} 件"
            self.warnings.append(
                f"ガス代の支払者を特定できない取引が {len(self.unresolved_gas)} 件あります"
                f"（要確認・version {versions}{more}）。これらのガス代は計上も除外もしていません"
                "（以前の記録があればそのまま残っています）。時間をおいて同期し直してください。"
            )
        return txs

    # ------------------------------------------------------------------
    # HTTP（テストでオーバーライド可能）
    # ------------------------------------------------------------------

    def _graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        """GraphQL を投げて data を返す。一時的な失敗はリトライする。

        リトライするのはタイムアウト（408 / 504 を含む）・接続断・5xx だけ。
        認証エラーは待っても変わらず、レート制限（429）は 300 秒の窓が明けるまで
        解けないので、どちらもすぐ例外にする。
        """
        last_error = ""
        for attempt in range(_MAX_ATTEMPTS):
            if attempt:
                time.sleep(_RETRY_WAIT[min(attempt - 1, len(_RETRY_WAIT) - 1)])
            try:
                resp = self._send(query, variables)
            except httpx.TransportError as e:  # タイムアウト・接続断など
                last_error = str(e) or type(e).__name__
                continue
            if resp.status_code == 408 or resp.status_code >= 500:
                last_error = f"HTTP {resp.status_code}: {_server_message(resp)}"
                continue
            return self._parse(resp)
        raise RuntimeError(
            f"Aptos Indexer から応答を得られませんでした（{_MAX_ATTEMPTS} 回試行）: "
            f"{last_error}\n"
            "  Indexer 側の応答が一時的に遅いか、接続が不安定な可能性があります。\n"
            "  時間をおいて再実行してください。"
        )

    def _send(self, query: str, variables: dict[str, Any]) -> httpx.Response:
        """GraphQL を 1 回投げる。"""
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        time.sleep(_RATE_LIMIT_SLEEP)
        return httpx.post(
            _ENDPOINT,
            json={"query": query, "variables": variables},
            headers=headers,
            timeout=self.timeout,
        )

    def _parse(self, resp: httpx.Response) -> dict[str, Any]:
        """応答から data を取り出す。待っても直らないエラーは例外にする。"""
        if resp.status_code in (401, 403):
            # サーバーの言い分（例: "Unauthorized: API key not found"）をそのまま見せる。
            # 握りつぶすと「キーが違う」のか「キーが届いていない」のか切り分けられない。
            raise RuntimeError(
                f"Aptos Indexer 認証エラー: {_server_message(resp)}\n"
                f"  送ったキー: {_masked_key(self.api_key)}\n"
                "  Aptos Build (https://geomi.dev) のキーを次の点で確認してください。\n"
                "  - Mainnet 用に作ったキーか（Testnet/Devnet 用は mainnet では見つからない）\n"
                "  - サーバー用キー（aptoslabs_ で始まる）か。ブラウザ用の Client key\n"
                "    （AG- で始まる）は Origin 制限があり、サーバーからは使えない\n"
                "  - コピー時に前後が欠けたり改行が混じったりしていないか\n"
                "  キーを外せば匿名アクセスで取得はできます（レート制限は厳しくなります）。"
            )
        if resp.status_code == 429:
            raise RuntimeError(
                f"Aptos Indexer のレート制限に達しました: {_server_message(resp)}\n"
                "  APIキーなしの匿名アクセスは IP 単位で厳しく制限されます。\n"
                "  .env に APTOS_API_KEY を設定してください（無料）: https://geomi.dev"
            )
        resp.raise_for_status()
        data = resp.json()
        if data.get("errors"):
            raise RuntimeError(f"Aptos Indexer error: {_server_message(resp)}")
        return data.get("data") or {}

    def _post(self, query: str, variables: dict[str, Any]) -> list[dict[str, Any]]:
        """GraphQL を投げて fungible_asset_activities の配列を返す。"""
        return self._graphql(query, variables).get("fungible_asset_activities") or []

    def _request(self, from_version: int) -> list[dict[str, Any]]:
        """1 ページ分（version 昇順・最大 _PAGE_SIZE 件）を取得する。"""
        return self._post(
            _QUERY,
            {"owner": self.wallet, "from": from_version, "limit": _PAGE_SIZE},
        )

    def _drain_version(self, version: int) -> list[dict[str, Any]]:
        """1 つの version のアクティビティをまとめて取得する（ページ跨ぎ対策）。"""
        return self._post(
            _DRAIN_QUERY,
            {"owner": self.wallet, "version": version, "limit": _DRAIN_LIMIT},
        )

    def _account_versions(self) -> list[int]:
        """このウォレットが関わった version（ガス代を払っただけの取引も含む）。"""
        versions: list[int] = []
        after = -1
        for _ in range(_MAX_PAGES):
            page = self._graphql(
                _ACCOUNT_VERSIONS_QUERY,
                {"owner": self.wallet, "after": after, "limit": _PAGE_SIZE},
            ).get("account_transactions") or []
            versions.extend(int(p.get("transaction_version") or 0) for p in page)
            if len(page) < _PAGE_SIZE:
                break
            after = versions[-1]
        return versions

    def _gas_rows(self, versions: list[int]) -> list[dict[str, Any]]:
        """指定 version のガス代の行（送信元を問わない）。"""
        return self._post(_GAS_ROWS_QUERY, {"versions": versions})

    def _signature_types(self, versions: list[int]) -> dict[int, str | None]:
        """指定 version の署名種別（version → parent_signature_type）。"""
        rows = self._graphql(
            _SIGNATURE_TYPES_QUERY, {"versions": versions},
        ).get("user_transactions") or []
        return {
            int(r.get("version") or 0): r.get("parent_signature_type") for r in rows
        }

    def _fetch_original(self, version: int) -> dict[str, Any]:
        """取引原本をフルノード REST で取り直す（刈り込み済みならアーカイブノード）。"""
        headers = {"Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        pruned = ""
        for base in (_REST_ENDPOINT, _ARCHIVE_REST_ENDPOINT):
            time.sleep(_RATE_LIMIT_SLEEP)
            resp = httpx.get(
                f"{base}/transactions/by_version/{version}",
                headers=headers, timeout=self.timeout,
            )
            if resp.status_code == 410:
                pruned = _server_message(resp)
                continue  # このノードでは刈り込み済み → アーカイブノードへ
            if resp.status_code != 200:
                raise RuntimeError(f"HTTP {resp.status_code}: {_server_message(resp)}")
            return resp.json()
        raise RuntimeError(f"アーカイブノードでも取得できません: {pruned}")

    # ------------------------------------------------------------------
    # 取得
    # ------------------------------------------------------------------

    def _fetch_all_pages(self) -> list[dict[str, Any]]:
        """全ページを取得してまとめる（version 昇順キーセット + 重複排除）。"""
        all_records: list[dict[str, Any]] = []
        seen: set[tuple[int, int]] = set()
        from_version = 0

        def _collect(batch: list[dict[str, Any]]) -> None:
            for rec in batch:
                key = (int(rec.get("transaction_version") or 0),
                       int(rec.get("event_index") or 0))
                if key in seen:
                    continue
                seen.add(key)
                all_records.append(rec)

        for _ in range(_MAX_PAGES):
            page = self._request(from_version)
            if not page:
                break
            _collect(page)
            if len(page) < _PAGE_SIZE:
                break  # 最終ページ
            last_version = int(page[-1].get("transaction_version") or from_version)
            if last_version <= from_version:
                # 同一 version に _PAGE_SIZE 件超 → キーセットが進まないので
                # その version だけ一括取得してから次へ進める。
                _collect(self._drain_version(from_version))
                from_version += 1
            else:
                from_version = last_version
        return all_records

    def _gas_paid_for_others(
        self, records: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """このウォレットが「他のアドレスが送信した取引」のガス代を払った行。

        このウォレットが送信元の取引のガス代は records に入っている。それ以外で
        このウォレットが関わった version のガス代の行を引き、支払者がこのウォレット
        のものだけを返す。失敗しても他の取得結果は活かし、警告を残す。
        """
        sender_versions = {
            int(r.get("transaction_version") or 0)
            for r in records if r.get("is_gas_fee")
        }
        found: list[dict[str, Any]] = []
        try:
            versions = sorted({
                v for v in self._account_versions() if v not in sender_versions
            })
            for i in range(0, len(versions), _IN_BATCH):
                for r in self._gas_rows(versions[i:i + _IN_BATCH]):
                    if _normalize_or_none(r.get("gas_fee_payer_address")) == self.wallet:
                        found.append(r)
        except Exception as e:  # noqa: BLE001 - 本体の取得結果は活かす
            self.warnings.append(
                "このウォレットが他の取引のガス代を負担したかを確かめられませんでした"
                f"（{e}）。負担した分があれば残高に入っていません。"
                "時間をおいて同期し直してください。"
            )
            return []
        return found

    # ------------------------------------------------------------------
    # ガス代の支払者を決める
    # ------------------------------------------------------------------

    def _resolve_gas(self, records: list[dict[str, Any]]) -> dict[int, GasCharge]:
        """ガス代の行ごとに、実際に支払ったアドレスを決める（version → GasCharge）。"""
        gas_rows: dict[int, dict[str, Any]] = {}
        for r in records:
            if r.get("is_gas_fee"):
                gas_rows.setdefault(int(r.get("transaction_version") or 0), r)

        charges: dict[int, GasCharge] = {}
        blank: list[int] = []  # 支払者フィールドが空（通常の取引のはず）
        for v, r in gas_rows.items():
            payer = _normalize_or_none(r.get("gas_fee_payer_address"))
            if payer:
                charges[v] = self._charge(
                    v, r, payer=payer, signature_type=_FEE_PAYER_SIGNATURE,
                    payer_source="indexer")
            else:
                blank.append(v)
        if not blank:
            return charges

        # 支払者が空 → 署名種別で通常の取引かを確かめる。
        # 問い合わせに失敗した分は取引原本で確かめる。
        sig_types: dict[int, str | None] = {}
        for i in range(0, len(blank), _IN_BATCH):
            chunk = blank[i:i + _IN_BATCH]
            try:
                sig_types.update(self._signature_types(chunk))
            except Exception:  # noqa: BLE001 - 原本で確かめる
                pass
        for v in blank:
            r = gas_rows[v]
            sig_type = sig_types.get(v)
            if sig_type and sig_type != _FEE_PAYER_SIGNATURE:
                charges[v] = self._charge(
                    v, r, payer=self._row_sender(r), signature_type=sig_type,
                    payer_source="indexer")
            else:
                # スポンサー付きなのに支払者が無い / 署名種別が分からない
                charges[v] = self._charge_via_original(v, r, sig_type)
        return charges

    def _row_sender(self, row: dict[str, Any]) -> str:
        """ガス代の行の送信元（owner_address）。無ければこのウォレット。"""
        return _normalize_or_none(row.get("owner_address")) or self.wallet

    def _charge(
        self, version: int, row: dict[str, Any], *, payer: str | None,
        signature_type: str | None, payer_source: str, note: str = "",
    ) -> GasCharge:
        return GasCharge(
            version=version,
            timestamp=_parse_ts(row.get("transaction_timestamp", "")),
            sender=self._row_sender(row),
            payer=payer,
            gas_octas=_octas(row.get("amount")),
            refund_octas=_octas(row.get("storage_refund_amount")),
            signature_type=signature_type,
            payer_source=payer_source,
            entry_function=row.get("entry_function_id_str") or "",
            note=note,
        )

    def _charge_via_original(
        self, version: int, row: dict[str, Any], sig_type: str | None,
    ) -> GasCharge:
        """取引原本を取り直して支払者を決める。決められなければ payer=None（要確認）。"""
        try:
            original = self._fetch_original(version)
            sender, payer, orig_sig, gas, refund = _charge_from_original(
                original, _octas(row.get("storage_refund_amount")))
        except Exception as e:  # noqa: BLE001 - 要確認として残す
            return self._charge(
                version, row, payer=None, signature_type=sig_type,
                payer_source="unresolved", note=f"取引原本を取得できません: {e}")
        if payer is None:
            return self._charge(
                version, row, payer=None, signature_type=orig_sig,
                payer_source="unresolved",
                note="取引原本にもスポンサーの支払者アドレスがありません")
        return GasCharge(
            version=version,
            timestamp=_parse_ts(row.get("transaction_timestamp", "")),
            sender=sender,
            payer=payer,
            gas_octas=gas,
            refund_octas=refund,
            signature_type=orig_sig,
            payer_source="original",
            entry_function=row.get("entry_function_id_str") or "",
        )

    def _gas_entry(self, charge: GasCharge) -> CanonicalTx | None:
        """このウォレットのガス代として記録する FEE 行。記録しないなら None。

        別のアドレスが払った分は excluded_gas、支払者を特定できない分は
        unresolved_gas に控える。
        """
        if charge.payer is None:
            self.unresolved_gas.append(charge)
            return None
        if charge.net_octas <= 0:
            return None  # ストレージ返金が上回った取引（負担なし）
        fee = self._tx(
            f"{charge.version}|gas", charge.timestamp, TxType.FEE,
            fee_asset="APT", fee_amount=charge.net_apt, label="gas",
            tx_hash=str(charge.version), raw=charge.evidence(),
        )
        if charge.payer == self.wallet:
            return fee
        if charge.sender == self.wallet:
            self.excluded_gas.append(ExcludedGas(
                tx=fee, charge=charge,
                payer_wallet=self.own_wallets.get(charge.payer),
            ))
        return None

    # ------------------------------------------------------------------
    # 分類ロジック
    # ------------------------------------------------------------------

    def _build(
        self, records: list[dict[str, Any]], record_gas: bool
    ) -> list[CanonicalTx]:
        """アクティビティを transaction_version 単位にまとめて CanonicalTx にする。"""
        grouped: dict[int, list[dict[str, Any]]] = {}
        for rec in records:
            grouped.setdefault(int(rec.get("transaction_version") or 0), []).append(rec)

        charges = self._resolve_gas(records) if record_gas else {}
        txs: list[CanonicalTx] = []
        for version in sorted(grouped):
            charge = charges.get(version)
            fee = self._gas_entry(charge) if charge is not None else None
            txs.extend(self._process(version, grouped[version], fee))
        return txs

    def _process(
        self, version: int, rows: list[dict[str, Any]], fee: CanonicalTx | None
    ) -> list[CanonicalTx]:
        """1 トランザクション（= 1 version）を CanonicalTx に変換する。

        fee はこのウォレットが支払ったガス代の行（_gas_entry で決めたもの）。
        """
        vid = str(version)
        ts = _parse_ts(rows[0].get("transaction_timestamp", ""))
        entry_function = ""

        # 資産ごとの正味フロー（+ = 受取 / − = 送出）。
        # スワップの往復や DEX 経由の中継も相殺されて正味だけが残る。
        flows: dict[str, Decimal] = {}

        for r in rows:
            entry_function = entry_function or (r.get("entry_function_id_str") or "")
            if r.get("is_gas_fee"):
                continue  # ガス代は支払者を決めたうえで fee として渡される
            symbol, decimals = self._asset_meta(r.get("asset_type") or "", r.get("metadata"))
            if symbol is None:
                continue  # スパム / メタデータ不明で数量を確定できない
            scale = Decimal(10) ** decimals
            amount = _d(r.get("amount")) / scale

            sign = _direction(r.get("type") or "")
            if sign == 0:
                continue  # Frozen 等、残高が動かないイベント
            flows[symbol] = flows.get(symbol, _ZERO) + sign * amount

        results: list[CanonicalTx] = []

        if fee is not None:
            results.append(fee)

        received = sorted(
            ((a, v) for a, v in flows.items() if v > _DUST), key=lambda x: x[0])
        sent = sorted(
            ((a, -v) for a, v in flows.items() if v < -_DUST), key=lambda x: x[0])

        if not received and not sent:
            return results  # ガスのみ（承認・失敗トランザクション等）

        label = _method_name(entry_function)

        # ── 単一受取 ─────────────────────────────────────────────────
        if len(received) == 1 and not sent:
            a, v = received[0]
            results.append(self._tx(vid, ts, TxType.DEPOSIT,
                received_asset=a, received_amount=v, label=label, tx_hash=vid))
            return results

        # ── 単一送出 ─────────────────────────────────────────────────
        if len(sent) == 1 and not received:
            a, v = sent[0]
            results.append(self._tx(vid, ts, TxType.WITHDRAW,
                sent_asset=a, sent_amount=v, label=label, tx_hash=vid))
            return results

        # ── 1 送出 + 1 受取 → スワップ（TRADE）──────────────────────
        if len(received) == 1 and len(sent) == 1:
            ra, rv = received[0]
            sa, sv = sent[0]
            results.append(self._tx(vid, ts, TxType.TRADE,
                sent_asset=sa, sent_amount=sv,
                received_asset=ra, received_amount=rv,
                label="swap", tx_hash=vid))
            return results

        # ── 複数送出のみ → LP 流動性追加 ────────────────────────────
        if sent and not received:
            for i, (a, v) in enumerate(sent):
                results.append(self._tx(vid + f"|o{i}", ts, TxType.TRANSFER,
                    sent_asset=a, sent_amount=v, label="lp_add", tx_hash=vid))
            return results

        # ── 複数受取のみ → LP 流動性撤退 ────────────────────────────
        if received and not sent:
            for i, (a, v) in enumerate(received):
                results.append(self._tx(vid + f"|i{i}", ts, TxType.TRANSFER,
                    received_asset=a, received_amount=v, label="lp_remove", tx_hash=vid))
            return results

        # ── 複合（複数送出 + 複数受取）→ 個別記録 ───────────────────
        for i, (a, v) in enumerate(received):
            results.append(self._tx(vid + f"|i{i}", ts, TxType.DEPOSIT,
                received_asset=a, received_amount=v, label="token_in", tx_hash=vid))
        for i, (a, v) in enumerate(sent):
            results.append(self._tx(vid + f"|o{i}", ts, TxType.WITHDRAW,
                sent_asset=a, sent_amount=v, label="token_out", tx_hash=vid))
        return results

    def _asset_meta(
        self, asset_type: str, metadata: dict[str, Any] | None
    ) -> tuple[str | None, int]:
        """(シンボル, 小数桁) を返す。除外すべき資産なら (None, 0)。

        Indexer の metadata 結合で symbol / decimals が返る。APT は Coin(v1) と
        FA(v2) のどちらの asset_type で来ても APT に統合する。
        小数桁が引けない未知資産は数量を確定できないため取り込まない
        （小数桁を誤ると残高が桁違いになるので、落として気づける方を選ぶ）。
        シンボルだけ空なら asset_type の短縮形で名付けて数量は活かす。

        シンボルは大文字に寄せる。Aptos ネイティブ Tether は "USDt" を名乗り、
        そのままだと取引所由来の "USDT" と別資産として二重に並ぶ。EVM アダプタも
        ERC20 シンボルを大文字化しており、価格解決も asset.upper() で引くため揃う。
        """
        md = metadata or {}
        symbol = (md.get("symbol") or "").strip()
        name = (md.get("name") or "").strip()
        if _is_spam(symbol, name):
            return None, 0
        known = _KNOWN_ASSETS.get(asset_type)
        if known:
            return known
        try:
            decimals = int(md["decimals"])
        except (KeyError, TypeError, ValueError):
            return None, 0
        return symbol.upper() or _short_asset(asset_type), decimals

    def _tx(self, raw_key: str, ts: datetime, tx_type: TxType, **kw) -> CanonicalTx:
        return CanonicalTx(
            id=CanonicalTx.make_id(self.source_id, raw_key),
            source=self.source_id,
            timestamp=ts,
            type=tx_type,
            received_asset=kw.get("received_asset"),
            received_amount=kw.get("received_amount"),
            sent_asset=kw.get("sent_asset"),
            sent_amount=kw.get("sent_amount"),
            fee_asset=kw.get("fee_asset"),
            fee_amount=kw.get("fee_amount"),
            label=kw.get("label"),
            tx_hash=kw.get("tx_hash"),
            raw=kw.get("raw") or {},
        )
