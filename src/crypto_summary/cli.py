from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

import click
from rich import box
from rich.console import Console
from rich.table import Table

from .core.ledger import Ledger
from .core.models import CanonicalTx, TxType
from .core.prices import fetch_prices as _fetch_prices_core
from .sources.csv_import import EXCHANGE_SOURCES
from .sources.jp.pbr_crawl import (
    ENV_VAR as _PBR_ENV_VAR,
    SOURCE_ID as _PBR_SOURCE_ID,
    PbrSyncError,
    purge_pbr_crawl_year,
    sync_pbr_crawl,
)


def _fetch_prices(assets: list[str], currency: str) -> dict[str, Decimal]:
    """core.prices.fetch_prices のCLI用ラッパー（警告を rich で表示）。"""
    return _fetch_prices_core(
        assets, currency,
        warn=lambda m: console.print(f"[yellow]警告: {m}[/yellow]"),
    )

# .env をカレントディレクトリ起点で検索してロード
try:
    from dotenv import load_dotenv, find_dotenv
    load_dotenv(find_dotenv(usecwd=True) or ".env")
except ImportError:
    pass

console = Console()
DEFAULT_DB = "ledger.db"


@click.group()
@click.option("--db", default=DEFAULT_DB, show_default=True, help="SQLite ledger path")
@click.pass_context
def cli(ctx: click.Context, db: str) -> None:
    """Crypto-Summary: fetch, normalize, and export exchange trade history."""
    ctx.ensure_object(dict)
    ctx.obj["db"] = db


# ---------------------------------------------------------------------------
# import
# ---------------------------------------------------------------------------

@cli.command("import")
@click.option(
    "--file", "filepath", required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Path to the exchange CSV file",
)
@click.option(
    "--exchange", required=True,
    type=click.Choice(list(EXCHANGE_SOURCES.keys())),
    help="Exchange / format of the CSV",
)
@click.option("--source-id", default=None, help="Custom source identifier (default: exchange name)")
@click.pass_context
def import_cmd(ctx: click.Context, filepath: Path, exchange: str, source_id: str | None) -> None:
    """Import an exchange CSV file into the ledger."""
    sid = source_id or exchange
    source = EXCHANGE_SOURCES[exchange](sid)
    ledger = Ledger(ctx.obj["db"])

    console.print(f"Importing [cyan]{filepath.name}[/cyan] as [bold]{sid}[/bold] ...")
    try:
        txs = source.load(filepath)
    except ValueError as e:
        # 形式違い・口座の指定漏れなど、アダプタが理由を書いたエラーはそのまま見せる
        ledger.close()
        console.print(f"[red]エラー:[/red] {e}")
        raise click.Abort()

    if not txs:
        console.print("[yellow]No transactions found in file.[/yellow]")
        _print_skips(source)
        return

    # 台帳の既存の取引と突き合わせる（SUMM のレポートがある期間の行を飛ばす、
    # Bybit の入出金をまとめる、SUMM が覆う期間や PBR の公式履歴と重なる既存の
    # 取引を置き換える、など）
    txs = source.reconcile(txs, ledger)
    if source.replaced:
        console.print(
            f"[yellow]同じ取引を表す既存の {source.replaced} 件を"
            f"置き換えました[/yellow]")
    if not txs:
        ledger.close()
        console.print("[yellow]No transactions to import.[/yellow]")
        _print_skips(source)
        return
    before = ledger.count(sid)
    ledger.upsert_many(txs)
    after = ledger.count(sid)

    latest_ts = max(t.timestamp for t in txs)
    ledger.set_cursor(sid, latest_ts)

    # CSV単位での削除に使えるよう、取り込みをバッチ記録する
    import uuid as _uuid
    batch_id = f"batch:{_uuid.uuid4().hex[:12]}"
    ledger.record_import_batch(batch_id, sid, exchange, filepath.name, [t.id for t in txs])
    ledger.close()

    new = after - before
    console.print(
        f"[green]✓[/green] {len(txs)} rows parsed  |  "
        f"[green]+{new} new[/green]  |  "
        f"{len(txs) - new} already existed (skipped)  |  "
        f"latest: {latest_ts.strftime('%Y-%m-%d %H:%M')} UTC"
    )
    _print_skips(source)


def _print_skips(source) -> None:
    """アダプタが記録対象外として落とした行の件数を理由別に表示する。"""
    reasons = getattr(source, "skip_reasons", None) or {}
    if not reasons:
        return
    console.print(f"[yellow]{sum(reasons.values())} 行は記録対象外としてスキップ:[/yellow]")
    for reason, n in sorted(reasons.items(), key=lambda kv: -kv[1]):
        console.print(f"  {n:>5}  {reason}")


# ---------------------------------------------------------------------------
# import-wallet (EVM ウォレット複数CSV取り込み)
# ---------------------------------------------------------------------------

_WALLET_EXCHANGES = ["arbiscan"]


@cli.command("import-wallet")
@click.option(
    "--exchange", required=True,
    type=click.Choice(_WALLET_EXCHANGES),
    help="ブロックエクスプローラーの種類",
)
@click.option(
    "--wallet", "wallet_address", required=True,
    help="ウォレットアドレス (0x...)",
)
@click.option(
    "--normal", "normal_file", required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Normal Transactions CSV（通常トランザクション）",
)
@click.option(
    "--erc20", "erc20_file", default=None,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="ERC-20 Token Txns CSV（スワップ・トークン転送）",
)
@click.option(
    "--internal", "internal_file", default=None,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Internal Transactions CSV（コントラクト内部 ETH 転送）",
)
@click.option("--source-id", default=None,
              help="ソース識別子（デフォルト: exchange名）")
@click.option("--gas/--no-gas", "record_gas", default=True, show_default=True,
              help="ガス代を FEE として記録する（実際のウォレット残高と一致させるため既定で有効）")
@click.pass_context
def import_wallet_cmd(
    ctx: click.Context,
    exchange: str,
    wallet_address: str,
    normal_file: Path,
    erc20_file: Path | None,
    internal_file: Path | None,
    source_id: str | None,
    record_gas: bool,
) -> None:
    """EVM ウォレットの取引履歴（Arbiscan / Etherscan CSV）を ledger に取り込む。

    \b
    Arbiscan (arbiscan.io) の「アドレスページ」から各タブの CSV をダウンロードして
    指定する。--normal は必須。--erc20 を追加するとスワップが正確に記録される。

    \b
    例:
      crypto-summary import-wallet \\
        --exchange arbiscan \\
        --wallet 0xABC...123 \\
        --normal export_normal.csv \\
        --erc20 export_erc20.csv \\
        --internal export_internal.csv \\
        --source-id my_arbitrum
    """
    from .sources.evm.arbiscan import ArbiscanCsvSource

    sid = source_id or exchange
    adapter = ArbiscanCsvSource(sid, wallet_address)

    files = [normal_file.name]
    if erc20_file:
        files.append(erc20_file.name)
    if internal_file:
        files.append(internal_file.name)
    console.print(
        f"Importing [cyan]{', '.join(files)}[/cyan] as [bold]{sid}[/bold] ..."
    )

    txs = adapter.load_multi(
        normal_path=normal_file,
        erc20_path=erc20_file,
        internal_path=internal_file,
        record_gas=record_gas,
    )

    if not txs:
        console.print("[yellow]取引が見つかりませんでした。[/yellow]")
        return

    ledger = Ledger(ctx.obj["db"])
    before = ledger.count(sid)
    ledger.upsert_many(txs)
    after = ledger.count(sid)

    latest_ts = max(t.timestamp for t in txs)
    cursor = ledger.get_cursor(sid)
    if cursor is None or latest_ts > cursor:
        ledger.set_cursor(sid, latest_ts)
    ledger.close()

    new = after - before
    console.print(
        f"[green]✓[/green] {len(txs)} 件処理  |  "
        f"[green]+{new} new[/green]  |  "
        f"{len(txs) - new} already existed (skipped)  |  "
        f"latest: {latest_ts.strftime('%Y-%m-%d %H:%M')} UTC"
    )


# ---------------------------------------------------------------------------
# fetch-wallet (Etherscan V2 API でEVMウォレット取得)
# ---------------------------------------------------------------------------

@cli.command("fetch-wallet")
@click.option(
    "--chain", required=True,
    type=click.Choice([
        "ethereum", "arbitrum", "polygon", "base", "optimism", "solana", "aptos", "bitcoin",
    ]),
    help="取得するチェーン（EVM 5種 + solana / aptos / bitcoin）",
)
@click.option("--wallet", "wallet_address", required=True,
              help=("ウォレットアドレス（EVM: 0x...40桁 / Solana: base58 / Aptos: 0x...64桁 / "
                    "Bitcoin: 1… 3… bc1… のアドレスまたは xpub / ypub / zpub）"))
@click.option("--source-id", default=None, help="ソース識別子（デフォルト: chain名）")
@click.option(
    "--api-key", default=None, envvar="ETHERSCAN_API_KEY",
    help="Etherscan V2 APIキー（EVM用、環境変数 ETHERSCAN_API_KEY でも可）",
)
@click.option(
    "--helius-api-key", default=None, envvar="HELIUS_API_KEY",
    help="Helius APIキー（Solana用、環境変数 HELIUS_API_KEY でも可）",
)
@click.option(
    "--aptos-api-key", default=None, envvar="APTOS_API_KEY",
    help="Aptos Indexer APIキー（Aptos用・任意、環境変数 APTOS_API_KEY でも可）",
)
@click.option("--gas/--no-gas", "record_gas", default=True, show_default=True,
              help="ガス代を FEE として記録する（実残高と一致させるため既定で有効）")
@click.pass_context
def fetch_wallet_cmd(
    ctx: click.Context,
    chain: str,
    wallet_address: str,
    source_id: str | None,
    api_key: str | None,
    helius_api_key: str | None,
    aptos_api_key: str | None,
    record_gas: bool,
) -> None:
    """取引履歴を API で取得して ledger に保存する。

    EVM チェーン（Etherscan V2 API）/ Solana（Helius API）/
    Aptos（Aptos Indexer GraphQL）/ Bitcoin（Esplora 互換 API）に対応。
    APIキーはいずれも読み取り専用で出金権限は不要。
    Aptos のみキーは任意（未設定だと匿名レート制限がかかる）。
    Bitcoin はキー不要（既定 mempool.space、駄目なら blockstream.info。
    BITCOIN_ESPLORA_URL で自前ノードに差し替え可）。
    Self-custody ウォレットは xpub / ypub / zpub を渡すと全アドレスを追跡する。

    \b
    EVM 例:
      crypto-summary fetch-wallet --chain arbitrum \\
          --wallet 0xABC...123 --source-id my_arbitrum
    Solana 例:
      crypto-summary fetch-wallet --chain solana \\
          --wallet YOURWALLET... --source-id my_solana
    Aptos 例:
      crypto-summary fetch-wallet --chain aptos \\
          --wallet 0xABC...（64桁） --source-id my_aptos
    Bitcoin 例:
      crypto-summary fetch-wallet --chain bitcoin \\
          --wallet zpub6r... --source-id my_coldcard
    """
    sid = source_id or chain

    if chain == "bitcoin":
        from .sources.bitcoin.esplora import EsploraSource

        try:
            adapter = EsploraSource(sid, wallet_address)
        except ValueError as e:
            console.print(f"[red]エラー:[/red] {e}")
            raise click.Abort()
    elif chain == "solana":
        from .sources.solana.helius import HeliusApiSource

        key = helius_api_key
        if not key:
            console.print(
                "[red]エラー:[/red] Solana には Helius APIキーが必要です。\n"
                "  .env に HELIUS_API_KEY を設定するか、--helius-api-key で指定してください。\n"
                "  発行: https://dev.helius.xyz （無料枠で取得可）"
            )
            raise click.Abort()

        adapter = HeliusApiSource(sid, wallet_address, key)
    elif chain == "aptos":
        from .sources.aptos.indexer import AptosIndexerSource

        if not aptos_api_key:
            console.print(
                "[yellow]注意:[/yellow] Aptos APIキーが未設定です。"
                "匿名アクセスはレート制限が厳しく、履歴が多いと失敗します。\n"
                "  .env に APTOS_API_KEY を設定すると安定します（無料）: https://geomi.dev"
            )
        try:
            adapter = AptosIndexerSource(
                sid, wallet_address, aptos_api_key,
                own_wallets=_registered_aptos_wallets(ctx.obj["db"]),
            )
        except ValueError as e:
            console.print(f"[red]エラー:[/red] {e}")
            raise click.Abort()
    else:
        from .sources.api.etherscan import EtherscanApiSource, CHAIN_IDS

        key = api_key
        if not key:
            console.print(
                "[red]エラー:[/red] EVM には Etherscan V2 APIキーが必要です。\n"
                "  .env に ETHERSCAN_API_KEY を設定するか、--api-key で指定してください。\n"
                "  発行: https://etherscan.io/myapikey"
            )
            raise click.Abort()

        adapter = EtherscanApiSource(sid, wallet_address, key, CHAIN_IDS[chain])
    console.print(
        f"Fetching [cyan]{chain}[/cyan] wallet "
        f"[dim]{wallet_address}[/dim] as [bold]{sid}[/bold] ..."
    )


    try:
        txs = adapter.fetch_all(record_gas=record_gas)
    except Exception as e:
        console.print(f"[red]API エラー:[/red] {e}")
        raise click.Abort()

    for warning in getattr(adapter, "warnings", []):
        console.print(f"[yellow]注意:[/yellow] {warning}")

    # Aptos: 別のアドレスが負担したガス代（このウォレットには計上しない）
    gas_exclusions = list(getattr(adapter, "excluded_gas", []))
    if not txs and not gas_exclusions:
        console.print("[yellow]取引が見つかりませんでした。[/yellow]")
        return

    ledger = Ledger(ctx.obj["db"])
    if gas_exclusions:
        from .sources.aptos.indexer import store_gas_exclusions

        counts = store_gas_exclusions(ledger, gas_exclusions)
        console.print(
            f"別のアドレスが負担したガス代 {len(gas_exclusions)} 件は計上しません"
            f"（以前の記録を集計から外した {counts['moved']} 件 / "
            f"照合記録だけ残した {counts['recorded']} 件）。"
        )
    if not txs:
        ledger.close()
        return
    before = ledger.count(sid)
    ledger.upsert_many(txs)
    after = ledger.count(sid)

    latest_ts = max(t.timestamp for t in txs)
    cursor = ledger.get_cursor(sid)
    if cursor is None or latest_ts > cursor:
        ledger.set_cursor(sid, latest_ts)
    ledger.close()

    new = after - before
    console.print(
        f"[green]✓[/green] {len(txs)} 件処理  |  "
        f"[green]+{new} new[/green]  |  "
        f"{len(txs) - new} already existed (skipped)  |  "
        f"latest: {latest_ts.strftime('%Y-%m-%d %H:%M')} UTC"
    )


# ---------------------------------------------------------------------------
# inbox (取り込みフォルダ)
# ---------------------------------------------------------------------------

@cli.group("inbox")
def inbox_group() -> None:
    """取り込みフォルダ（IMPORT_DIR/<取引所>/<ファイル>）を走査して台帳へ反映する。

    置かれたファイルは 1 ファイル = 1 バッチとして取り込む。同じ内容なら何もせず、
    内容が変わっていれば旧バッチを消して入れ直す。消えたファイルのデータは残す。
    設計: docs/inbox-design.md
    """


def _inbox_legacy() -> list:
    """入口の外にあるフォルダ単位: 従来の PBR_CRAWL_DIR（設定されていれば）。"""
    from .sources.jp.pbr_crawl import ENV_VAR, SOURCE_ID, resolve_crawl_dir

    directory = resolve_crawl_dir()
    return [(SOURCE_ID, directory, ENV_VAR)] if directory is not None else []


def _inbox_root(dir_opt: Path | None) -> Path | None:
    """入口。無くても従来の PBR_CRAWL_DIR があれば None を返して続行する。"""
    from .core import inbox as cs_inbox

    root = cs_inbox.resolve_import_dir(dir_opt)
    if root is None and not _inbox_legacy():
        console.print(
            f"[red]エラー:[/red] 取り込みフォルダが未設定です。"
            f"--dir で指定するか、環境変数 {cs_inbox.IMPORT_DIR_ENV} を設定してください。"
        )
        raise click.Abort()
    return root


_INBOX_STATUS_STYLE = {
    "imported": "green", "empty": "dim", "new": "cyan", "pending": "cyan",
    "error": "red", "too_large": "red", "missing": "yellow", "deleted": "yellow",
}


def _print_inbox_report(report: dict) -> None:
    if not report.get("exists", True) and report.get("root"):
        console.print(f"[yellow]{report['root']} がありません。[/yellow]")
    kind = "予定" if report.get("dry_run") else "結果"
    console.print(
        f"[bold]{kind}[/bold]  新規 {len(report['imported'])} / 入れ直し {len(report['replaced'])} / "
        f"変更なし {report['unchanged']} / エラー {len(report['errors'])} / "
        f"整定待ち {len(report['pending'])} / 見送り {len(report.get('blocked', []))} / "
        f"消失 {len(report['missing'])}"
    )
    for p in report["imported"]:
        console.print(f"  [green]+[/green] {p}")
    for p in report["replaced"]:
        console.print(f"  [green]↻[/green] {p}")
    for e in report["errors"]:
        console.print(f"  [red]✗[/red] {e['path']}: {e['message']}")
    for b in report.get("blocked", []):
        console.print(f"  [yellow]■[/yellow] {b['path']}: {b['message']}（--force で取り込めます）")
    for p in report["pending"]:
        console.print(f"  [cyan]…[/cyan] {p}（更新直後のため次回）")
    for p in report["missing"]:
        console.print(f"  [yellow]?[/yellow] {p}（ファイルが無くなりました。取引は残っています）")
    for p in report.get("too_large", []):
        console.print(f"  [red]![/red] {p}（大きすぎます）")
    if report.get("unknown_folders"):
        console.print(
            f"  [yellow]対応外のフォルダ名:[/yellow] {', '.join(report['unknown_folders'])}"
            "（crypto-summary inbox status で使える名前を確認）"
        )
    for p in report.get("root_files", []):
        console.print(f"  [dim]無視:[/dim] {p}（取引所のフォルダの中に置いてください）")


@inbox_group.command("status")
@click.option("--dir", "dir_opt", default=None, type=click.Path(file_okay=False, path_type=Path),
              help="取り込みフォルダ（省略時: 環境変数 IMPORT_DIR）")
@click.pass_context
def inbox_status_cmd(ctx: click.Context, dir_opt: Path | None) -> None:
    """取り込みフォルダの状態（ファイルごとの取り込み状況）を表示する。"""
    from .core import inbox as cs_inbox

    root = _inbox_root(dir_opt)
    st = cs_inbox.status(ctx.obj["db"], root, legacy_folders=_inbox_legacy())
    if root is not None:
        console.print(f"取り込みフォルダ: [cyan]{root}[/cyan]" + ("" if st["exists"] else "  [yellow](まだありません)[/yellow]"))
    else:
        console.print("取り込みフォルダ: [dim]未設定（IMPORT_DIR）。従来の PBR_CRAWL_DIR だけを見ています[/dim]")
    console.print(f"使えるフォルダ名（取引所）: {', '.join(st['exchanges'])}")
    console.print(f"フォルダ単位の取引所: {', '.join(st['folder_exchanges'])}（<名前>/ ディレクトリ全体で 1 単位）")
    if not st["files"]:
        console.print("[dim]ファイルはありません。IMPORT_DIR/<取引所>/ に取引履歴を置いてください。[/dim]")
    else:
        table = Table(show_header=True, header_style="bold")
        table.add_column("状態")
        table.add_column("ファイル", overflow="fold")
        table.add_column("取引所")
        table.add_column("ソースID")
        table.add_column("取引数", justify="right")
        table.add_column("取り込み日時")
        table.add_column("備考")
        for f in st["files"]:
            style = _INBOX_STATUS_STYLE.get(f["status"], "")
            state = f["status"] + ("（更新あり）" if f.get("changed") else "")
            path = f["path"] + (f"  ← {f['directory']}" if f.get("legacy") and f.get("directory") else "")
            table.add_row(
                f"[{style}]{state}[/{style}]" if style else state,
                path, f["exchange"], f["source"],
                "" if f.get("tx_count") is None else str(f["tx_count"]),
                (f.get("imported_at") or "")[:16].replace("T", " "),
                f.get("message") or "",
            )
        console.print(table)
    if st["unknown_folders"]:
        console.print(f"[yellow]対応外のフォルダ名:[/yellow] {', '.join(st['unknown_folders'])}")
    for p in st["root_files"]:
        console.print(f"[dim]無視:[/dim] {p}（取引所のフォルダの中に置いてください）")


@inbox_group.command("sync")
@click.option("--dir", "dir_opt", default=None, type=click.Path(file_okay=False, path_type=Path),
              help="取り込みフォルダ（省略時: 環境変数 IMPORT_DIR）")
@click.option("--dry-run", is_flag=True, default=False, help="取り込まず、予定だけ表示する")
@click.option("--retry", "retry_paths", multiple=True, metavar="PATH",
              help="内容が同じでも入れ直すファイル（入口からの相対パス。複数可）")
@click.option("--force", is_flag=True, default=False,
              help="フォルダ単位の取引所（PBR クローラー）が見送り状態でも取り込む")
@click.option("--watch", is_flag=True, default=False, help="常駐して繰り返し走査する")
@click.option("--interval", default=None, type=int, metavar="SEC",
              help="--watch の間隔（省略時: 環境変数 INBOX_POLL_SECONDS、既定 30）")
@click.pass_context
def inbox_sync_cmd(
    ctx: click.Context, dir_opt: Path | None, dry_run: bool,
    retry_paths: tuple[str, ...], force: bool, watch: bool, interval: int | None,
) -> None:
    """取り込みフォルダを走査し、必要なファイルだけ取り込む。

    PBR_CRAWL_DIR が設定されていれば、従来の PBR クローラー連携もここで取り込む。
    """
    import time as _time

    from .core import inbox as cs_inbox

    root = _inbox_root(dir_opt)
    db = ctx.obj["db"]
    every = interval if interval is not None else (cs_inbox.poll_seconds() or cs_inbox.DEFAULT_POLL_SECONDS)
    while True:
        report = cs_inbox.sync_inbox(db, root, dry_run=dry_run, retry=set(retry_paths),
                                     force=force, legacy_folders=_inbox_legacy())
        _print_inbox_report(report)
        if not watch or dry_run:
            break
        retry_paths = ()
        try:
            _time.sleep(max(1, every))
        except KeyboardInterrupt:
            break


@inbox_group.command("forget")
@click.argument("path")
@click.option("--dir", "dir_opt", default=None, type=click.Path(file_okay=False, path_type=Path),
              help="取り込みフォルダ（省略時: 環境変数 IMPORT_DIR）")
@click.option("--yes", "-y", is_flag=True, default=False, help="確認プロンプトをスキップ")
@click.pass_context
def inbox_forget_cmd(ctx: click.Context, path: str, dir_opt: Path | None, yes: bool) -> None:
    """そのファイル由来の取引を台帳から削除する（ファイル自体は触らない）。

    ファイルがまだフォルダにあれば「削除済み」として記録し、次の走査で入れ直さない。
    """
    from .core import inbox as cs_inbox

    root = _inbox_root(dir_opt)
    if not yes and not click.confirm(f"{path} 由来の取引を削除します。よろしいですか？"):
        console.print("[dim]キャンセルしました。[/dim]")
        return
    result = cs_inbox.forget_file(ctx.obj["db"], path, root)
    if not result["ok"]:
        console.print(f"[red]{result.get('message')}[/red]")
        raise click.Abort()
    console.print(f"[green]✓[/green] {result['deleted']} 件を削除しました。")
    if result.get("kept_row"):
        console.print("[dim]ファイルはフォルダに残っています。入れ直すには crypto-summary inbox sync --retry PATH[/dim]")


# ---------------------------------------------------------------------------
# add (手動でトランザクションを1件追加)
# ---------------------------------------------------------------------------

@cli.command("add")
@click.option("--source", required=True,
              help="追加先のソース識別子（例: pbr_lending）")
@click.option("--type", "tx_type", required=True,
              type=click.Choice([t.value for t in TxType]),
              help="取引種別")
@click.option("--date", "date_str", required=True, metavar="YYYY-MM-DD[THH:MM:SS]",
              help="日時（UTC）。時刻省略時は 00:00:00")
@click.option("--received", nargs=2, type=str, default=None, metavar="ASSET AMOUNT",
              help="受取（入金/報酬など）。例: --received BTC 0.1")
@click.option("--sent", nargs=2, type=str, default=None, metavar="ASSET AMOUNT",
              help="送出（出金など）。例: --sent XRP 50")
@click.option("--fee", nargs=2, type=str, default=None, metavar="ASSET AMOUNT",
              help="手数料。例: --fee JPY 100")
@click.option("--note", default=None, help="メモ（label に格納）")
@click.pass_context
def add_cmd(ctx: click.Context, source: str, tx_type: str, date_str: str,
            received: tuple[str, str] | None, sent: tuple[str, str] | None,
            fee: tuple[str, str] | None, note: str | None) -> None:
    """トランザクションを1件、手動で ledger に追加する。

    CSV出力がない期間の入出金などを手で補うための簡易コマンド。
    \b
    例:
      crypto-summary add --source pbr_lending --type deposit \\
          --date 2026-01-13 --received USDC 3000
      crypto-summary add --source pbr_lending --type withdraw \\
          --date 2026-06-02 --sent XRP 50 --note "返還"
    """
    ts = _parse_date(date_str)
    if ts is None:
        raise click.BadParameter("--date は必須です。")

    def _pair(p: tuple[str, str] | None) -> tuple[str | None, Decimal | None]:
        if not p:
            return None, None
        asset, amount = p
        try:
            return asset.upper(), Decimal(amount)
        except InvalidOperation as e:
            raise click.BadParameter(f"金額が不正です: {amount!r}") from e

    recv_asset, recv_amount = _pair(received)
    sent_asset, sent_amount = _pair(sent)
    fee_asset, fee_amount = _pair(fee)

    if not any([recv_amount, sent_amount, fee_amount]):
        raise click.BadParameter(
            "--received / --sent / --fee のいずれか1つは指定してください。")

    # 同一内容の重複追加を避けるため、入力値からIDを生成する
    raw_key = (f"manual|{date_str}|{tx_type}|"
               f"{recv_asset}:{recv_amount}|{sent_asset}:{sent_amount}|"
               f"{fee_asset}:{fee_amount}|{note or ''}")
    tx = CanonicalTx(
        id=CanonicalTx.make_id(source, raw_key),
        source=source,
        timestamp=ts,
        type=TxType(tx_type),
        received_asset=recv_asset, received_amount=recv_amount,
        sent_asset=sent_asset, sent_amount=sent_amount,
        fee_asset=fee_asset, fee_amount=fee_amount,
        label=note,
        raw={"manual": True},
    )

    ledger = Ledger(ctx.obj["db"])
    before = ledger.count(source)
    ledger.upsert(tx)
    after = ledger.count(source)
    cursor = ledger.get_cursor(source)
    if cursor is None or ts > cursor:
        ledger.set_cursor(source, ts)
    ledger.close()

    if after > before:
        console.print(
            f"[green]✓[/green] 追加しました（{source}）: "
            f"{tx_type} {ts.strftime('%Y-%m-%d %H:%M')} UTC  id={tx.id}")
    else:
        console.print(
            f"[yellow]同一内容が既に存在します（スキップ）: id={tx.id}[/yellow]")


# ---------------------------------------------------------------------------
# remove (手動で1件削除 / CSV単位で削除)
# ---------------------------------------------------------------------------

@cli.command("remove")
@click.option("--id", "tx_id", default=None, metavar="TX_ID",
              help="削除するトランザクションのID（show コマンドで確認）")
@click.option("--file", "filepath", default=None,
              type=click.Path(exists=True, dir_okay=False, path_type=Path),
              help="このCSVをインポートした際の取引のみを削除する")
@click.option("--exchange", default=None,
              type=click.Choice(list(EXCHANGE_SOURCES.keys())),
              help="--file 使用時のCSVフォーマット（import時と同じ値）")
@click.option("--source-id", default=None,
              help="--file 使用時のソースID（import時に指定したもの。省略時は exchange名）")
@click.option("--yes", "-y", is_flag=True, default=False,
              help="確認プロンプトをスキップ")
@click.pass_context
def remove_cmd(ctx: click.Context, tx_id: str | None, filepath: Path | None,
               exchange: str | None, source_id: str | None, yes: bool) -> None:
    """トランザクションを削除する。

    \b
    1件のみ削除（IDを指定）:
      crypto-summary show --source pbr_lending   # IDを確認
      crypto-summary remove --id a1b2c3d4e5f67890

    \b
    特定CSVの内容だけ削除（import時と同じファイル・フォーマットを指定）:
      crypto-summary remove --file binance_2025.csv --exchange binance

    CSVモードは import と同じアダプタで再パースしてIDを復元し、
    そのIDに一致する取引だけを削除する（他のCSV由来の取引は残る）。
    """
    if filepath is not None:
        _remove_by_file(ctx, filepath, exchange, source_id, yes)
        return
    if tx_id is None:
        raise click.BadParameter("--id か --file のどちらかを指定してください。")
    _remove_by_id(ctx, tx_id, yes)


def _remove_by_id(ctx: click.Context, tx_id: str, yes: bool) -> None:
    ledger = Ledger(ctx.obj["db"])
    tx_list = ledger.all(limit=None)
    target = next((t for t in tx_list if t.id == tx_id), None)

    if target is None:
        console.print(f"[yellow]ID '{tx_id}' は見つかりません。[/yellow]")
        ledger.close()
        return

    console.print(
        f"  {target.timestamp.strftime('%Y-%m-%d %H:%M')} UTC  "
        f"[cyan]{target.type.value}[/cyan]  source={target.source}  id={target.id}"
    )
    if not yes:
        if not click.confirm("このトランザクションを削除しますか？"):
            console.print("[dim]キャンセルしました。[/dim]")
            ledger.close()
            return

    ledger.delete_by_id(tx_id)
    ledger.close()
    console.print(f"[green]✓[/green] 削除しました: id={tx_id}")


def _remove_by_file(ctx: click.Context, filepath: Path, exchange: str | None,
                    source_id: str | None, yes: bool) -> None:
    if exchange is None:
        raise click.BadParameter("--file 使用時は --exchange も指定してください。")
    sid = source_id or exchange
    source = EXCHANGE_SOURCES[exchange](sid)

    console.print(
        f"[cyan]{filepath.name}[/cyan] を [bold]{sid}[/bold] として再パースし、"
        f"一致する取引を検索します ...")
    txs = source.load(filepath)
    if not txs:
        console.print("[yellow]CSVから取引を読み取れませんでした。[/yellow]")
        return

    ledger = Ledger(ctx.obj["db"])
    existing = {t.id for t in ledger.all(source=sid, limit=None)}
    target_ids = [t.id for t in txs if t.id in existing]
    missing = len(txs) - len(target_ids)

    if not target_ids:
        console.print(
            f"[yellow]このCSV由来の取引は ledger に見つかりませんでした"
            f"（source={sid}）。[/yellow]")
        ledger.close()
        return

    console.print(
        f"  CSV {len(txs)} 行のうち [bold]{len(target_ids)} 件[/bold] が "
        f"ledger に存在します"
        + (f"（{missing} 件は未登録）" if missing else "") + "。")
    if not yes:
        if not click.confirm(f"{len(target_ids)} 件削除します。よろしいですか？"):
            console.print("[dim]キャンセルしました。[/dim]")
            ledger.close()
            return

    deleted = sum(1 for tid in target_ids if ledger.delete_by_id(tid))
    ledger.close()
    console.print(
        f"[green]✓[/green] {deleted} 件を削除しました（source={sid}）。")


# ---------------------------------------------------------------------------
# exclude-rejected / excluded（取引所が却下した取引を、原本と照合して集計から外す）
# ---------------------------------------------------------------------------

def _exclusion_effect(tx: CanonicalTx) -> dict[str, Decimal]:
    """この取引を集計から外したときの残高の増減（資産 → 増減量）。"""
    effect: dict[str, Decimal] = {}
    for asset, amount, sign in (
        (tx.received_asset, tx.received_amount, -1),
        (tx.sent_asset, tx.sent_amount, 1),
        (tx.fee_asset, tx.fee_amount, 1),
    ):
        if asset and amount:
            effect[asset] = effect.get(asset, Decimal(0)) + sign * amount
    return effect


def _tx_amounts(tx: CanonicalTx) -> str:
    parts = []
    if tx.sent_asset and tx.sent_amount:
        parts.append(f"-{tx.sent_amount} {tx.sent_asset}")
    if tx.received_asset and tx.received_amount:
        parts.append(f"+{tx.received_amount} {tx.received_asset}")
    if tx.fee_asset and tx.fee_amount:
        parts.append(f"手数料 {tx.fee_amount} {tx.fee_asset}")
    return "  ".join(parts) or "-"


@cli.command("exclude-rejected")
@click.option("--file", "filepath", required=True,
              type=click.Path(exists=True, dir_okay=False, path_type=Path),
              help="取引所からダウンロードした原本の CSV")
@click.option("--exchange", required=True,
              type=click.Choice(list(EXCHANGE_SOURCES.keys())),
              help="CSV の形式（取り込んだときと同じ値）")
@click.option("--source-id", default=None,
              help="取り込み先の口座 ID（取り込んだときと同じ値。省略時は exchange 名）")
@click.option("--id", "only_ids", multiple=True, metavar="ID",
              help="対象を絞る（台帳の取引 ID か、取引所の取引 ID）。複数指定可")
@click.option("--yes", "-y", is_flag=True, default=False,
              help="確認プロンプトをスキップ")
@click.pass_context
def exclude_rejected_cmd(ctx: click.Context, filepath: Path, exchange: str,
                         source_id: str | None, only_ids: tuple[str, ...],
                         yes: bool) -> None:
    """取引所が却下した取引を、原本と照合してから集計から外す。

    以前のバージョンは、Nexo が却下した出金（Details が rejected / ...）も
    出金として取り込み、出金額と手数料を残高から引いていた。今は取り込み時に
    記録しないが、取り込み済みの行は台帳に残っているので、このコマンドで外す。

    \b
      1. 原本の CSV を取り込みと同じ形式で読み、却下された行を集める
      2. 同じ取引 ID の記録が台帳にあり、その内容（取り込んだときの原本の行）が
         いま読んだ原本の行と全列一致するかを照合する
      3. 一致したものだけを台帳から外し、照合記録（原本のファイル名・SHA-256・
         行、外した理由と時刻、外す前の記録）を残す

    外した取引は、同じ CSV を取り込み直しても台帳に戻らない。
    一覧と取り消しは `crypto-summary excluded`。

    \b
    例:
      crypto-summary --db data/<利用者>.db exclude-rejected \\
          --file nexo_transactions.csv --exchange nexo_auto
    """
    import hashlib

    sid = source_id or exchange
    adapter = EXCHANGE_SOURCES[exchange](sid)
    try:
        adapter.load(filepath)
    except ValueError as e:
        console.print(f"[red]エラー:[/red] {e}")
        raise click.Abort()
    rejected = list(getattr(adapter, "rejected", []))
    if only_ids:
        wanted = set(only_ids)
        rejected = [r for r in rejected if r.id in wanted or r.key in wanted]
        found = {r.id for r in rejected} | {r.key for r in rejected}
        for missing in sorted(wanted - found):
            console.print(
                f"[yellow]原本の却下された行に見つかりません: {missing}[/yellow]")
    if not rejected:
        console.print("[yellow]原本に却下された取引はありません。[/yellow]")
        return

    file_sha256 = hashlib.sha256(filepath.read_bytes()).hexdigest()
    ledger = Ledger(ctx.obj["db"])
    try:
        already = ledger.excluded_ids()
        targets: list[tuple] = []
        mismatches: list[tuple] = []
        table = Table(box=box.SIMPLE_HEAVY, show_lines=False)
        for col in ("取引所の ID", "台帳の ID", "日時 (UTC)", "原本の状態", "照合"):
            table.add_column(col)
        for r in rejected:
            tx = ledger.get(r.id)
            if tx is None:
                verdict = ("[dim]外し済み[/dim]" if r.id in already
                           else "[dim]台帳になし[/dim]")
                when = "-"
            else:
                when = tx.timestamp.strftime("%Y-%m-%d %H:%M:%S")
                diff = sorted(
                    k for k, v in r.row.items()
                    if k is not None and tx.raw.get(k) != v
                )
                if diff:
                    verdict = "[red]相違あり[/red]"
                    mismatches.append((r, diff))
                else:
                    verdict = f"[green]一致[/green]  {_tx_amounts(tx)}"
                    targets.append((r, tx))
            table.add_row(r.key, r.id, when, r.status, verdict)
        console.print(table)
        for r, diff in mismatches:
            console.print(
                f"[red]外しません[/red]: {r.key} は台帳の記録と原本の行が違います"
                f"（相違あり: {', '.join(diff)}）。原本のファイルを確かめてください。",
                soft_wrap=True,
            )

        if not targets:
            console.print("[yellow]集計から外す取引はありません。[/yellow]")
            return

        effect: dict[str, Decimal] = {}
        for _, tx in targets:
            for asset, delta in _exclusion_effect(tx).items():
                effect[asset] = effect.get(asset, Decimal(0)) + delta
        console.print("外すと残高がこれだけ変わります（口座 "
                      f"[bold]{sid}[/bold]）:")
        for asset, delta in sorted(effect.items()):
            console.print(f"  {asset}: {delta:+f}")

        if not yes and not click.confirm(
            f"原本と一致した {len(targets)} 件を集計から外します。よろしいですか？"
        ):
            console.print("[dim]キャンセルしました。[/dim]")
            return

        for r, tx in targets:
            ledger.exclude_transaction(
                r.id,
                reason=f"取引所が却下した取引（原本の状態: {r.status}）。"
                       "実行されていないため集計から外した",
                evidence={
                    "exchange": exchange,
                    "file": filepath.name,
                    "file_sha256": file_sha256,
                    "key": r.key,
                    "status": r.status,
                    "row": r.row,
                    "check": "台帳の記録（取り込んだときの原本の行）と原本の行が全列一致",
                },
            )
    finally:
        ledger.close()
    console.print(
        f"[green]✓[/green] {len(targets)} 件を集計から外しました。"
        "照合記録は `crypto-summary excluded` で確認できます。")


@cli.command("excluded")
@click.option("--restore", "restore_id", default=None, metavar="ID",
              help="集計に戻す取引の ID（台帳の ID）")
@click.option("--yes", "-y", is_flag=True, default=False,
              help="確認プロンプトをスキップ")
@click.pass_context
def excluded_cmd(ctx: click.Context, restore_id: str | None, yes: bool) -> None:
    """集計から外した取引と、その照合記録を表示する。--restore で元に戻す。"""
    ledger = Ledger(ctx.obj["db"])
    try:
        records = ledger.excluded_transactions()
        if restore_id is not None:
            rec = next((r for r in records if r["id"] == restore_id), None)
            if rec is None:
                console.print(
                    f"[yellow]集計から外した取引に ID '{restore_id}' はありません。[/yellow]")
                return
            tx = rec["tx"]
            console.print(
                f"  {tx.timestamp.strftime('%Y-%m-%d %H:%M:%S')} UTC  "
                f"[cyan]{tx.type.value}[/cyan]  source={tx.source}  "
                f"{_tx_amounts(tx)}")
            if not yes and not click.confirm("この取引を集計に戻しますか？"):
                console.print("[dim]キャンセルしました。[/dim]")
                return
            ledger.restore_excluded(restore_id)
            console.print(f"[green]✓[/green] 集計に戻しました: id={restore_id}")
            return

        if not records:
            console.print("[dim]集計から外した取引はありません。[/dim]")
            return
        for rec in records:
            tx, ev = rec["tx"], rec["evidence"]
            lines = [
                f"[bold]{rec['id']}[/bold]  口座 {rec['source']}  "
                f"{tx.timestamp.strftime('%Y-%m-%d %H:%M:%S')} UTC  "
                f"[cyan]{tx.type.value}[/cyan]  {_tx_amounts(tx)}",
                f"  理由: {rec['reason']}",
                f"  外した日時: {rec['excluded_at']}",
            ]
            if tx.tx_hash:
                # チェーンの取引は Explorer で引ける番号（Aptos は version）
                lines.append(f"  取引: {tx.tx_hash}")
            if ev.get("file"):
                lines.append(
                    f"  原本: {ev['file']}（SHA-256 {ev.get('file_sha256', '-')}）"
                    f"  取引所の ID {ev.get('key', '-')}")
            if ev.get("check"):
                lines.append(f"  照合: {ev['check']}")
            for line in lines:
                # ハッシュやファイル名を途中で折り返さない（照合記録として写せるように）
                console.print(line, soft_wrap=True)
    finally:
        ledger.close()


# ---------------------------------------------------------------------------
# aptos-gas（取り込み済みの Aptos のガス代を、実際に支払ったウォレットに付け直す）
# ---------------------------------------------------------------------------

# .env.example などの値をキーとして送らない（web の _ENV_KEY_PLACEHOLDERS と同じ考え方）
_KEY_PLACEHOLDERS = frozenset({
    "your_aptos_api_key_here", "your-aptos-api-key", "your_api_key_here", "changeme",
})


def _registered_aptos_wallets(db: str) -> dict[str, str]:
    """登録済みの Aptos ウォレット（アドレス → source_id）。読めなければ空。

    アドレスは平文で保存されているのでマスター鍵は要らない。
    """
    from .core.secrets import SecretStore

    try:
        wallets = SecretStore(db).list_wallets()
    except Exception:  # noqa: BLE001 - 登録が読めなくても取得自体は続ける
        return {}
    return {w["address"]: w["source_id"] for w in wallets if w.get("chain") == "aptos"}


def _aptos_api_key(db: str, given: str | None) -> str | None:
    """Aptos のキー: 引数・環境変数 → 画面で保存したシステムキー → なし（匿名）。"""
    if given and given.strip().lower() not in _KEY_PLACEHOLDERS:
        return given.strip()
    from .core.secrets import SecretStore, SecretStoreError

    try:
        return SecretStore(Path(db).with_name("_system.db")).get_provider_key("aptos")
    except SecretStoreError:
        return None  # マスター鍵が無い等。匿名アクセスで続ける


def _short_aptos(addr: str | None) -> str:
    return f"{addr[:6]}…{addr[-4:]}" if addr else "不明"


def _aptos_gas_plan(ledger: Ledger, sid: str, adapter, txs: list[CanonicalTx]) -> dict:
    """台帳のガス代と、支払者で振り分け直した結果を突き合わせる（台帳は変えない）。"""
    existing = {t.id: t for t in ledger.all(source=sid, tx_type=TxType.FEE.value, limit=None)}
    excluded_ids = ledger.excluded_ids()
    versions = [
        int(t.tx_hash) for t in ledger.all(source=sid, limit=None)
        if t.tx_hash and t.tx_hash.isdigit()
    ]
    # 台帳に取り込み済みの version の範囲（これより新しい取引は次の同期で入る）
    boundary = max(versions) if versions else -1

    keep, add, amount_fix, stale = [], [], [], []
    produced: set[str] = set()
    for tx in txs:
        if tx.type is not TxType.FEE:
            continue
        produced.add(tx.id)
        old = existing.get(tx.id)
        if old is not None:
            (amount_fix if old.fee_amount != tx.fee_amount else keep).append((old, tx))
        elif tx.id not in excluded_ids and int(tx.tx_hash or -1) <= boundary:
            add.append(tx)
    moved = [e for e in adapter.excluded_gas if e.tx.id in existing]
    record = [
        e for e in adapter.excluded_gas
        if e.tx.id not in existing and e.tx.id not in excluded_ids
    ]
    already = [e for e in adapter.excluded_gas if e.tx.id in excluded_ids]
    unresolved_ids = {
        CanonicalTx.make_id(sid, f"{c.version}|gas") for c in adapter.unresolved_gas
    }
    moved_ids = {e.tx.id for e in moved}
    for tid, old in existing.items():
        if (old.label == "gas" and tid not in produced and tid not in moved_ids
                and tid not in unresolved_ids):
            stale.append(old)

    effect = Decimal(0)  # APT 残高の増減
    for e in moved:
        effect += existing[e.tx.id].fee_amount or Decimal(0)
    for tx in add:
        effect -= tx.fee_amount or Decimal(0)
    for old, new in amount_fix:
        effect += (old.fee_amount or Decimal(0)) - (new.fee_amount or Decimal(0))
    return {
        "source": sid, "wallet": adapter.wallet, "existing": existing,
        "keep": keep, "add": add, "amount_fix": amount_fix, "moved": moved,
        "record": record, "already": already, "unresolved": list(adapter.unresolved_gas),
        "stale": stale, "effect": effect, "warnings": list(adapter.warnings),
        "apt_before": ledger.balances(source=sid).get("APT", Decimal(0)),
    }


def _print_aptos_gas_plan(plan: dict) -> None:
    def total(items) -> Decimal:
        return sum((t.fee_amount or Decimal(0) for t in items), Decimal(0))

    existing = plan["existing"]
    gas_rows = [t for t in existing.values() if t.label == "gas"]
    console.print(
        f"\n[bold]{plan['source']}[/bold]  {plan['wallet']}", soft_wrap=True)
    console.print(f"  台帳のガス代: {len(gas_rows)} 件 {total(gas_rows)} APT")
    keep = [old for old, _ in plan["keep"]]
    console.print(f"  このウォレットが支払った（残す）: {len(keep)} 件 {total(keep)} APT")
    moved_old = [existing[e.tx.id] for e in plan["moved"]]
    console.print(
        f"  別のアドレスが負担（集計から外す）: {len(moved_old)} 件 {total(moved_old)} APT")
    by_payer: dict[tuple[str, str | None], list] = {}
    for e in plan["moved"]:
        by_payer.setdefault((e.charge.payer, e.payer_wallet), []).append(existing[e.tx.id])
    for (payer, own), rows in sorted(by_payer.items(), key=lambda x: str(x[0])):
        who = f"自分の別ウォレット「{own}」" if own else "外部スポンサー"
        console.print(
            f"    支払者 {payer}（{who}）: {len(rows)} 件 {total(rows)} APT", soft_wrap=True)
    if plan["add"]:
        console.print(
            f"  他の取引のガス代を負担（台帳に足す）: {len(plan['add'])} 件 "
            f"{total(plan['add'])} APT")
    if plan["amount_fix"]:
        console.print(f"  [yellow]金額を直す: {len(plan['amount_fix'])} 件[/yellow]")
    if plan["record"]:
        console.print(
            f"  台帳に無い取引の照合記録だけ残す（残高は変わらない）: {len(plan['record'])} 件")
    if plan["already"]:
        console.print(f"  [dim]外し済み: {len(plan['already'])} 件[/dim]")
    if plan["unresolved"]:
        console.print(
            f"  [yellow]要確認（支払者を特定できない・台帳は変えない）: "
            f"{len(plan['unresolved'])} 件[/yellow]")
        for c in plan["unresolved"]:
            console.print(f"    version {c.version}: {c.note}", soft_wrap=True)
    if plan["stale"]:
        console.print(
            f"  [yellow]Indexer で見つからない台帳のガス代（変えない）: "
            f"{len(plan['stale'])} 件[/yellow]")
    for w in plan["warnings"]:
        console.print(f"  [yellow]注意:[/yellow] {w}", soft_wrap=True)

    changes = sorted(
        [("外す", existing[e.tx.id], e.charge.payer) for e in plan["moved"]]
        + [("足す", t, (t.raw or {}).get("gas_payer")) for t in plan["add"]]
        + [("金額", new, (new.raw or {}).get("gas_payer")) for _, new in plan["amount_fix"]],
        key=lambda x: (x[1].timestamp, x[1].tx_hash or ""),
    )
    if changes:
        table = Table(box=box.SIMPLE_HEAVY, show_lines=False)
        for col in ("処理", "version", "日時 (UTC)", "ガス代 (APT)", "支払者"):
            table.add_column(col)
        for action, tx, payer in changes:
            table.add_row(
                action, tx.tx_hash or "-", tx.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
                str(tx.fee_amount), _short_aptos(payer))
        console.print(table)
    before = plan["apt_before"]
    console.print(
        f"  APT 残高: {before} → {before + plan['effect']}（{plan['effect']:+f}）")


@cli.command("aptos-gas")
@click.option("--source-id", "source_ids", multiple=True, metavar="ID",
              help="対象のウォレットの登録名。複数指定可。省略時は登録済みの全 Aptos ウォレット")
@click.option("--address", default=None,
              help="--source-id が未登録のときのアドレス（--source-id を 1 つだけ指定したとき）")
@click.option("--aptos-api-key", default=None, envvar="APTOS_API_KEY",
              help="Aptos Indexer APIキー（省略時は画面で保存したキー、無ければ匿名）")
@click.option("--yes", "-y", is_flag=True, default=False,
              help="確認プロンプトをスキップ")
@click.pass_context
def aptos_gas_cmd(ctx: click.Context, source_ids: tuple[str, ...],
                  address: str | None, aptos_api_key: str | None, yes: bool) -> None:
    """取り込み済みの Aptos のガス代を、実際に支払ったウォレットに付け直す。

    以前の版は、ガス代をすべて送信元のウォレットの支出として記録していた。
    スポンサー付き取引（アプリなど別のアドレスがガス代を負担する）でも送信元から
    引いていたので、APT 残高が実際より少なく出る。今は同期のたびに支払者で
    振り分けるが、このコマンドで取り込み済みの範囲を直し、差分を確かめられる。

    \b
      1. 各ウォレットの履歴を Aptos Indexer から取り直し、ガス代ごとに支払者を決める
         （Indexer の gas_fee_payer_address、空なら署名種別で通常の取引かを確かめ、
         決まらなければ取引原本の signature.fee_payer_address）
      2. 台帳のガス代のうち、支払者が別のアドレスのものを照合記録つきで集計から外す
      3. このウォレットが他の取引のガス代を払っていて台帳に無いものを足す
         （台帳に取り込み済みの version の範囲だけ。新しい取引は次の同期で入る）
      4. 支払者を特定できないものは要確認として表示し、台帳は変えない

    送受取や両替の行には触れない。外したガス代は再同期・再取り込みでも台帳に
    戻らない。一覧と取り消しは `crypto-summary excluded`。

    \b
    例:
      crypto-summary --db data/<利用者>.db aptos-gas            # 差分を見て確認
      crypto-summary --db data/<利用者>.db aptos-gas --source-id my_aptos -y
    """
    from .sources.aptos.indexer import AptosIndexerSource, store_gas_exclusions

    db = ctx.obj["db"]
    registered = _registered_aptos_wallets(db)
    by_source = {sid: addr for addr, sid in registered.items()}
    if address and len(source_ids) != 1:
        console.print("[red]エラー:[/red] --address は --source-id を 1 つだけ指定したときに使えます。")
        raise click.Abort()
    targets: list[tuple[str, str]] = []
    if source_ids:
        for sid in source_ids:
            addr = address or by_source.get(sid)
            if not addr:
                console.print(
                    f"[red]エラー:[/red] Aptos ウォレット '{sid}' は登録されていません。"
                    "--address でアドレスを指定してください。")
                raise click.Abort()
            targets.append((sid, addr))
    else:
        targets = sorted((sid, addr) for addr, sid in registered.items())
    if not targets:
        console.print("[yellow]Aptos ウォレットが登録されていません。[/yellow]")
        return
    own_wallets = dict(registered)
    for sid, addr in targets:
        own_wallets.setdefault(addr, sid)
    key = _aptos_api_key(db, aptos_api_key)

    ledger = Ledger(db)
    try:
        plans = []
        for sid, addr in targets:
            console.print(f"取得中: [bold]{sid}[/bold] …")
            try:
                adapter = AptosIndexerSource(sid, addr, key, own_wallets=own_wallets)
                txs = adapter.fetch_all(record_gas=True)
            except Exception as e:  # noqa: BLE001
                console.print(f"[red]エラー:[/red] {sid}: {e}")
                raise click.Abort()
            plans.append(_aptos_gas_plan(ledger, sid, adapter, txs))

        for plan in plans:
            _print_aptos_gas_plan(plan)
        if len(plans) > 1:
            total_effect = sum((p["effect"] for p in plans), Decimal(0))
            console.print(f"\nAptos ウォレット合計の APT 残高の増減: {total_effect:+f}")

        pending = sum(
            len(p["moved"]) + len(p["add"]) + len(p["amount_fix"]) + len(p["record"])
            for p in plans
        )
        if not pending:
            console.print("\n[green]直すガス代はありません。[/green]")
            return
        if not yes and not click.confirm("\nこの内容で台帳を直しますか？"):
            console.print("[dim]キャンセルしました。[/dim]")
            return

        for plan in plans:
            counts = store_gas_exclusions(ledger, plan["moved"] + plan["record"])
            ledger.upsert_many(
                plan["add"] + [new for _, new in plan["amount_fix"]]
                + [new for _, new in plan["keep"]]  # 支払者の照合情報（raw）を残す
            )
            after = ledger.balances(source=plan["source"]).get("APT", Decimal(0))
            console.print(
                f"[green]✓[/green] {plan['source']}: 外した {counts['moved']} 件 / "
                f"照合記録だけ {counts['recorded']} 件 / 足した {len(plan['add'])} 件 / "
                f"金額を直した {len(plan['amount_fix'])} 件  "
                f"APT 残高 {plan['apt_before']} → {after}")
    finally:
        ledger.close()
    console.print("照合記録は `crypto-summary excluded` で確認できます。")


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------

@cli.command()
@click.pass_context
def status(ctx: click.Context) -> None:
    """Show a summary of the ledger contents."""
    ledger = Ledger(ctx.obj["db"])
    sources = ledger.sources()
    total = ledger.count()
    ledger.close()

    if not sources:
        console.print("[yellow]Ledger is empty. Run 'crypto-summary import' to add data.[/yellow]")
        return

    table = Table(title="Ledger Status", box=box.ROUNDED)
    table.add_column("Source", style="cyan")
    table.add_column("Transactions", justify="right", style="green")
    table.add_column("Latest cursor", style="dim")

    for src, cnt, cursor_ts in sources:
        table.add_row(src, str(cnt), cursor_ts or "-")

    console.print(table)
    console.print(f"\nTotal: [bold]{total}[/bold] transactions  |  DB: [dim]{ctx.obj['db']}[/dim]")


# ---------------------------------------------------------------------------
# sources
# ---------------------------------------------------------------------------

@cli.command()
def sources() -> None:
    """import --exchange で指定できるソース一覧を表示する。"""
    table = Table(title="利用可能なソース", box=box.ROUNDED)
    table.add_column("--exchange / --source", style="cyan", min_width=28)
    table.add_column("説明", style="dim")

    _DESC = {
        "binance":              "Binance スポット取引履歴",
        "bybit":                "Bybit（資金調達アカウント履歴・UTA 取引ログ・入出金履歴を自動判定）",
        "summ":                 "SUMM の取引レポート（--source-id の口座の分。その期間は SUMM を正とする）",
        "bitlend":              "BitLending 貸出履歴",
        "pbr":                  "PBR Lending（取引履歴・日次レポート・入出金履歴を自動判定）",
        "pbr_lending":          "PBR Lending 貸出日次レポート",
        "pbr_transfers":        "PBR Lending 入出金履歴",
        "pbr_crawl":            "PBR Lending クローラー正規化JSON（取り込みは sync-pbr を使う）",
        "bitflyer":             "bitFlyer TradeHistory.csv（現物総合台帳）",
        "bitflyer_collateral":  "bitFlyer CollateralHistory.csv（FX/CFD 証拠金）",
        "bitflyer_conversion":  "bitFlyer ConversionHistory.csv（両替）",
        "gmo":                  "GMO コイン取引履歴",
        "nexo_auto":            "Nexo（取引明細・先物取引履歴を自動判定）",
        "nexo_savings":         "Nexo 貯蓄口座（nexo_transactions_*.csv）",
        "nexo_futures":         "Nexo 先物取引（nexo_futures_transactions*.csv・実現損益ベース）",
        "nexo_spot":            "Nexo Pro スポット取引",
        "nexo_dnw":             "Nexo Pro 入出金",
        "universal":            "汎用CSV（テスト・未対応取引所用）",
    }

    for key in EXCHANGE_SOURCES:
        table.add_row(key, _DESC.get(key, ""))

    console.print(table)
    console.print(f"\n[dim]使い方: crypto-summary import --file <csv> --exchange <name>[/dim]")


# ---------------------------------------------------------------------------
# clear
# ---------------------------------------------------------------------------

@cli.command()
@click.option("--source", default=None,
              help="削除するソース（省略すると全データ削除）")
@click.option("--yes", "-y", is_flag=True, default=False,
              help="確認プロンプトをスキップ")
@click.pass_context
def clear(ctx: click.Context, source: str | None, yes: bool) -> None:
    """ledger からトランザクションを削除する（再取り込み前のリセット用）。"""
    ledger = Ledger(ctx.obj["db"])
    target_count = ledger.count(source)

    if target_count == 0:
        console.print(f"[yellow]削除対象がありません"
                      f"{f'（source={source}）' if source else ''}。[/yellow]")
        ledger.close()
        return

    if not yes:
        if not click.confirm(f"{target_count} 件削除します（{source or '全ソース'}）。よろしいですか？"):
            console.print("[dim]キャンセルしました。[/dim]")
            ledger.close()
            return

    n = ledger.clear(source)
    ledger.close()
    console.print(f"[green]✓[/green] {n} 件を削除しました（{source or '全ソース'}）。")


# ---------------------------------------------------------------------------
# sync-pbr (PBRLending-History-Check のクロール結果を取り込む)
# ---------------------------------------------------------------------------

_RECON_STATUS_LABEL = {
    "ok": "[green]一致[/green]",
    "accrued_pending": "[cyan]未収利息の範囲内[/cyan]",
    "warn": "[yellow]要確認[/yellow]",
}


def _print_reconciliation(rows: list[dict]) -> None:
    """台帳残高とサイト実残高の突き合わせを表示する。"""
    if not rows:
        return
    table = Table(title="PBR 残高照合", box=box.ROUNDED)
    table.add_column("資産", style="cyan")
    table.add_column("台帳残高", justify="right")
    table.add_column("サイト実残高", justify="right")
    table.add_column("差分", justify="right")
    table.add_column("未収利息(参考)", justify="right")
    table.add_column("状態")
    for row in rows:
        table.add_row(
            row["currency"], row["ledger"], row["snapshot"], row["drift"],
            row["accrued_interest"],
            _RECON_STATUS_LABEL.get(row["status"], row["status"]),
        )
    console.print(table)
    console.print(
        "[dim]差分は「契約内で発生済みだが、まだ付与されていない利息」で説明できる"
        "ことが多い。未収利息を超える差分は要確認。[/dim]"
    )


@cli.command("sync-pbr")
@click.option(
    "--crawl-dir", default=None,
    type=click.Path(file_okay=False, path_type=Path),
    help=f"PBRLending-History-Check の outputs ディレクトリ（省略時: 環境変数 {_PBR_ENV_VAR}）",
)
@click.option("--force", is_flag=True, default=False,
              help="クロールが正常終了していなくても同期する")
@click.option("--dry-run", is_flag=True, default=False,
              help="削除・取り込みをせず、対象期間と件数だけ表示する")
@click.option("--purge-year", type=int, default=None, metavar="YYYY",
              help="公式CSVへ移行する年を指定して、その年のクロール由来データを削除する（同期はしない）")
@click.option("--yes", "-y", is_flag=True, default=False,
              help="確認プロンプトをスキップ")
@click.pass_context
def sync_pbr_cmd(
    ctx: click.Context, crawl_dir: Path | None, force: bool,
    dry_run: bool, purge_year: int | None, yes: bool,
) -> None:
    """PBR Lending のクロール結果を取り込む（対象期間を洗い替える）。

    クローラーは同じ期間を何度でも取り直すため、追記ではなく期間ごと
    置き換える。何度実行しても結果は同じ。

    取り込みフォルダ（crypto-summary inbox sync）でも同じ処理が走る。
    このコマンドはその PBR 部分だけを、プレビュー付きで実行する互換経路。
    """
    db = ctx.obj["db"]

    if purge_year is not None:
        start = datetime(purge_year, 1, 1, tzinfo=timezone.utc)
        end = datetime(purge_year + 1, 1, 1, tzinfo=timezone.utc)
        ledger = Ledger(db)
        try:
            target = ledger.count_in_window([_PBR_SOURCE_ID], start, end)
        finally:
            ledger.close()
        n = target.get(_PBR_SOURCE_ID, 0)
        if n == 0:
            console.print(f"[yellow]{purge_year} 年のクロール由来データはありません。[/yellow]")
            return
        if not yes and not click.confirm(
            f"{purge_year} 年のクロール由来データ {n} 件を削除します"
            f"（公式CSV由来のデータには触れません）。よろしいですか？"
        ):
            console.print("[dim]キャンセルしました。[/dim]")
            return
        result = purge_pbr_crawl_year(db, purge_year)
        console.print(
            f"[green]✓[/green] {result['deleted']} 件を削除しました"
            f"（{purge_year} 年 / source={_PBR_SOURCE_ID}）。\n"
            f"[dim]公式の年間履歴CSVを import --exchange pbr で取り込んでください。[/dim]"
        )
        return

    try:
        preview = sync_pbr_crawl(db, crawl_dir, force=force, dry_run=True)
    except PbrSyncError as e:
        console.print(f"[red]{e.message}[/red]")
        if e.code in ("marker_missing", "unhealthy"):
            console.print("[dim]--force を付けると強制的に同期できます。[/dim]")
        raise click.Abort()

    window = preview["window"]
    deleted = {k: v for k, v in preview["deleted"].items() if k != "total"}
    viewer_note = (
        f"（うち {preview['parsed_viewer']} 件はビューアへ手動インポートした過年度データ）"
        if preview.get("parsed_viewer") else ""
    )
    crawl_line = (
        f"  クロール : {preview['crawl_window_start'][:10]} 以降\n"
        if preview.get("crawl_window_start") else "  クロール : なし\n"
    )
    console.print(
        f"取り込み元: [cyan]{preview['crawl_dir']}[/cyan]\n"
        f"  対象期間 : {window['start'][:10]} 〜 {window['end_exclusive'][:10]}（末日を含まない）\n"
        + crawl_line +
        f"  取り込み : {preview['parsed']} 件{viewer_note}\n"
        f"  洗い替え : {preview['deleted']['total']} 件"
        f"{'（' + ', '.join(f'{k}={v}' for k, v in sorted(deleted.items())) + '）' if deleted else ''}"
    )
    for warning in preview["sync_warnings"] + preview["crawl_warnings"]:
        console.print(f"[yellow]警告: {warning}[/yellow]")

    if dry_run:
        _print_reconciliation(preview["reconciliation"])
        console.print("[dim]--dry-run のため変更していません。[/dim]")
        return

    if not yes and not click.confirm("この内容で同期しますか？"):
        console.print("[dim]キャンセルしました。[/dim]")
        return

    # 取り込みフォルダのフォルダ単位経路（sync_unit）を通す。内容は従来と同じだが、
    # 画面の「取り込みフォルダ」一覧の記録も更新される（inbox sync と同じ扱いになる）。
    from .core import inbox as cs_inbox
    from .sources.jp.pbr_crawl import resolve_crawl_dir as _resolve_crawl_dir

    directory = _resolve_crawl_dir(crawl_dir)
    key = f"{_PBR_SOURCE_ID}/@{_PBR_ENV_VAR}"
    try:
        result = cs_inbox.sync_unit(
            db, None, key, force=force,
            legacy_folders=[(_PBR_SOURCE_ID, directory, _PBR_ENV_VAR)])
    except PbrSyncError as e:
        console.print(f"[red]{e.message}[/red]")
        raise click.Abort()

    console.print(
        f"[green]✓[/green] {result['parsed']} 件を取り込みました"
        f"（削除 {result['deleted']['total']} 件 / 新規 {result['inserted']} 件）。"
    )
    if result["skip_reasons"]:
        detail = ", ".join(f"{k}={v}" for k, v in sorted(result["skip_reasons"].items()))
        console.print(f"[dim]対象外として除いた行: {result['skipped']} 件（{detail}）[/dim]")
    _print_reconciliation(result["reconciliation"])


# ---------------------------------------------------------------------------
# balance
# ---------------------------------------------------------------------------

_DUST_THRESHOLD = Decimal("0.00000001")


def _filter_dust(bals: dict[str, Decimal], hide_dust: bool) -> dict[str, Decimal]:
    return {a: v for a, v in bals.items()
            if not hide_dust or abs(v) >= _DUST_THRESHOLD}


def _print_balance_table(
    filtered: dict[str, Decimal],
    *,
    title: str,
    total_before_filter: int,
    hide_dust: bool,
    prices: dict[str, Decimal] | None = None,
    currency: str | None = None,
) -> None:
    table = Table(title=title, box=box.ROUNDED)
    table.add_column("資産", style="cyan", min_width=8)
    table.add_column("残高", justify="right", min_width=24)
    if prices is not None and currency:
        table.add_column("評価額", justify="right", min_width=20)

    total_fiat = Decimal(0)
    has_any_price = False

    for asset in sorted(filtered):
        v = filtered[asset]
        style = "red" if v < 0 else "green" if v > 0 else "dim"
        balance_str = f"[{style}]{v:.8f}[/{style}]"

        if prices is not None and currency:
            price = prices.get(asset)
            if price is not None:
                fiat_val = v * price
                total_fiat += fiat_val
                has_any_price = True
                fiat_str = f"{fiat_val:,.2f} {currency}"
            else:
                fiat_str = "-"
            table.add_row(asset, balance_str, fiat_str)
        else:
            table.add_row(asset, balance_str)

    if prices is not None and currency and has_any_price:
        table.add_section()
        table.add_row(
            "[bold]合計[/bold]",
            "",
            f"[bold]{total_fiat:,.2f} {currency}[/bold]",
        )

    console.print(table)
    if hide_dust:
        hidden = total_before_filter - len(filtered)
        if hidden:
            console.print(f"  [dim]（±0.00000001未満の {hidden} 資産を非表示）[/dim]")


@cli.command()
@click.option("--source", "sources", multiple=True,
              help="ソースで絞り込み（複数指定可、省略で全ソース）")
@click.option("--by-source", is_flag=True, default=False,
              help="ソース（口座）ごとに分けて残高を表示")
@click.option("--since", default=None, metavar="YYYY-MM-DD", help="集計開始日（UTC）")
@click.option("--until", default=None, metavar="YYYY-MM-DD", help="集計終了日（UTC）")
@click.option("--hide-dust", is_flag=True, default=True, show_default=True,
              help="残高が±0.00000001未満の資産を非表示")
@click.option("--currency", default=None,
              type=click.Choice(["USD", "JPY", "EUR", "GBP"]),
              help="法定通貨建ての評価額を表示（CoinGecko APIを使用）")
@click.pass_context
def balance(ctx: click.Context, sources: tuple[str, ...], by_source: bool,
            since: str | None, until: str | None, hide_dust: bool,
            currency: str | None) -> None:
    """資産ごとの純残高（受取 − 送出 − 手数料）を表示する。

    --source は複数指定できる (例: --source nexo_spot --source nexo_dnw)。
    --by-source を付けると口座ごとに内訳を表示する。
    --currency を指定すると CoinGecko から現在価格を取得して評価額を表示する。
    """
    since_dt = _parse_date(since)
    until_dt = _parse_date(until, end_of_day=True)
    source_filter: list[str] | None = list(sources) or None

    range_suffix = ""
    if since_dt: range_suffix += f" from {since_dt.date()}"
    if until_dt: range_suffix += f" until {until_dt.date()}"

    ledger = Ledger(ctx.obj["db"])
    if by_source:
        per_source = ledger.balances_by_source(
            source=source_filter, since=since_dt, until=until_dt)
        ledger.close()

        if not per_source:
            console.print("[yellow]残高データがありません。[/yellow]")
            return

        # 全ソースの資産をまとめて一度だけ価格取得する（429 回避）
        prices: dict[str, Decimal] | None = None
        if currency:
            all_assets = {a for bals in per_source.values() for a in bals}
            prices = _fetch_prices(sorted(all_assets), currency)

        for src in sorted(per_source):
            filtered = _filter_dust(per_source[src], hide_dust)
            _print_balance_table(
                filtered,
                title=f"残高サマリー ({src}){range_suffix}",
                total_before_filter=len(per_source[src]),
                hide_dust=hide_dust,
                prices=prices,
                currency=currency,
            )
        return

    bals = ledger.balances(source=source_filter, since=since_dt, until=until_dt)
    ledger.close()

    if not bals:
        console.print("[yellow]残高データがありません。[/yellow]")
        return

    label = ", ".join(sources) if sources else None
    title = "残高サマリー"
    if label: title += f" ({label})"
    title += range_suffix

    filtered = _filter_dust(bals, hide_dust)
    prices = None
    if currency:
        prices = _fetch_prices(list(filtered.keys()), currency)

    _print_balance_table(
        filtered,
        title=title,
        total_before_filter=len(bals),
        hide_dust=hide_dust,
        prices=prices,
        currency=currency,
    )


# ---------------------------------------------------------------------------
# show
# ---------------------------------------------------------------------------

def _compute_running_balances(
    all_txs: list[CanonicalTx],
) -> dict[str, dict[str, Decimal]]:
    """Walk all_txs in timestamp order and return per-tx running balances.

    Returns: {tx_id: {asset: balance_after_tx}}
    """
    balances: dict[str, Decimal] = {}
    result: dict[str, dict[str, Decimal]] = {}

    for tx in all_txs:
        if tx.received_asset and tx.received_amount is not None:
            balances[tx.received_asset] = (
                balances.get(tx.received_asset, Decimal(0)) + tx.received_amount
            )
        if tx.sent_asset and tx.sent_amount is not None:
            balances[tx.sent_asset] = (
                balances.get(tx.sent_asset, Decimal(0)) - tx.sent_amount
            )
        if tx.fee_asset and tx.fee_amount is not None:
            balances[tx.fee_asset] = (
                balances.get(tx.fee_asset, Decimal(0)) - tx.fee_amount
            )
        result[tx.id] = dict(balances)

    return result


def _running_balance_str(tx: CanonicalTx, balances_at: dict[str, dict[str, Decimal]]) -> str:
    """Format the running balance string for a given tx."""
    bal = balances_at.get(tx.id, {})
    tx_type = tx.type.value.lower()

    if tx_type == "trade":
        parts = []
        if tx.sent_asset and tx.sent_asset in bal:
            sv = bal[tx.sent_asset]
            parts.append(f"{tx.sent_asset}: {sv:.6f}")
        if tx.received_asset and tx.received_asset in bal:
            rv = bal[tx.received_asset]
            parts.append(f"{tx.received_asset}: {rv:.6f}")
        return " / ".join(parts) if parts else "-"

    if tx_type == "fee":
        if tx.fee_asset and tx.fee_asset in bal:
            return f"{tx.fee_asset}: {bal[tx.fee_asset]:.6f}"
        return "-"

    if tx_type in ("deposit", "reward"):
        if tx.received_asset and tx.received_asset in bal:
            return f"{tx.received_asset}: {bal[tx.received_asset]:.6f}"
        return "-"

    if tx_type in ("withdraw", "transfer"):
        if tx.sent_asset and tx.sent_asset in bal:
            return f"{tx.sent_asset}: {bal[tx.sent_asset]:.6f}"
        return "-"

    # Fallback: prefer non-fee asset
    for asset in (tx.received_asset, tx.sent_asset, tx.fee_asset):
        if asset and asset in bal:
            return f"{asset}: {bal[asset]:.6f}"
    return "-"


@cli.command()
@click.option("--source", default=None, help="Filter by source")
@click.option("--type", "tx_type", default=None,
              type=click.Choice(["trade", "deposit", "withdraw", "fee", "reward", "transfer"]),
              help="Filter by transaction type")
@click.option("--since", default=None, metavar="YYYY-MM-DD", help="Filter from date (UTC)")
@click.option("--until", default=None, metavar="YYYY-MM-DD", help="Filter until date (UTC)")
@click.option("--limit", default=30, show_default=True, help="Max rows to display")
@click.option("--running-balance", "running_balance", is_flag=True, default=False,
              help="Show per-asset running balance after each transaction")
@click.pass_context
def show(ctx: click.Context, source: str | None, tx_type: str | None,
         since: str | None, until: str | None, limit: int,
         running_balance: bool) -> None:
    """Display normalized transactions from the ledger."""
    since_dt = _parse_date(since)
    until_dt = _parse_date(until, end_of_day=True)

    ledger = Ledger(ctx.obj["db"])

    balances_at: dict[str, dict[str, Decimal]] = {}
    if running_balance:
        # Fetch ALL matching txs (no limit) to compute running balances
        all_txs = ledger.all(
            source=source, tx_type=tx_type,
            since=since_dt, until=until_dt,
            limit=None,
        )
        balances_at = _compute_running_balances(all_txs)

    txs = ledger.all(
        source=source, tx_type=tx_type,
        since=since_dt, until=until_dt,
        limit=limit,
    )
    ledger.close()

    if not txs:
        console.print("[yellow]No transactions found.[/yellow]")
        return

    title = f"Transactions (latest {len(txs)}"
    if source:
        title += f", source={source}"
    if tx_type:
        title += f", type={tx_type}"
    if since_dt:
        title += f", from={since_dt.date()}"
    if until_dt:
        title += f", until={until_dt.date()}"
    title += ")"

    table = Table(title=title, box=box.ROUNDED)
    table.add_column("ID",       style="dim",    min_width=16)
    table.add_column("Timestamp (UTC)", style="dim", min_width=16)
    table.add_column("Type",     style="cyan",   min_width=8)
    table.add_column("Source",   style="dim",    min_width=8)
    table.add_column("Received", style="green",  min_width=20)
    table.add_column("Sent",     style="red",    min_width=20)
    table.add_column("Fee",      style="yellow", min_width=16)
    if running_balance:
        table.add_column("残高", style="blue", min_width=28)

    for tx in txs:
        recv = (
            f"{tx.received_amount:.8f} {tx.received_asset}"
            if tx.received_amount is not None and tx.received_asset
            else "-"
        )
        sent = (
            f"{tx.sent_amount:.8f} {tx.sent_asset}"
            if tx.sent_amount is not None and tx.sent_asset
            else "-"
        )
        fee = (
            f"{tx.fee_amount:.8f} {tx.fee_asset}"
            if tx.fee_amount is not None and tx.fee_asset
            else "-"
        )
        row = [
            tx.id,
            tx.timestamp.strftime("%Y-%m-%d %H:%M"),
            tx.type.value.upper(),
            tx.source,
            recv,
            sent,
            fee,
        ]
        if running_balance:
            row.append(_running_balance_str(tx, balances_at))
        table.add_row(*row)

    console.print(table)
    console.print("[dim]  削除: crypto-summary remove --id <ID>[/dim]")


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------

def _parse_date(value: str | None, end_of_day: bool = False) -> datetime | None:
    if not value:
        return None
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(value, fmt).replace(tzinfo=timezone.utc)
            if end_of_day and fmt == "%Y-%m-%d":
                dt = dt.replace(hour=23, minute=59, second=59)
            return dt
        except ValueError:
            continue
    raise click.BadParameter(f"Cannot parse date: {value!r}. Use YYYY-MM-DD.")


@cli.command("export")
@click.option("--sink", required=True, type=click.Choice(["koinly"]),
              help="Export format / destination")
@click.option("--source", "filter_source", default=None,
              help="Filter by source (default: all sources)")
@click.option("--since", default=None, metavar="YYYY-MM-DD",
              help="Include transactions on or after this date (UTC)")
@click.option("--until", default=None, metavar="YYYY-MM-DD",
              help="Include transactions on or before this date (UTC)")
@click.option("--out", "out_path", default=None, metavar="PATH",
              help="Output file path (default: ./out/<sink>.csv)")
@click.pass_context
def export_cmd(
    ctx: click.Context,
    sink: str,
    filter_source: str | None,
    since: str | None,
    until: str | None,
    out_path: str | None,
) -> None:
    """Export normalized transactions to an external format (e.g. Koinly CSV)."""
    since_dt = _parse_date(since)
    until_dt = _parse_date(until, end_of_day=True)

    ledger = Ledger(ctx.obj["db"])
    txs = ledger.all(
        source=filter_source,
        since=since_dt,
        until=until_dt,
        limit=None,
    )
    ledger.close()

    if not txs:
        console.print("[yellow]No transactions matched the filters.[/yellow]")
        return

    if sink == "koinly":
        from .sinks.koinly_csv import write_koinly_csv
        dest = Path(out_path) if out_path else Path("out") / "koinly.csv"
        n = write_koinly_csv(txs, dest)
        console.print(
            f"[green]✓[/green] Exported [bold]{n}[/bold] transactions to "
            f"[cyan]{dest}[/cyan]"
        )
        if since_dt or until_dt:
            range_parts = []
            if since_dt:
                range_parts.append(f"from {since_dt.date()}")
            if until_dt:
                range_parts.append(f"until {until_dt.date()}")
            console.print(f"  Date filter: [dim]{' '.join(range_parts)}[/dim]")
        if filter_source:
            console.print(f"  Source filter: [dim]{filter_source}[/dim]")


# ---------------------------------------------------------------------------
# fetch (API)
# ---------------------------------------------------------------------------

_API_EXCHANGES = ["bitflyer", "bybit"]

# 取引所ごとの APIキー/シークレットを読む環境変数名
_API_ENV: dict[str, tuple[str, str]] = {
    "bitflyer": ("BITFLYER_API_KEY", "BITFLYER_API_SECRET"),
    "bybit": ("BYBIT_API_KEY", "BYBIT_API_SECRET"),
}

# .env.example のプレースホルダ値（コピーしたまま起動した場合の誤認識を防ぐ）。
_API_KEY_PLACEHOLDERS = frozenset({
    "your_api_key_here",
    "your_api_secret_here",
    "your_api_key",
    "your_api_secret",
    "changeme",
})


def _env_api_value(env_name: str) -> str | None:
    """環境変数から取引所キーを取得する（プレースホルダは未設定扱い）。"""
    import os

    val = os.environ.get(env_name, "").strip()
    if not val or val.lower() in _API_KEY_PLACEHOLDERS:
        return None
    return val


@cli.command("fetch")
@click.option(
    "--exchange", default=None,
    type=click.Choice(_API_EXCHANGES),
    help="API連携する取引所（登録済み口座を --source-id で使う場合は省略可）",
)
@click.option("--source-id", default=None, help="ソースID（登録済み口座のキーを使用）")
@click.option("--api-key", default=None, help="APIキー（未指定時は登録済み口座/環境変数を使用）")
@click.option("--api-secret", default=None,
              help="APIシークレット（未指定時は登録済み口座/環境変数を使用）")
@click.pass_context
def fetch_cmd(
    ctx: click.Context,
    exchange: str | None,
    source_id: str | None,
    api_key: str | None,
    api_secret: str | None,
) -> None:
    """取引所 API から最新データを取得してledgerに保存する。

    APIキーは読み取り専用権限のみ付与してください（出金/送付権限は不要）。
    \b
    使い方:
      事前に口座を登録（推奨。キーは暗号化保存）:
        crypto-summary account add-api --exchange bybit --source-id mybybit \\
            --api-key ... --api-secret ...
        crypto-summary fetch --source-id mybybit
      その場で指定 / 環境変数:
        crypto-summary fetch --exchange bybit --api-key ... --api-secret ...
        （または .env: BYBIT_API_KEY/SECRET, BITFLYER_API_KEY/SECRET）
    """
    if not exchange and not source_id:
        console.print("[red]エラー:[/red] --exchange か --source-id のいずれかを指定してください。")
        raise click.Abort()
    import os

    from .core.secrets import SecretStore, SecretStoreError

    sid = source_id or exchange
    category = "spot"

    # 資格情報の解決順:
    #   1) --api-key/--api-secret が明示された → それを使う（--exchange 必須）
    #   2) 暗号化ストアに口座登録がある → 復号して使う（exchange も保存値）
    #   3) 取引所別の環境変数 → それを使う（--exchange 必須）
    if api_key and api_secret:
        if not exchange:
            console.print("[red]エラー:[/red] --api-key 使用時は --exchange も指定してください。")
            raise click.Abort()
    else:
        store = SecretStore(ctx.obj["db"])
        creds = None
        if source_id:
            try:
                creds = store.get_account_api(source_id)
            except SecretStoreError as e:
                console.print(f"[red]エラー:[/red] {e}")
                raise click.Abort()
        if creds:
            exchange = creds["exchange"]
            api_key = creds["api_key"]
            api_secret = creds["api_secret"]
            category = creds.get("category", "spot")
        elif exchange:
            key_env, secret_env = _API_ENV[exchange]
            api_key = _env_api_value(key_env)
            api_secret = _env_api_value(secret_env)

    if not api_key or not api_secret:
        hint = ""
        if exchange:
            key_env, secret_env = _API_ENV[exchange]
            hint = f"  .env に {key_env} / {secret_env} を設定、または\n"
        console.print(
            "[red]エラー:[/red] APIキーとシークレットが見つかりません。\n"
            f"{hint}"
            "  事前に登録: crypto-summary account add-api ...、または\n"
            "  --api-key / --api-secret で直接指定してください。"
        )
        raise click.Abort()

    if exchange == "bitflyer":
        _fetch_bitflyer(ctx, sid, api_key, api_secret)
    elif exchange == "bybit":
        _fetch_bybit(ctx, sid, api_key, api_secret, category)
    else:
        console.print(f"[red]エラー:[/red] 未対応の取引所です: {exchange}")
        raise click.Abort()


def _save_fetched(
    ctx: click.Context, source_id: str, label: str, txs: list[CanonicalTx]
) -> None:
    """取得済み CanonicalTx を ledger に保存して結果を表示する（共通処理）。"""
    ledger = Ledger(ctx.obj["db"])
    before = ledger.count(source_id)

    if not txs:
        console.print("[yellow]新しいトランザクションがありません。[/yellow]")
        ledger.close()
        return

    ledger.upsert_many(txs)
    latest_ts = max(t.timestamp for t in txs)
    cursor = ledger.get_cursor(source_id)
    if cursor is None or latest_ts > cursor:
        ledger.set_cursor(source_id, latest_ts)
    after = ledger.count(source_id)
    ledger.close()

    new = after - before
    console.print(
        f"[green]✓[/green] {len(txs)} 件取得  |  "
        f"[green]+{new} new[/green]  |  "
        f"{len(txs) - new} already existed (skipped)  |  "
        f"latest: {latest_ts.strftime('%Y-%m-%d %H:%M')} UTC"
    )


def _fetch_bitflyer(
    ctx: click.Context, source_id: str, api_key: str, api_secret: str
) -> None:
    from .sources.api.bitflyer import BitflyerApiSource

    console.print(f"Fetching [cyan]bitFlyer[/cyan] as [bold]{source_id}[/bold] ...")
    try:
        src = BitflyerApiSource(source_id, api_key, api_secret)
        txs = src.fetch_all()
    except Exception as e:
        console.print(f"[red]API エラー:[/red] {e}")
        raise click.Abort()

    _save_fetched(ctx, source_id, "bitFlyer", txs)


def _fetch_bybit(
    ctx: click.Context, source_id: str, api_key: str, api_secret: str,
    category: str = "spot",
) -> None:
    from .sources.api.bybit import BybitApiSource

    console.print(f"Fetching [cyan]Bybit[/cyan] as [bold]{source_id}[/bold] ...")
    try:
        src = BybitApiSource(source_id, api_key, api_secret, category=category)
        txs = src.fetch_all()
    except Exception as e:
        console.print(f"[red]API エラー:[/red] {e}")
        raise click.Abort()

    _save_fetched(ctx, source_id, "Bybit", txs)


# ---------------------------------------------------------------------------
# account（口座ごとの API キー登録 / 暗号化保存）
# ---------------------------------------------------------------------------

@cli.group("account")
def account_group() -> None:
    """口座ごとの API キー登録（暗号化保存）。

    APIキーは取引所アカウント（個人）に紐づくため、口座ごとに登録する。
    キーはマスター鍵 CS_SECRET_KEY で暗号化し <dbname>.secrets.json に保存する
    （平文はどの追跡ファイルにも残さない）。読み取り専用キーのみ登録すること。
    """


@account_group.command("gen-key")
def account_gen_key() -> None:
    """マスター鍵を生成して表示する（.env の CS_SECRET_KEY に設定する）。"""
    from .core.secrets import generate_master_key

    key = generate_master_key()
    console.print("生成したマスター鍵（.env に保存してください。紛失すると復号不可）:")
    console.print(f"\n  [bold]CS_SECRET_KEY={key}[/bold]\n")
    console.print("[dim]リポジトリには絶対にコミットしないこと（.env は .gitignore 済み）。[/dim]")


@account_group.command("add-api")
@click.option("--exchange", required=True, type=click.Choice(_API_EXCHANGES),
              help="取引所")
@click.option("--source-id", required=True, help="この口座のソースID（fetch で指定する名前）")
@click.option("--api-key", required=True, help="読み取り専用 APIキー")
@click.option("--api-secret", required=True, help="APIシークレット")
@click.option("--category", default="spot", show_default=True,
              help="Bybit のカテゴリ（spot 等）")
@click.option("--user", "user_id", default="local", show_default=True,
              help="ユーザーID（将来のマルチユーザー用）")
@click.pass_context
def account_add_api(ctx: click.Context, exchange: str, source_id: str,
                    api_key: str, api_secret: str, category: str, user_id: str) -> None:
    """口座の API キーを暗号化して登録する。"""
    from .core.secrets import SecretStore, SecretStoreError

    store = SecretStore(ctx.obj["db"])
    try:
        store.set_account_api(
            source_id, exchange, api_key, api_secret,
            category=category, user_id=user_id,
        )
    except SecretStoreError as e:
        console.print(f"[red]エラー:[/red] {e}")
        raise click.Abort()
    console.print(
        f"[green]✓[/green] 登録しました: [bold]{source_id}[/bold] "
        f"({exchange}, user={user_id})\n"
        f"[dim]取得: crypto-summary fetch --source-id {source_id}[/dim]"
    )


@account_group.command("list-api")
@click.option("--user", "user_id", default="local", show_default=True,
              help="ユーザーID（all で全ユーザー）")
@click.pass_context
def account_list_api(ctx: click.Context, user_id: str) -> None:
    """登録済み口座（API連携）を一覧表示する。秘密情報は表示しない。"""
    from .core.secrets import SecretStore

    store = SecretStore(ctx.obj["db"])
    rows = store.list_accounts(user_id=None if user_id == "all" else user_id)
    if not rows:
        console.print("[yellow]登録済みの口座がありません。[/yellow]")
        return

    table = Table(title="登録済み口座（API連携）", box=box.ROUNDED)
    table.add_column("ユーザー", style="dim")
    table.add_column("ソースID", style="cyan")
    table.add_column("取引所", style="green")
    table.add_column("カテゴリ", style="dim")
    table.add_column("登録日時", style="dim")
    for r in rows:
        table.add_row(r["user_id"], r["source_id"], r["exchange"],
                      r["category"], r["created_at"][:19])
    console.print(table)


@account_group.command("remove-api")
@click.option("--source-id", required=True, help="削除する口座のソースID")
@click.option("--user", "user_id", default="local", show_default=True, help="ユーザーID")
@click.pass_context
def account_remove_api(ctx: click.Context, source_id: str, user_id: str) -> None:
    """口座の API 資格情報を削除する。"""
    from .core.secrets import SecretStore

    store = SecretStore(ctx.obj["db"])
    if store.delete_account(source_id, user_id=user_id):
        console.print(f"[green]✓[/green] 削除しました: {source_id} (user={user_id})")
    else:
        console.print(f"[yellow]登録が見つかりません: {source_id} (user={user_id})[/yellow]")


# ---------------------------------------------------------------------------
# web (ダッシュボード WebUI)
# ---------------------------------------------------------------------------

def _lan_ip() -> str | None:
    """このマシンの LAN IP アドレスを推定して返す（取得失敗時は None）。"""
    import socket

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # 実際には送信しないが、ルーティングから自分の出口IPを得る
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


@cli.command("web")
@click.option("--host", default="127.0.0.1", show_default=True, help="バインドするホスト")
@click.option("--port", default=8000, show_default=True, type=int, help="ポート番号")
@click.option("--lan", is_flag=True, default=False,
              help="LAN 内の他端末（スマホ等）からアクセス可能にする（host=0.0.0.0）")
@click.option("--reload", is_flag=True, default=False, help="開発用オートリロード")
@click.pass_context
def web_cmd(ctx: click.Context, host: str, port: int, lan: bool, reload: bool) -> None:
    """ダッシュボード WebUI を起動する。

    ブラウザで http://HOST:PORT を開くと資産サマリーを表示できる。
    価格は CoinGecko（read-only）から取得する。

    \b
    例:
      crypto-summary web
      crypto-summary web --lan          # スマホなど同じWi-Fiの端末から見る
      crypto-summary --db my.db web --port 8080
    """
    try:
        import uvicorn  # noqa: F401
        from .web import create_app
    except ImportError:
        console.print(
            "[red]エラー:[/red] Web UI には追加の依存が必要です。\n"
            "  [cyan]pip install 'crypto-summary[web]'[/cyan] "
            "または [cyan]pip install fastapi uvicorn[/cyan] を実行してください。"
        )
        raise click.Abort()

    # --lan 指定時は全インターフェースにバインドする
    if lan:
        host = "0.0.0.0"

    db = ctx.obj["db"]
    app = create_app(db)

    # アクセス用URLを案内する
    if host == "0.0.0.0":
        console.print("[green]Crypto-Summary Web UI[/green] でアクセス可能なURL:")
        console.print(f"  [cyan]http://127.0.0.1:{port}[/cyan]  (このPC)")
        ip = _lan_ip()
        if ip:
            console.print(f"  [cyan]http://{ip}:{port}[/cyan]  (同じWi-Fiのスマホ等から)")
        console.print(f"  (db: [dim]{db}[/dim])  [dim]停止: Ctrl+C[/dim]")
    else:
        console.print(
            f"[green]Crypto-Summary Web UI[/green] → "
            f"[cyan]http://{host}:{port}[/cyan]  (db: [dim]{db}[/dim])\n"
            f"[dim]同じWi-Fiのスマホ等から見るには --lan を付けて再起動してください[/dim]\n"
            f"[dim]停止: Ctrl+C[/dim]"
        )
    import uvicorn
    # loop="asyncio" で Windows の ProactorEventLoop を避ける。
    # ProactorEventLoop はブラウザがリクエストをキャンセルした際に
    # WinError 10054 を大量出力するため SelectorEventLoop を使う。
    # 他 OS では uvicorn が loop 引数を無視するので影響なし。
    uvicorn.run(app, host=host, port=port, reload=reload, log_level="warning", loop="asyncio")
