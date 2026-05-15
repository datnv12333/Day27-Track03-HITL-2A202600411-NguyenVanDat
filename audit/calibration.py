"""Confidence calibration analysis — detect over/under-confident model behavior.

Usage:
    uv run python -m audit.calibration
"""

from __future__ import annotations

import asyncio

from rich.console import Console
from rich.table import Table

from common.db import db_conn


async def analyze_calibration() -> None:
    console = Console()
    console.rule("[bold]Confidence Calibration Analysis[/bold]")

    async with db_conn() as conn:
        # Query 1: Overall calibration
        async with conn.execute("""
            SELECT
                AVG(confidence) as avg_confidence,
                COUNT(CASE WHEN decision IN ('approve', 'auto') THEN 1 END) as approved,
                COUNT(CASE WHEN decision IN ('reject', 'edit') THEN 1 END) as rejected,
                COUNT(*) as total
            FROM audit_events
            WHERE action IN ('human_approval', 'auto_approve', 'route')
              AND decision NOT IN ('pending')
        """) as cur:
            row = await cur.fetchone()
            avg_conf = row["avg_confidence"] if row else 0
            approved = row["approved"] if row else 0
            rejected = row["rejected"] if row else 0
            total = row["total"] if row else 0

    console.print("\n[bold]Overall Calibration:[/bold]")
    console.print(f"  Average confidence: {avg_conf:.1%}")
    console.print(f"  Approval rate: {approved}/{total} ({approved/total:.1%} if total > 0 else 'N/A')")

    # Query 2: Calibration by confidence bucket
    async with db_conn() as conn:
        async with conn.execute("""
            SELECT
                CASE
                    WHEN confidence >= 0.73 THEN 'high (>=73%)'
                    WHEN confidence >= 0.58 THEN 'med (58-72%)'
                    ELSE 'low (<58%)'
                END as bucket,
                AVG(confidence) as avg_conf,
                COUNT(CASE WHEN decision IN ('approve', 'auto', 'committed') THEN 1 END) as approved,
                COUNT(CASE WHEN decision IN ('reject', 'edit', 'rejected') THEN 1 END) as rejected,
                COUNT(*) as total
            FROM audit_events
            WHERE action IN ('human_approval', 'auto_approve', 'route', 'synthesize')
              AND decision NOT IN ('pending')
            GROUP BY bucket
            ORDER BY avg_conf DESC
        """) as cur:
            rows = await cur.fetchall()

    table = Table(title="Calibration by Confidence Bucket")
    table.add_column("Bucket")
    table.add_column("Avg Conf", justify="right")
    table.add_column("Approved", justify="right")
    table.add_column("Rejected", justify="right")
    table.add_column("Total", justify="right")
    table.add_column("Approval Rate", justify="right")

    for r in rows:
        bucket = r["bucket"]
        avg_conf = r["avg_conf"] or 0
        approved = r["approved"] or 0
        rejected = r["rejected"] or 0
        total = r["total"] or 1
        rate = approved / total if total > 0 else 0

        # Color code: green if rate > 70%, yellow if 40-70%, red if <40%
        if rate >= 0.7:
            rate_str = f"[green]{rate:.1%}[/green]"
        elif rate >= 0.4:
            rate_str = f"[yellow]{rate:.1%}[/yellow]"
        else:
            rate_str = f"[red]{rate:.1%}[/red]"

        table.add_row(
            bucket,
            f"{avg_conf:.1%}",
            str(approved),
            str(rejected),
            str(total),
            rate_str
        )

    console.print(table)

    # Query 3: Risk vs Decision correlation
    async with db_conn() as conn:
        async with conn.execute("""
            SELECT
                risk_level,
                decision,
                COUNT(*) as count,
                AVG(execution_time_ms) as avg_time_ms
            FROM audit_events
            WHERE decision NOT IN ('pending')
            GROUP BY risk_level, decision
            ORDER BY
                CASE risk_level WHEN 'low' THEN 1 WHEN 'med' THEN 2 WHEN 'high' THEN 3 END,
                decision
        """) as cur:
            rows = await cur.fetchall()

    table2 = Table(title="Risk Level vs Decision")
    table2.add_column("Risk")
    table2.add_column("Decision")
    table2.add_column("Count", justify="right")
    table2.add_column("Avg Time (ms)", justify="right")

    for r in rows:
        risk = r["risk_level"]
        color = {"low": "green", "med": "yellow", "high": "red"}.get(risk, "white")
        table2.add_row(
            f"[{color}]{risk}[/]",
            r["decision"],
            str(r["count"]),
            f"{r['avg_time_ms'] or 0:.0f}"
        )

    console.print(table2)

    # Recommendations
    console.rule("[bold]Recommendations[/bold]")

    if avg_conf > 0.8 and approved / total < 0.5 if total > 0 else False:
        console.print("[yellow]⚠ Model appears OVER-confident. Consider raising thresholds.[/yellow]")
    elif avg_conf < 0.5 and approved / total > 0.7 if total > 0 else False:
        console.print("[green]✓ Model appears conservative. Could lower thresholds for automation.[/green]")
    else:
        console.print("[green]✓ Calibration looks reasonable.[/green]")


def main() -> None:
    asyncio.run(analyze_calibration())


if __name__ == "__main__":
    main()