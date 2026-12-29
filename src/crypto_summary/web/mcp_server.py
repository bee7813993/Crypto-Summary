"""AI エージェント向けの MCP サーバー。

Web アプリの /mcp に Streamable HTTP で載せる。Claude に限らず、MCP を話す
エージェント（Codex CLI・Gemini CLI・Cursor・VS Code など）から同じように
使えることを優先して、次の約束を守る。

  - ツール名は小文字英数字と `_` だけで 40 文字以内（Codex は `-` や `.` を
    置き換え、Gemini は接頭辞込みで 63 文字に切り詰めるため）。
  - 引数は単純な型と列挙だけにし、`$ref` や null を許す型を使わない（省略可能な
    引数は空文字などの既定値で表す）。
  - 結果は常に JSON の文字列として本文（content の text）に入れる。
    structuredContent を読まないクライアントがあるため。
  - すべてのツールに注釈を付ける。読むだけのツールには readOnlyHint を付ける
    （付いていないと、書き込みとみなして毎回確認を求めるクライアントがある）。
    台帳を変えるツールには readOnlyHint を付けず、上書き・削除を伴うものには
    destructiveHint を付けて、クライアントに実行前の確認を出させる。

認証は Web 画面で発行する MCP 接続トークン（mcp_tokens.py）。HTTP の入口で
`Authorization: Bearer` を確かめて 401 を返し、ツールの中でももう一度同じ
ヘッダーから利用者を引いて、その人の台帳だけを読み書きする。トークンが必須なので、
SDK の DNS リバインディング対策（Host ヘッダーの許可リスト）は使わない —
公開 URL の Host を列挙しなくても動くようにするため。

台帳を変えてよいかはトークンごとに決まる。読み取り用と書き込み用の 2 つの
サーバーを作り、入口でトークンの権限を見て振り分ける。読み取り専用のトークンには
台帳を変えるツールを一覧にも出さない（使えないツールを見せると、エージェントが
試してから失敗する）。書き込み用のツールの中でも権限を確かめ直す。

書き込みでは次を守る。
  - 直せる・消せるのは手で足した取引（id が manual: で始まる）だけ。取り込んだ・
    同期した取引は、次の取り込みや同期で取引所の内容に上書きされるので、直しても
    元に戻ってしまう。間違っていれば「集計から外す」（照合記録つき、戻せる）と
    正しい取引の追加で直す。
  - 変えたら change_log に、どのトークンで何をどう変えたかを残す。
  - 同期は数分かかることがあるので、バックグラウンドで回して結果を後から引く。
"""
from __future__ import annotations

import json
import os
import secrets
import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Callable, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException
from pydantic import Field
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from ..core.models import CanonicalTx, TxType
from .mcp_tokens import McpTokenStore

#: 月を指定したときに返す取引の上限。それを超えたら打ち切りを明示する。
_MONTH_ROW_LIMIT = 500

#: start_sync が結果を待つ秒数。これを超えたらジョブ ID を返して後で引いてもらう
#: （ツールの応答が 60 秒ほどで打ち切られるクライアントがあるため、余裕を持たせる）。
_SYNC_WAIT_SECONDS = 20

#: プロセスの中に残しておく同期ジョブの数（古い終わったものから捨てる）。
_SYNC_JOBS_KEPT = 20

#: 集計から外す理由の最大文字数。
_MAX_REASON_LENGTH = 200

#: 取引の日時として受け付ける未来の幅（時差の取り違えくらいは許し、年の取り違えは弾く）。
_FUTURE_SLACK = timedelta(days=1)

#: 手で足した取引の id の接頭辞（app.py の _add_manual_transaction と同じ）。
_MANUAL_PREFIX = "manual:"

SERVER_NAME = "cryptosummary"

# 先頭 512 文字だけで意味が通るように書く（そこまでしか読まないクライアントがある）。
INSTRUCTIONS = """\
Read-only access to the user's self-hosted Crypto-Summary ledger: crypto balances, \
valuations, daily history and transactions across exchanges and wallets. Numbers are \
decimal strings - parse them, do not round. null means unknown; "0" means a known zero. \
A non-empty "warnings" list means the figures are partial. Accounts are named by the \
display names from list_accounts; assets by ticker symbol. Start with get_portfolio_summary.

Details:
- currency is one of USD, JPY, EUR, GBP. Use the one the user works in.
- Day-over-day change per asset is value - prev_value (prev_* use the balance and closing \
price of prev_date, so deposits and trades show up in the change). total_value - \
total_prev_value is overstated by the assets listed in prev_missing; say so when it is \
not empty.
- Prices come from CoinGecko. Assets without a price have value null and are excluded \
from totals.
- Nothing here can trade, move funds or change data.
"""

WRITE_INSTRUCTIONS = """\
The user's self-hosted Crypto-Summary ledger: balances, valuations, history and \
transactions across exchanges and wallets. This token can also change the ledger (add, \
edit and exclude transactions, run syncs); confirm each change with the user first. \
Numbers are decimal strings - parse them, do not round. null means unknown; "0" means a \
known zero. A non-empty "warnings" list means the figures are partial. Accounts are \
display names from list_accounts; assets are ticker symbols.

Details:
- currency is one of USD, JPY, EUR, GBP. Use the one the user works in.
- Day-over-day change per asset is value - prev_value (prev_* use the balance and closing \
price of prev_date, so deposits and trades show up in the change). total_value - \
total_prev_value is overstated by the assets listed in prev_missing; say so when it is \
not empty.
- Prices come from CoinGecko. Assets without a price have value null and are excluded \
from totals.
- Balances are received - sent - fee, whatever the type. Amounts you pass are positive \
decimal strings. Times without a UTC offset are taken as UTC.
- Only transactions added by hand (id starting with "manual:") can be edited or deleted. \
Imported and synced ones are rewritten by the next import or sync, so to correct one, \
exclude_transaction it with the reason and add_transaction the right values. \
restore_transaction undoes an exclusion made here.
- start_sync fetches from exchange APIs and blockchains. It can take minutes: if it has \
not finished in 20 seconds it returns a job_id for get_sync_status.
- Every change is logged with this token's name (list_changes).
- Nothing here can trade or move funds.
"""

_READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
# 取引を足す（既存の行には触れない）
_ADDITIVE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)
# 既存の行を書き換える・消す・集計から外す
_DESTRUCTIVE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=True,
    open_world_hint=False,
)
# 外した取引を戻す（元の行に戻すだけ）
_RESTORE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
# 取引所・ブロックチェーンから取り直して台帳に書く
_SYNC = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)

Currency = Annotated[
    Literal["USD", "JPY", "EUR", "GBP"],
    Field(description="Valuation currency."),
]
ScopeArg = Annotated[
    str,
    Field(description='"total", "account:<display name>" or "asset:<symbol>".'),
]
TxId = Annotated[str, Field(description="Transaction id (the id field of list_transactions).")]

_TX_TYPES = ("trade", "deposit", "withdraw", "fee", "reward", "transfer")
_TYPE_HELP = (
    "trade: received and sent. deposit, reward: received only. withdraw: sent only. "
    "fee: sent and/or fee, no received. transfer: any. A fee leg may go with any type."
)
_LEGS = ("received", "sent", "fee")


def _bearer(value: str | None) -> str:
    if not value or not value.startswith("Bearer "):
        return ""
    return value[len("Bearer "):].strip()


def _dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


def _web():
    # app.py がこのモジュールを読み込むので、循環を避けて呼ぶ時に参照する。
    from . import app as web_app

    return web_app


def _now() -> datetime:
    return datetime.now(timezone.utc)


class _BearerGate:
    """MCP の入口。有効なトークンが無い要求は 401、トークンの権限で振り分ける。"""

    def __init__(self, read_app: ASGIApp, write_app: ASGIApp, store: McpTokenStore) -> None:
        self.read_app = read_app
        self.write_app = write_app
        self.store = store

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        app = self.read_app
        if scope["type"] == "http":
            info = self.store.lookup(_bearer(Headers(scope=scope).get("authorization")))
            if info is None:
                response = JSONResponse(
                    {
                        "error": "invalid_token",
                        "error_description": (
                            "Crypto-Summary の MCP 接続トークンが必要です。"
                            "画面の「管理者設定」（管理者以外は「設定」）にある「AI エージェント連携（MCP）」で発行し、"
                            "Authorization: Bearer <トークン> で送ってください。"
                        ),
                    },
                    status_code=401,
                    headers={"WWW-Authenticate": 'Bearer realm="crypto-summary"'},
                )
                await response(scope, receive, send)
                return
            if info["write"]:
                app = self.write_app
        await app(scope, receive, send)


class _SyncJobs:
    """同期をバックグラウンドのスレッドで回し、結果を持っておく。

    結果はこのプロセスの中にだけ持つ（再起動で消える）。台帳に何が入ったかは
    change_log と台帳そのものに残るので、ジョブの記録は失ってもよい。
    同じ台帳の同期は 1 本ずつにする（走っている間に頼まれたら、走っている方を返す）。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}

    def start(
        self, *, owner: str, db: str, target: str, run: Callable[[], dict],
        on_finish: Callable[[dict], None],
    ) -> tuple[dict[str, Any], bool]:
        """ジョブを始めて (ジョブ, 新しく始めたか) を返す。"""
        with self._lock:
            running = next((j for j in self._jobs.values()
                            if j["db"] == db and j["status"] == "running"), None)
            if running is not None:
                return running, False
            job: dict[str, Any] = {
                "id": secrets.token_hex(6),
                "owner": owner,
                "db": db,
                "target": target,
                "status": "running",
                "started_at": _now().isoformat(),
                "finished_at": None,
                "result": None,
                "error": None,
                "done": threading.Event(),
            }
            self._jobs[job["id"]] = job
            self._prune()

        def work() -> None:
            result: dict | None = None
            error: str | None = None
            try:
                result = run()
            except HTTPException as e:
                error = str(e.detail)
            except Exception as e:  # noqa: BLE001 - スレッドの外へ投げても誰も受けない
                error = str(e) or type(e).__name__
            with self._lock:
                job["result"] = result
                job["error"] = error
                job["status"] = "failed" if error else "done"
                job["finished_at"] = _now().isoformat()
            try:
                on_finish(job)
            finally:
                job["done"].set()

        threading.Thread(target=work, name=f"mcp-sync-{job['id']}", daemon=True).start()
        return job, True

    def _prune(self) -> None:
        if len(self._jobs) <= _SYNC_JOBS_KEPT:
            return
        finished = sorted((j for j in self._jobs.values() if j["status"] != "running"),
                          key=lambda j: j["started_at"])
        for j in finished[: len(self._jobs) - _SYNC_JOBS_KEPT]:
            del self._jobs[j["id"]]

    def get(self, owner: str, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return job if job is not None and job["owner"] == owner else None

    def latest(self, owner: str) -> dict[str, Any] | None:
        with self._lock:
            mine = [j for j in self._jobs.values() if j["owner"] == owner]
            return max(mine, key=lambda j: j["started_at"]) if mine else None

    @staticmethod
    def view(job: dict[str, Any]) -> dict[str, Any]:
        out = {
            "job_id": job["id"],
            "target": job["target"],
            "status": job["status"],
            "started_at": job["started_at"],
            "finished_at": job["finished_at"],
        }
        if job["status"] == "running":
            out["note"] = "Still running. Call get_sync_status with this job_id in a little while."
        if job["error"]:
            out["error"] = job["error"]
        if job["result"] is not None:
            out["result"] = job["result"]
        return out


def build_mcp(
    *,
    store: McpTokenStore,
    resolve_db: Callable[[str], str],
    system_db: Callable[[], str] | None = None,
) -> tuple[list[MCPServer], ASGIApp]:
    """MCP サーバー（読み取り用・書き込み用）と、/mcp に置く ASGI アプリを作る。

    resolve_db(sub) は利用者の台帳のパスを返す。台帳が無ければ LookupError を
    投げること（読み取りのために DB を暗黙作成しない）。
    system_db() はウォレット同期に使うスキャン用キーの置き場（app.py の
    system_store_path）。
    返したサーバーの session_manager.run() は、すべて Web アプリの lifespan で回すこと。
    """
    reader = MCPServer(
        SERVER_NAME,
        title="Crypto-Summary",
        instructions=INSTRUCTIONS,
        log_level="WARNING",
    )
    writer = MCPServer(
        SERVER_NAME,
        title="Crypto-Summary",
        instructions=WRITE_INSTRUCTIONS,
        log_level="WARNING",
    )
    both = (reader, writer)
    write_only = (writer,)
    jobs = _SyncJobs()

    def tool(servers: tuple[MCPServer, ...], *, title: str, annotations: ToolAnnotations):
        def register(fn: Callable[..., str]) -> Callable[..., str]:
            for server in servers:
                server.add_tool(fn, title=title, annotations=annotations, structured_output=False)
            return fn
        return register

    def token_of(ctx: Context) -> dict[str, Any]:
        info = store.lookup(_bearer((ctx.headers or {}).get("authorization")))
        if info is None:
            raise ToolError("MCP 接続トークンが無効です")
        return info

    def db_of(info: dict[str, Any]) -> str:
        try:
            return resolve_db(info["sub"])
        except LookupError as e:
            raise ToolError(str(e) or "この利用者の台帳がありません") from e

    def db_for(ctx: Context) -> str:
        return db_of(token_of(ctx))

    def writable(ctx: Context) -> tuple[str, dict[str, Any]]:
        """台帳を変えるツールの入口。トークンに書き込みの権限があるかを確かめ直す。"""
        info = token_of(ctx)
        if not info["write"]:
            raise ToolError(
                "このトークンには台帳を変える権限がありません。"
                "画面で「書き込みも許可する」を選んで発行したトークンを使ってください"
            )
        return db_of(info), info

    def call(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except HTTPException as e:
            raise ToolError(str(e.detail)) from e

    def account_names(db: str) -> tuple[dict[str, str], list[str]]:
        """(ソース ID → 表示名, 表示名の一覧)。"""
        web = _web()
        groups = web._load_groups(db)
        ledger = web.Ledger(db)
        try:
            ids = [src for src, *_ in ledger.sources()]
        finally:
            ledger.close()
        by_id = {s: web._display_name(s, groups) for s in ids}
        return by_id, sorted(set(by_id.values()))

    def find_account(db: str, account: str) -> str | None:
        """口座の指定を表示名にそろえる。見つからなければ None。

        エージェントは表示名（bitFlyer）ではなくソース ID（bitflyer）や大文字・小文字の
        違う名前を渡しがちなので、表示名 → 大文字・小文字を無視した表示名 →
        ソース ID の順に探す。
        """
        by_id, names = account_names(db)
        wanted = account.strip()
        folded = wanted.casefold()
        for candidates in (
            [n for n in names if n == wanted],
            [n for n in names if n.casefold() == folded],
            sorted({by_id[s] for s in by_id if s.casefold() == folded}),
        ):
            if len(candidates) == 1:
                return candidates[0]
        return None

    def require_account(db: str, account: str, *, hint: str = "") -> str:
        name = find_account(db, account)
        if name is None:
            _, names = account_names(db)
            raise ToolError(
                f"口座「{account.strip()}」はありません。list_accounts の名前を使ってください"
                f"（候補: {', '.join(names) or 'なし'}）{hint}"
            )
        return name

    def require_date(name: str, value: str) -> str | None:
        value = value.strip()
        if not value:
            return None
        if _web()._parse_date(value) is None:
            raise ToolError(f"{name} は YYYY-MM-DD で指定してください（{value!r}）")
        return value

    # -- 書き込みの下ごしらえ -------------------------------------------------

    def tx_row(tx: CanonicalTx, groups: dict[str, list[str]]) -> dict[str, Any]:
        """list_transactions の行と同じ形（残高の列は無し）。"""
        def s(v: Decimal | None) -> str | None:
            return str(v) if v is not None else None

        web = _web()
        return {
            "id": tx.id,
            "timestamp": tx.timestamp.isoformat(),
            "account": web._display_name(tx.source, groups),
            "source_id": tx.source,
            "type": tx.type.value,
            "type_ja": web._TX_TYPE_JA.get(tx.type.value, tx.type.value),
            "received_asset": tx.received_asset,
            "received_amount": s(tx.received_amount),
            "sent_asset": tx.sent_asset,
            "sent_amount": s(tx.sent_amount),
            "fee_asset": tx.fee_asset,
            "fee_amount": s(tx.fee_amount),
            "label": tx.label,
            "tx_hash": tx.tx_hash,
        }

    def parse_amount(name: str, value: str) -> Decimal | None:
        """数量の文字列を読む。空と 0 は「その脚が無い」（None）。"""
        v = value.strip().replace(",", "")
        if not v:
            return None
        try:
            amount = Decimal(v)
        except InvalidOperation as e:
            raise ToolError(f"{name} は数値の文字列で指定してください（{value!r}）") from e
        if not amount.is_finite() or amount < 0:
            raise ToolError(f"{name} は 0 以上の数で指定してください（{value!r}）")
        return amount if amount != 0 else None

    def parse_timestamp(value: str) -> datetime:
        v = value.strip()
        if not v:
            raise ToolError("timestamp を指定してください（例: 2026-12-01T09:30:00+09:00）")
        try:
            ts = datetime.fromisoformat(v)
        except ValueError as e:
            raise ToolError(
                f"timestamp は ISO 8601 で指定してください（例: 2026-12-01T09:30:00+09:00、{value!r}）"
            ) from e
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        # 台帳の日時は UTC で揃える（文字列で比べて並べるため、時差つきのまま入れない）
        ts = ts.astimezone(timezone.utc)
        if ts > _now() + _FUTURE_SLACK:
            raise ToolError(f"timestamp が未来の日時です（{ts.isoformat()}）")
        return ts

    def check_legs(tx: CanonicalTx) -> None:
        """種類と受取・送出・手数料の組み合わせを確かめる（取り違えると残高が逆に動く）。"""
        has = {}
        for leg in _LEGS:
            asset = getattr(tx, f"{leg}_asset")
            amount = getattr(tx, f"{leg}_amount")
            if bool(asset) != (amount is not None):
                raise ToolError(f"{leg}_asset と {leg}_amount はそろえて指定してください")
            has[leg] = amount is not None
        kind = tx.type.value
        problem = None
        if not any(has.values()):
            problem = "受取・送出・手数料のどれかを指定してください"
        elif kind == "trade" and not (has["received"] and has["sent"]):
            problem = "trade には received と sent の両方が要ります"
        elif kind in ("deposit", "reward") and (not has["received"] or has["sent"]):
            problem = f"{kind} は received だけを指定します（出ていった分は withdraw か trade）"
        elif kind == "withdraw" and (not has["sent"] or has["received"]):
            problem = "withdraw は sent だけを指定します（入ってきた分は deposit か trade）"
        elif kind == "fee" and (has["received"] or not (has["sent"] or has["fee"])):
            problem = "fee は sent か fee で指定し、received は付けません"
        if problem:
            raise ToolError(problem)

    def log_change(
        db: str, info: dict[str, Any], action: str, tx_id: str | None, detail: dict,
    ) -> None:
        ledger = _web().Ledger(db)
        try:
            ledger.record_change(f"mcp:{info['id']}", info["label"], action, tx_id, detail)
        finally:
            ledger.close()

    def require_manual(tx_id: str) -> str:
        tx_id = tx_id.strip()
        if not tx_id.startswith(_MANUAL_PREFIX):
            raise ToolError(
                "直せる・消せるのは手で足した取引（id が manual: で始まるもの）だけです。"
                "取り込み・同期した取引は次の取り込みや同期で元に戻るため、"
                "exclude_transaction で集計から外し、add_transaction で正しい取引を足してください"
            )
        return tx_id

    # -- ツール（読み取り） ------------------------------------------------------

    @tool(both, title="Portfolio summary", annotations=_READ_ONLY)
    def get_portfolio_summary(ctx: Context, currency: Currency = "USD") -> str:
        """Total value of all accounts and the per-asset breakdown, with day-over-day values.

        Returns total_value, total_prev_value (previous close), prev_missing, and assets[]
        sorted by value (asset, balance, price, value, prev_balance, prev_price, prev_value,
        prev_date). Rows with balance "0" were emptied today and are kept only for the
        day-over-day comparison.
        """
        db = db_for(ctx)
        return _dump(call(_web()._summary, db, currency))

    @tool(both, title="Accounts", annotations=_READ_ONLY)
    def list_accounts(ctx: Context, currency: Currency = "USD") -> str:
        """Accounts (exchanges and wallets, grouped as shown in the app) with their total value.

        Each entry has source (the display name used by the other tools), source_ids,
        tx_count, asset_count, total_value and the first/last transaction time.
        """
        db = db_for(ctx)
        return _dump(call(_web()._sources, db, currency))

    @tool(both, title="Assets in an account", annotations=_READ_ONLY)
    def get_account_assets(
        ctx: Context,
        account: Annotated[str, Field(description="Account display name from list_accounts.")],
        currency: Currency = "USD",
    ) -> str:
        """Assets held in one account: balance, price and value per asset, plus linked wallets."""
        db = db_for(ctx)
        name = require_account(db, account)
        return _dump(call(_web()._account_assets, name, db, currency))

    @tool(both, title="Accounts holding an asset", annotations=_READ_ONLY)
    def get_asset_accounts(
        ctx: Context,
        asset: Annotated[str, Field(description="Ticker symbol, e.g. BTC.")],
        currency: Currency = "USD",
    ) -> str:
        """Where one asset is held: balance and value per account, and the totals."""
        db = db_for(ctx)
        symbol = asset.strip().upper()
        if not symbol:
            raise ToolError("asset を指定してください")
        return _dump(call(_web()._asset_accounts, symbol, db, currency))

    @tool(both, title="Portfolio history", annotations=_READ_ONLY)
    def get_portfolio_history(
        ctx: Context,
        range: Annotated[
            Literal["7d", "30d", "90d", "1y", "all"],
            Field(description="Time window."),
        ] = "30d",
        scope: ScopeArg = "total",
        metric: Annotated[
            Literal["value", "balance", "price"],
            Field(description='"value" (valuation). "balance" (quantity) and "price" need scope "asset:<symbol>".'),
        ] = "value",
        currency: Currency = "USD",
    ) -> str:
        """Daily time series of value, or of one asset's balance or price.

        points[] holds {"t": "YYYY-MM-DD", ...}. Days with no price at all are missing, so
        dates are not guaranteed to be contiguous. is_partial true means some assets had
        no price.
        """
        db = db_for(ctx)
        if scope.startswith("account:"):
            scope = "account:" + require_account(db, scope[len("account:"):])
        elif scope.startswith("asset:"):
            scope = "asset:" + scope[len("asset:"):].strip().upper()
        return _dump(call(_web()._portfolio_history, db, currency, range, scope, metric))

    @tool(both, title="Balances on a date", annotations=_READ_ONLY)
    def get_balances_at(
        ctx: Context,
        as_of: Annotated[str, Field(description="YYYY-MM-DD (end of that day, UTC). Empty for today.")] = "",
        scope: ScopeArg = "total",
    ) -> str:
        """Quantity held per asset at the end of a day. No prices, so it is fast.

        Call it for two dates to see how holdings changed, separate from price moves.
        """
        db = db_for(ctx)
        if scope.startswith("account:"):
            scope = "account:" + require_account(db, scope[len("account:"):])
        elif scope.startswith("asset:"):
            scope = "asset:" + scope[len("asset:"):].strip().upper()
        return _dump(call(_web()._balances_at, db, as_of.strip() or None, scope))

    @tool(both, title="Transactions", annotations=_READ_ONLY)
    def list_transactions(
        ctx: Context,
        account: Annotated[str, Field(description="Account display name. Empty for all accounts.")] = "",
        asset: Annotated[str, Field(description="Ticker symbol. Empty for all assets.")] = "",
        since: Annotated[str, Field(description="YYYY-MM-DD, inclusive. Empty for no lower bound.")] = "",
        until: Annotated[str, Field(description="YYYY-MM-DD. Empty for no upper bound.")] = "",
        month: Annotated[str, Field(description="YYYY-MM: return that whole month instead of a page.")] = "",
        page: Annotated[int, Field(ge=1, description="Page number (50 per page). Ignored with month.")] = 1,
        order: Annotated[Literal["desc", "asc"], Field(description="desc = newest first.")] = "desc",
        timezone: Annotated[
            str,
            Field(description="IANA time zone that defines month boundaries, e.g. Asia/Tokyo. Empty for the server's zone."),
        ] = "",
        include_running_balances: Annotated[
            bool, Field(description="Add the balance after each transaction (larger output).")
        ] = False,
    ) -> str:
        """Transaction history (deposits, withdrawals, trades, fees, rewards), paged.

        Each row has id, timestamp (UTC), account, type, received_asset/amount,
        sent_asset/amount, fee_asset/amount, label and tx_hash. total and total_pages
        describe the whole filtered set.
        """
        web = _web()
        db = db_for(ctx)
        acct = require_account(db, account) if account.strip() else None
        sym = asset.strip().upper() or None
        since_v = require_date("since", since)
        until_v = require_date("until", until)
        tz_name = timezone.strip()
        if tz_name:
            # 明示された名前は解決できなければ伝える（黙って UTC で月を切ると、
            # 月末の夜の取引が別の月に入ったまま気づけない）。
            try:
                tz = ZoneInfo(tz_name)
            except (ZoneInfoNotFoundError, ValueError, OSError) as e:
                raise ToolError(f"timezone「{tz_name}」を解決できません") from e
        else:
            tz = web._client_tz(os.environ.get("TZ") or None)
        result = call(
            web._transactions, db, acct, sym, since_v, until_v, page,
            order=order, month=month.strip() or None, tz=tz,
        )
        rows = result.get("transactions", [])
        if not include_running_balances:
            for row in rows:
                row.pop("running_balances", None)
        if result.get("month") and len(rows) > _MONTH_ROW_LIMIT:
            result["transactions"] = rows[:_MONTH_ROW_LIMIT]
            result["truncated"] = True
            result["note"] = (
                f"Only the first {_MONTH_ROW_LIMIT} of {len(rows)} transactions are included. "
                "Narrow the query with account, asset or since/until."
            )
        return _dump(result)

    @tool(both, title="Import history", annotations=_READ_ONLY)
    def list_import_batches(ctx: Context) -> str:
        """CSV files imported into the ledger: when, which account and exchange, and how many transactions."""
        db = db_for(ctx)
        return _dump(call(_web()._list_import_batches, db))

    @tool(both, title="Excluded transactions", annotations=_READ_ONLY)
    def list_excluded_transactions(ctx: Context) -> str:
        """Transactions taken out of all totals, with why and when.

        excluded_by is "mcp" for exclusions made with exclude_transaction (restore_transaction
        can undo them) and "app" for ones the app made after checking the exchange's original
        records (for example withdrawals the exchange rejected).
        """
        web = _web()
        db = db_for(ctx)
        groups = web._load_groups(db)
        ledger = web.Ledger(db)
        try:
            records = ledger.excluded_transactions()
        finally:
            ledger.close()
        return _dump({"excluded": [
            {
                "id": r["id"],
                "excluded_at": r["excluded_at"],
                "excluded_by": "mcp" if (r["evidence"] or {}).get("via") == "mcp" else "app",
                "reason": r["reason"],
                "transaction": tx_row(r["tx"], groups),
            }
            for r in records
        ]})

    @tool(both, title="Changes made by agents", annotations=_READ_ONLY)
    def list_changes(
        ctx: Context,
        limit: Annotated[int, Field(ge=1, le=200, description="How many, newest first.")] = 30,
    ) -> str:
        """Changes AI agents made to the ledger through MCP, newest first.

        Each entry has at, actor (the token's name), action (add, update, delete, exclude,
        restore, sync), tx_id and detail (the transaction before/after, the reason, or the
        sync result).
        """
        db = db_for(ctx)
        ledger = _web().Ledger(db)
        try:
            return _dump({"changes": ledger.changes(limit)})
        finally:
            ledger.close()

    # -- ツール（台帳を変える） --------------------------------------------------

    @tool(write_only, title="Add a transaction", annotations=_ADDITIVE)
    def add_transaction(
        ctx: Context,
        account: Annotated[str, Field(description="Account display name from list_accounts.")],
        timestamp: Annotated[
            str, Field(description="ISO 8601 date-time, e.g. 2026-12-01T09:30:00+09:00. No offset means UTC.")
        ],
        type: Annotated[Literal[_TX_TYPES], Field(description=_TYPE_HELP)],  # type: ignore[valid-type]
        received_asset: Annotated[str, Field(description="Ticker received, e.g. BTC.")] = "",
        received_amount: Annotated[str, Field(description="Amount received, a positive decimal string.")] = "",
        sent_asset: Annotated[str, Field(description="Ticker sent (paid or withdrawn).")] = "",
        sent_amount: Annotated[str, Field(description="Amount sent, a positive decimal string.")] = "",
        fee_asset: Annotated[str, Field(description="Ticker of the fee.")] = "",
        fee_amount: Annotated[str, Field(description="Fee amount, a positive decimal string.")] = "",
        label: Annotated[str, Field(description="Short note shown in the app. Empty for the default.")] = "",
        new_account: Annotated[
            bool, Field(description="true to create a new account named account. Otherwise it must exist.")
        ] = False,
    ) -> str:
        """Add a transaction by hand (id "manual:..."), e.g. one an exchange's CSV or API misses.

        Returns the stored transaction. It can later be fixed with update_manual_transaction or
        removed with delete_manual_transaction.
        """
        web = _web()
        db, info = writable(ctx)
        name = find_account(db, account)
        if name is None:
            if not new_account:
                require_account(db, account, hint="。新しい口座なら new_account を true にしてください")
            name = account.strip()
            if not name or len(name) > 60:
                raise ToolError("新しい口座の名前は 1〜60 文字にしてください")
        ts = parse_timestamp(timestamp)
        draft = CanonicalTx(
            id="manual:draft", source=name, timestamp=ts, type=TxType(type),
            received_asset=received_asset.strip().upper() or None,
            received_amount=parse_amount("received_amount", received_amount),
            sent_asset=sent_asset.strip().upper() or None,
            sent_amount=parse_amount("sent_amount", sent_amount),
            fee_asset=fee_asset.strip().upper() or None,
            fee_amount=parse_amount("fee_amount", fee_amount),
        )
        check_legs(draft)

        def text(v: Decimal | None) -> str:
            return str(v) if v is not None else ""

        added = call(web._add_manual_transaction, db, {
            "account": name,
            "timestamp": ts.isoformat(),
            "type": draft.type.value,
            "received_asset": draft.received_asset or "",
            "received_amount": text(draft.received_amount),
            "sent_asset": draft.sent_asset or "",
            "sent_amount": text(draft.sent_amount),
            "fee_asset": draft.fee_asset or "",
            "fee_amount": text(draft.fee_amount),
            "label": label.strip(),
        })
        groups = web._load_groups(db)
        ledger = web.Ledger(db)
        try:
            stored = ledger.get(added["id"])
        finally:
            ledger.close()
        if stored is None:  # 書いた直後に無いのは異常（外した取引と id が重なった等）
            raise ToolError("取引を書き込めませんでした")
        row = tx_row(stored, groups)
        log_change(db, info, "add", stored.id, {"after": row})
        return _dump({"ok": True, "transaction": row})

    @tool(write_only, title="Edit a hand-added transaction", annotations=_DESTRUCTIVE)
    def update_manual_transaction(
        ctx: Context,
        id: Annotated[str, Field(description='Id of a hand-added transaction ("manual:...").')],
        account: Annotated[str, Field(description="New account display name. Empty to keep.")] = "",
        timestamp: Annotated[str, Field(description="New ISO 8601 date-time. Empty to keep.")] = "",
        type: Annotated[
            Literal[("",) + _TX_TYPES],  # type: ignore[valid-type]
            Field(description="New type. Empty to keep."),
        ] = "",
        received_asset: Annotated[str, Field(description="Empty to keep.")] = "",
        received_amount: Annotated[str, Field(description='Empty to keep; "0" removes the received leg.')] = "",
        sent_asset: Annotated[str, Field(description="Empty to keep.")] = "",
        sent_amount: Annotated[str, Field(description='Empty to keep; "0" removes the sent leg.')] = "",
        fee_asset: Annotated[str, Field(description="Empty to keep.")] = "",
        fee_amount: Annotated[str, Field(description='Empty to keep; "0" removes the fee leg.')] = "",
        label: Annotated[str, Field(description="Empty to keep.")] = "",
    ) -> str:
        """Change fields of a transaction that was added by hand. Unset fields stay as they are.

        Imported or synced transactions cannot be edited here (the next import or sync would
        undo it): exclude_transaction them and add_transaction the corrected one instead.
        """
        web = _web()
        db, info = writable(ctx)
        tx_id = require_manual(id)
        groups = web._load_groups(db)
        ledger = web.Ledger(db)
        try:
            current = ledger.get(tx_id)
        finally:
            ledger.close()
        if current is None:
            raise ToolError(f"取引 {tx_id} はありません")

        changes: dict[str, Any] = {}
        if account.strip():
            name = require_account(db, account)
            src_ids = web._resolve_source_ids(name, db, groups) or [name]
            if current.source not in src_ids:
                changes["source"] = src_ids[0]
        if timestamp.strip():
            changes["timestamp"] = parse_timestamp(timestamp)
        if type:
            changes["type"] = TxType(type)
        for leg, asset, amount in (
            ("received", received_asset, received_amount),
            ("sent", sent_asset, sent_amount),
            ("fee", fee_asset, fee_amount),
        ):
            if amount.strip():
                value = parse_amount(f"{leg}_amount", amount)
                changes[f"{leg}_amount"] = value
                if value is None:  # "0" はその脚を消す
                    changes[f"{leg}_asset"] = None
                    continue
            if asset.strip():
                changes[f"{leg}_asset"] = asset.strip().upper()
        if label.strip():
            changes["label"] = label.strip()

        updated = current.model_copy(update=changes)
        if updated == current:
            raise ToolError("変える項目がありません（空の引数は「そのまま」です）")
        check_legs(updated)
        ledger = web.Ledger(db)
        try:
            ledger.upsert(updated)
            stored = ledger.get(tx_id)
        finally:
            ledger.close()
        before, after = tx_row(current, groups), tx_row(stored or updated, groups)
        log_change(db, info, "update", tx_id, {"before": before, "after": after})
        return _dump({"ok": True, "before": before, "transaction": after})

    @tool(write_only, title="Delete a hand-added transaction", annotations=_DESTRUCTIVE)
    def delete_manual_transaction(
        ctx: Context,
        id: Annotated[str, Field(description='Id of a hand-added transaction ("manual:...").')],
    ) -> str:
        """Delete a transaction that was added by hand. The deleted row is kept in list_changes.

        Imported or synced transactions cannot be deleted; use exclude_transaction.
        """
        web = _web()
        db, info = writable(ctx)
        tx_id = require_manual(id)
        groups = web._load_groups(db)
        ledger = web.Ledger(db)
        try:
            current = ledger.get(tx_id)
            if current is None:
                raise ToolError(f"取引 {tx_id} はありません")
            ledger.delete_by_id(tx_id)
        finally:
            ledger.close()
        before = tx_row(current, groups)
        log_change(db, info, "delete", tx_id, {"before": before})
        return _dump({"ok": True, "deleted": before})

    @tool(write_only, title="Exclude a transaction from totals", annotations=_DESTRUCTIVE)
    def exclude_transaction(
        ctx: Context,
        id: TxId,
        reason: Annotated[str, Field(description="Why it is wrong, in the user's words. Kept with the record.")],
    ) -> str:
        """Take a transaction out of every balance, total, history and export, keeping a record.

        Use it for wrong imported or synced transactions (duplicates, ones the exchange
        cancelled, wrong amounts). Later imports and syncs will not bring it back.
        restore_transaction undoes it. To fix an amount, also add_transaction the right one.
        """
        web = _web()
        db, info = writable(ctx)
        tx_id = id.strip()
        why = reason.strip()
        if not why:
            raise ToolError("reason（外す理由）を指定してください")
        if len(why) > _MAX_REASON_LENGTH:
            raise ToolError(f"reason は {_MAX_REASON_LENGTH} 文字以内にしてください")
        groups = web._load_groups(db)
        evidence = {"via": "mcp", "token_id": info["id"], "token": info["label"]}
        ledger = web.Ledger(db)
        try:
            if tx_id in ledger.excluded_ids():
                raise ToolError(f"取引 {tx_id} はすでに集計から外してあります")
            record = ledger.exclude_transaction(tx_id, why, evidence)
        finally:
            ledger.close()
        if record is None:
            raise ToolError(f"取引 {tx_id} はありません")
        before = tx_row(web.Ledger._dict_to_tx(record["tx"]), groups)
        log_change(db, info, "exclude", tx_id, {"reason": why, "before": before})
        return _dump({"ok": True, "excluded": before, "reason": why})

    @tool(write_only, title="Restore an excluded transaction", annotations=_RESTORE)
    def restore_transaction(ctx: Context, id: TxId) -> str:
        """Put back a transaction that exclude_transaction took out of the totals."""
        web = _web()
        db, info = writable(ctx)
        tx_id = id.strip()
        groups = web._load_groups(db)
        ledger = web.Ledger(db)
        try:
            record = next((r for r in ledger.excluded_transactions() if r["id"] == tx_id), None)
            if record is None:
                raise ToolError(f"集計から外した取引に {tx_id} はありません（list_excluded_transactions）")
            if (record["evidence"] or {}).get("via") != "mcp":
                raise ToolError(
                    "この取引は、アプリが取引所の原本と照合して外したものなので、ここでは戻せません"
                    f"（理由: {record['reason']}）。どうしても戻すなら、サーバーで "
                    f"`crypto-summary excluded --restore {tx_id}` を実行してください"
                )
            ledger.restore_excluded(tx_id)
        finally:
            ledger.close()
        after = tx_row(record["tx"], groups)
        log_change(db, info, "restore", tx_id,
                   {"after": after, "excluded_reason": record["reason"]})
        return _dump({"ok": True, "restored": after})

    # -- ツール（同期） -----------------------------------------------------------

    def sync_targets(db: str) -> list[dict[str, Any]]:
        web = _web()
        groups = web._load_groups(db)
        out: list[dict[str, Any]] = []
        try:
            apis = web._list_account_apis(db)["accounts"]
            wallets = web._list_wallets(db)["wallets"]
        except Exception as e:  # noqa: BLE001 - 鍵の保管庫が読めないなど
            raise ToolError(f"同期の登録を読めません: {e}") from e
        for a in apis:
            out.append({
                "source_id": a["source_id"],
                "account": web._display_name(a["source_id"], groups),
                "kind": "exchange_api",
                "detail": a.get("exchange_label") or a.get("exchange"),
                **({"last_sync_at": a["last_sync_at"], "last_error": a["last_error"],
                    "warnings": a["warnings"]} if "last_sync_at" in a else {}),
            })
        for w in wallets:
            out.append({
                "source_id": w["source_id"],
                "account": web._display_name(w["source_id"], groups),
                "kind": "wallet",
                "detail": w.get("chain_label") or w.get("chain"),
                "address": w.get("address"),
                "last_tx_at": w.get("last_tx_ts"),
            })
        return out

    @tool(write_only, title="Sync targets", annotations=_READ_ONLY)
    def list_sync_targets(ctx: Context) -> str:
        """Exchange API connections and wallets that start_sync can fetch from.

        Accounts imported from CSV files are not here; they are updated by importing a new
        file in the app.
        """
        db, _ = writable(ctx)
        return _dump({"targets": sync_targets(db)})

    @tool(write_only, title="Start a sync", annotations=_SYNC)
    def start_sync(
        ctx: Context,
        target: Annotated[
            str,
            Field(description="source_id or account name from list_sync_targets. Empty for all of them."),
        ] = "",
    ) -> str:
        """Fetch new transactions from exchange APIs and blockchains, as the app's sync button does.

        Waits up to 20 seconds. If the sync is still running it returns status "running" and
        a job_id: call get_sync_status later. Only one sync runs at a time; asking again while
        one runs returns that one. result.results[] has one entry per source (ok, fetched,
        imported, error, warnings).
        """
        web = _web()
        db, info = writable(ctx)
        targets = sync_targets(db)
        if not targets:
            raise ToolError("同期できる口座がありません（API 連携の口座もウォレットも登録されていません）")
        wanted = target.strip()
        only: set[str] | None = None
        if wanted:
            folded = wanted.casefold()
            only = ({t["source_id"] for t in targets if t["source_id"].casefold() == folded}
                    or {t["source_id"] for t in targets if t["account"].casefold() == folded})
            if not only:
                names = sorted({t["source_id"] for t in targets})
                raise ToolError(
                    f"同期できる口座に「{wanted}」はありません（候補: {', '.join(names)}）"
                )
        label = ", ".join(sorted(only)) if only else "all"
        sys_db = system_db() if system_db is not None else None

        def run() -> dict:
            return web._sync_all(db, system_db=sys_db, only=only)

        def on_finish(job: dict) -> None:
            detail: dict[str, Any] = {"target": label, "job_id": job["id"], "status": job["status"]}
            if job["error"]:
                detail["error"] = job["error"]
            if job["result"] is not None:
                detail["result"] = job["result"]
            try:
                log_change(db, info, "sync", None, detail)
            except Exception:  # noqa: BLE001 - 記録に失敗しても同期の結果は返す
                pass

        job, started = jobs.start(owner=info["sub"], db=db, target=label, run=run,
                                  on_finish=on_finish)
        job["done"].wait(_SYNC_WAIT_SECONDS)
        view = jobs.view(job)
        if not started:
            view["note"] = (
                "A sync of this ledger was already running; this is that one. "
                + view.get("note", "")
            ).strip()
        return _dump(view)

    @tool(write_only, title="Sync status", annotations=_READ_ONLY)
    def get_sync_status(
        ctx: Context,
        job_id: Annotated[str, Field(description="job_id from start_sync. Empty for the latest one.")] = "",
    ) -> str:
        """Status and result of a sync started with start_sync.

        Jobs are kept in memory only: after a server restart they are gone (the synced
        transactions stay, and list_changes records each finished sync).
        """
        _, info = writable(ctx)
        wanted = job_id.strip()
        job = jobs.get(info["sub"], wanted) if wanted else jobs.latest(info["sub"])
        if job is None:
            raise ToolError(
                f"同期ジョブ {wanted} はありません（サーバーの再起動で消えた可能性があります。"
                "結果は list_changes に残っています）" if wanted else "まだ同期をしていません"
            )
        return _dump(jobs.view(job))

    # -- 受け口 ---------------------------------------------------------------

    def endpoint_of(server: MCPServer) -> ASGIApp:
        starlette_app = server.streamable_http_app(
            streamable_http_path="/mcp",
            # 要求ごとに完結させる（セッションを持たない）。再起動しても接続が切れず、
            # 1 往復で済むので SSE を扱わないクライアントにも優しい。
            stateless_http=True,
            json_response=True,
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )
        # Starlette の Mount を使うと /mcp が /mcp/ へのリダイレクトになり、POST の
        # リダイレクトを追わないクライアントが失敗する。SDK が作ったルートの中身
        # （ASGI アプリ）だけを取り出して、Web アプリの /mcp に直接置く。
        return starlette_app.routes[0].endpoint

    gate = _BearerGate(endpoint_of(reader), endpoint_of(writer), store)
    return [reader, writer], gate
