"""Command-line entrypoint."""

from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from stock_hunter import db as db_mod
from stock_hunter import pipeline as pipeline_mod
from stock_hunter import universe as universe_mod
from stock_hunter.config import get_config
from stock_hunter.logging_setup import configure

app = typer.Typer(
    add_completion=False,
    help="Daily screener for US micro/small-cap AI and quantum stocks.",
    no_args_is_help=True,
)
console = Console()
log = logging.getLogger(__name__)


def _setup(verbose: bool = False):
    cfg = get_config()
    configure(cfg, verbose)
    return cfg


def _fmt_cap(value) -> str:
    try:
        value = float(value)
    except (TypeError, ValueError):
        return "-"
    if value >= 1e9:
        return f"${value / 1e9:.2f}B"
    return f"${value / 1e6:.0f}M"


def _fmt_score(value) -> str:
    try:
        return f"{float(value):.1f}"
    except (TypeError, ValueError):
        return "-"


def _fmt_delta(value) -> str:
    try:
        delta = int(value)
    except (TypeError, ValueError):
        return ""
    if delta > 0:
        return f"[green]+{delta}[/green]"
    if delta < 0:
        return f"[red]{delta}[/red]"
    return "0"


def render_table(frame, top: int = 20, title: str = "Top picks") -> Table:
    table = Table(title=title, header_style="bold cyan", expand=False)
    table.add_column("#", justify="right", style="dim")
    table.add_column("Ticker", style="bold")
    table.add_column("Name", max_width=28, overflow="ellipsis")
    table.add_column("Themes", max_width=16)
    table.add_column("Cap", justify="right")
    table.add_column("Score", justify="right", style="bold yellow")
    table.add_column("Quant", justify="right")
    table.add_column("Fund", justify="right")
    table.add_column("Hype", justify="right")
    table.add_column("Δ5d", justify="right")

    from rich.markup import escape

    for position, (ticker, row) in enumerate(frame.head(top).iterrows(), start=1):
        table.add_row(
            str(position),
            str(ticker),
            escape(str(row.get("name") or "")[:28]),  # company names may contain brackets
            escape(str(row.get("themes") or "")),
            _fmt_cap(row.get("market_cap")),
            _fmt_score(row.get("composite")),
            _fmt_score(row.get("quant")),
            _fmt_score(row.get("fundamental")),
            _fmt_score(row.get("hype")),
            _fmt_delta(row.get("rank_delta_5d")),
        )
    return table


@app.command("init-db")
def init_db():
    """Create the SQLite schema."""
    cfg = _setup()
    path = db_mod.init_db(cfg)
    console.print(f"[green]Database ready:[/green] {path}")
    console.print(f"[dim]cache:[/dim] {cfg.cache_dir}\n[dim]logs: [/dim] {cfg.log_dir}")


@app.command()
def universe(
    refresh: Annotated[bool, typer.Option("--refresh", help="Re-screen the market now.")] = False,
    show: Annotated[int, typer.Option("--show", help="Print this many rows.")] = 15,
):
    """Build or inspect the screening universe."""
    cfg = _setup()
    db_mod.init_db(cfg)
    with db_mod.session() as conn:
        if refresh:
            with console.status("Screening the market..."):
                stats = universe_mod.refresh(conn, cfg)
            console.print(
                f"[green]Universe refreshed[/green]: screened {stats['screened']}, "
                f"kept {stats['kept']}, new {stats['new']}, dropped {stats['dropped']}"
            )
            themes = ", ".join(f"{k}={v}" for k, v in sorted(stats["themes"].items()))
            console.print(f"[dim]themes:[/dim] {themes or 'none'}")

        rows = universe_mod.load(conn)
        if not rows:
            console.print(
                "[yellow]Universe is empty.[/yellow] Set FMP_API_KEY in .env, then run "
                "`stock-hunter universe --refresh`."
            )
            raise typer.Exit(1)

        console.print(f"\n[bold]{len(rows)} active tickers[/bold]")
        table = Table(header_style="bold cyan")
        for column in ("Ticker", "Name", "Exchange", "Cap", "Themes"):
            table.add_column(column)
        for row in rows[:show]:
            table.add_row(
                row["ticker"],
                str(row.get("name") or "")[:32],
                str(row.get("exchange") or ""),
                _fmt_cap(row.get("market_cap")),
                ",".join(row.get("themes") or {}),
            )
        console.print(table)


@app.command()
def scan(
    skip_hype: Annotated[
        bool, typer.Option("--skip-hype", help="Score without the hype pillar.")
    ] = False,
    skip_fundamentals: Annotated[bool, typer.Option("--skip-fundamentals")] = False,
    limit: Annotated[int, typer.Option("--limit", help="Only scan the first N tickers.")] = 0,
    no_universe_refresh: Annotated[bool, typer.Option("--no-universe-refresh")] = False,
    offline: Annotated[
        bool, typer.Option("--offline", help="Re-score stored data without any API calls.")
    ] = False,
    top: Annotated[int, typer.Option("--top", help="Rows to print.")] = 20,
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
):
    """Run the daily pipeline and persist scores."""
    cfg = _setup(verbose)
    db_mod.init_db(cfg)
    with db_mod.session() as conn:
        result = pipeline_mod.run_scan(
            conn,
            cfg,
            skip_hype=skip_hype,
            skip_fundamentals=skip_fundamentals,
            limit=limit or None,
            refresh_universe=not no_universe_refresh,
            collect=not offline,
        )

    for warning in result.warnings:
        console.print(f"[yellow]![/yellow] {warning}")

    if result.table.empty:
        console.print("[red]No scores produced.[/red] See the warnings above.")
        raise typer.Exit(1)

    console.print(render_table(result.table, top, title=f"Top picks - {result.date}"))
    pillars = ", ".join(f"{k}={v}" for k, v in sorted(result.pillars.items()))
    console.print(
        f"[dim]universe {result.universe_size} | priced {result.priced} | "
        f"passed filters {result.passed_filters} | scored {result.scored} | "
        f"pillars: {pillars} | run {result.run_id}[/dim]"
    )


@app.command("check-provider")
def check_provider():
    """Probe the active market-data provider: what can this setup actually reach?"""
    cfg = _setup()
    from rich.markup import escape

    from stock_hunter.providers import get_provider

    provider = get_provider(cfg)
    try:
        with console.status(f"Probing {provider.source}..."):
            checks = provider.probe()
    finally:
        provider.close()

    table = Table(title=f"Provider check: {provider.source}", header_style="bold cyan")
    table.add_column("Endpoint")
    table.add_column("Status")
    table.add_column("Rows", justify="right")
    table.add_column("Note", overflow="fold")
    for check in checks:
        status = "[green]OK[/green]" if check["ok"] else "[red]FAIL[/red]"
        table.add_row(check["endpoint"], status, str(check["rows"]), escape(check["note"]))
    console.print(table)

    failures = [c for c in checks if not c["ok"]]
    if provider.source == "fmp" and failures:
        console.print(
            "\n[yellow]Some endpoints are unavailable on this FMP plan.[/yellow] "
            "The free tier only serves a whitelist of large caps and returns HTTP 402 for "
            "micro/small caps - useless for this screener. Set [bold]provider: yahoo[/bold] "
            "in config/config.yaml to run for free, or subscribe to a paid FMP tier."
        )
    if any("NOT quarterly" in c["note"] for c in checks):
        console.print(
            "\n[yellow]Quarterly statements are unavailable on this plan.[/yellow] "
            "Cash runway comes from SEC EDGAR instead (free, already wired, better data "
            "for microcaps)."
        )


@app.command()
def backfill(
    days: Annotated[int, typer.Option("--days", help="Calendar days of price history.")] = 400,
    limit: Annotated[int, typer.Option("--limit")] = 0,
):
    """Pull initial price history for the whole universe."""
    cfg = _setup()
    db_mod.init_db(cfg)
    cfg.scan.price_history_days = days
    from stock_hunter.collectors.fmp import FMPCollector

    with db_mod.session() as conn:
        tickers = db_mod.known_tickers(conn)
        if limit:
            tickers = tickers[:limit]
        if not tickers:
            console.print("[yellow]Universe is empty.[/yellow] Run `universe --refresh` first.")
            raise typer.Exit(1)
        logger = db_mod.RunLogger(conn)
        with FMPCollector(cfg) as fmp:
            if not fmp.configured:
                console.print("[red]FMP_API_KEY is not set.[/red]")
                raise typer.Exit(1)
            with console.status(f"Backfilling {len(tickers)} tickers..."):
                written = pipeline_mod.refresh_prices(conn, fmp, tickers, cfg, logger)
    console.print(f"[green]Stored {written} price bars.[/green]")


@app.command()
def dashboard(
    port: Annotated[int, typer.Option("--port")] = 8501,
):
    """Open the Streamlit dashboard."""
    cfg = _setup()
    db_mod.init_db(cfg)
    app_path = Path(__file__).parent / "dashboard" / "app.py"
    console.print(f"[green]Starting dashboard[/green] on http://localhost:{port}")
    subprocess.run(
        [sys.executable, "-m", "streamlit", "run", str(app_path),
         "--server.port", str(port), "--server.headless", "true"],
        check=False,
    )


@app.command()
def post(
    dry_run: Annotated[
        bool, typer.Option("--dry-run/--live", help="Print instead of posting.")
    ] = True,
    top: Annotated[int, typer.Option("--top")] = 0,
    force: Annotated[
        bool, typer.Option("--force", help="Post again even if this scan date was published.")
    ] = False,
):
    """Publish the day's top picks to X."""
    cfg = _setup()
    from stock_hunter.publisher.x_poster import publish

    with db_mod.session() as conn:
        outcome = publish(
            conn, cfg, dry_run=dry_run, top_n=top or cfg.posting.top_n, force=force
        )

    console.print(f"\n[bold]{outcome.status}[/bold] {outcome.message}")
    if outcome.content:
        console.print(f"\n[dim]--- {len(outcome.content)} chars ---[/dim]")
        # markup=False: theme labels like "[quantum]" are literal text, not Rich styles.
        console.print(outcome.content, markup=False, highlight=False)
        console.print()


@app.command()
def demo(
    clear: Annotated[
        bool, typer.Option("--clear", help="Remove the synthetic rows instead of adding them.")
    ] = False,
):
    """Seed labelled synthetic data so the dashboard can be evaluated without a data provider.

    Every symbol is prefixed DEMO- and the database is flagged, so the dashboard shows a
    permanent warning. These are not real companies.
    """
    cfg = _setup()
    from stock_hunter import demo as demo_mod

    if clear:
        removed = demo_mod.clear(cfg)
        console.print(f"[green]Removed {removed} synthetic rows.[/green]")
        return

    try:
        stats = demo_mod.seed(cfg)
    except RuntimeError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc

    console.print(
        f"[green]Seeded {stats['tickers']} synthetic tickers[/green] "
        f"({stats['passed']} passed the filters, {stats['scored']} scored)."
    )
    console.print(
        "\n[bold yellow]These are NOT real companies.[/bold yellow] Every symbol carries the "
        "DEMO- prefix and the dashboard will show a warning banner until you run "
        "`stock-hunter demo --clear`."
    )


@app.command()
def health(runs: Annotated[int, typer.Option("--runs")] = 3):
    """Show the outcome of recent scans, per stage and source."""
    cfg = _setup()
    db_mod.init_db(cfg)
    with db_mod.session(readonly=True) as conn:
        run_ids = [
            r["run_id"]
            for r in conn.execute(
                "SELECT run_id, MAX(id) AS m FROM runs GROUP BY run_id ORDER BY m DESC LIMIT ?",
                (runs,),
            )
        ]
        if not run_ids:
            console.print("[yellow]No runs recorded yet.[/yellow]")
            raise typer.Exit(0)
        table = Table(title="Recent runs", header_style="bold cyan")
        for column in ("Run", "When", "Stage", "Source", "Status", "Message"):
            table.add_column(column, overflow="fold")
        placeholders = ",".join("?" for _ in run_ids)
        from rich.markup import escape

        for row in conn.execute(
            f"SELECT * FROM runs WHERE run_id IN ({placeholders}) ORDER BY id DESC", run_ids
        ):
            status = row["status"]
            colour = {"ok": "green", "error": "red"}.get(status, "yellow")
            table.add_row(
                row["run_id"][:8],
                (row["finished_at"] or "")[:19],
                row["stage"],
                row["source"] or "",
                f"[{colour}]{status}[/{colour}]",
                # Messages carry dicts and error text; escape so brackets survive.
                escape((row["message"] or "")[:80]),
            )
        console.print(table)


if __name__ == "__main__":
    app()
