"""Time-travel debugging — resume from any checkpoint in history.

Usage:
    uv run python -m audit.time_travel --thread <thread_id>
    uv run python -m audit.time_travel --thread <thread_id> --checkpoint <checkpoint_id>
"""

from __future__ import annotations

import asyncio
import argparse
import uuid

from dotenv import load_dotenv
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from common.db import db_path
from common.github import fetch_pr, post_review_comment
from common.llm import get_llm
from common.schemas import (
    AUTO_APPROVE_THRESHOLD,
    ESCALATE_THRESHOLD,
    PRAnalysis,
    ReviewState,
    risk_level_for,
)


console = Console()
AGENT_ID = "pr-review-agent@v0.1"


def node_fetch_pr(state: ReviewState) -> dict:
    console.print("[cyan]→ fetch_pr[/cyan]")
    pr = fetch_pr(state["pr_url"])
    console.print(f"  [green]✓[/green] {len(pr.files_changed)} files, head {pr.head_sha[:7]}")
    return {
        "pr_title": pr.title,
        "pr_diff": pr.diff,
        "pr_files": pr.files_changed,
        "pr_head_sha": pr.head_sha,
    }


def node_analyze(state: ReviewState) -> dict:
    console.print("[cyan]→ analyze[/cyan]")
    llm = get_llm().with_structured_output(PRAnalysis)
    a: PRAnalysis = llm.invoke([
        {"role": "system", "content": "You are a senior code reviewer. Analyze the PR."},
        {"role": "user", "content": f"Title: {state['pr_title']}\n\nDiff:\n{state['pr_diff']}"},
    ])
    console.print(f"  [green]✓[/green] confidence={a.confidence:.0%}")
    return {"analysis": a}


def node_route(state: ReviewState) -> dict:
    console.print("[cyan]→ route[/cyan]")
    c = state["analysis"].confidence
    if c >= AUTO_APPROVE_THRESHOLD:
        decision = "auto_approve"
    elif c < ESCALATE_THRESHOLD:
        decision = "escalate"
    else:
        decision = "human_approval"
    console.print(f"  [green]✓[/green] decision={decision} (conf={c:.0%})")
    return {"decision": decision}


def node_human_approval(state: ReviewState) -> dict:
    a = state["analysis"]
    resp = interrupt({
        "kind": "approval_request",
        "pr_url": state["pr_url"],
        "confidence": a.confidence,
        "summary": a.summary,
        "comments": [c.model_dump() for c in a.comments],
    })
    return {"human_choice": resp.get("choice"), "human_feedback": resp.get("feedback")}


def node_commit(state: ReviewState) -> dict:
    console.print("[cyan]→ commit[/cyan]")
    if state.get("human_choice") == "approve":
        try:
            body = f"### Review (confidence {state['analysis'].confidence:.0%})\n\n{state['analysis'].summary}"
            post_review_comment(state["pr_url"], body)
            console.print("  [green]✓[/green] posted")
            return {"final_action": "committed"}
        except Exception as e:
            console.print(f"  [red]✗[/red] {e}")
            return {"final_action": "failed"}
    console.print("  [yellow]·[/yellow] skipped")
    return {"final_action": "rejected"}


def node_auto_approve(state: ReviewState) -> dict:
    console.print("[cyan]→ auto_approve[/cyan]")
    return {"final_action": "auto_approved"}


def build_graph(checkpointer=None):
    g = StateGraph(ReviewState)
    for name, fn in [
        ("fetch_pr", node_fetch_pr), ("analyze", node_analyze), ("route", node_route),
        ("human_approval", node_human_approval), ("commit", node_commit), ("auto_approve", node_auto_approve),
    ]:
        g.add_node(name, fn)

    g.add_edge(START, "fetch_pr")
    g.add_edge("fetch_pr", "analyze")
    g.add_edge("analyze", "route")
    g.add_conditional_edges(
        "route", lambda s: s["decision"],
        {"auto_approve": "auto_approve", "human_approval": "human_approval"},
    )
    g.add_edge("auto_approve", END)
    g.add_edge("human_approval", "commit")
    g.add_edge("commit", END)
    return g.compile(checkpointer=checkpointer)


async def list_checkpoints(thread_id: str) -> list[dict]:
    """List all checkpoints for a thread."""
    async with AsyncSqliteSaver.from_conn_string(db_path()) as checkpointer:
        await checkpointer.setup()
        graph = build_graph(checkpointer)
        cfg = {"configurable": {"thread_id": thread_id}}

        history = []
        async for state in graph.aget_state_history(cfg):
            # StateSnapshot has: values, next, config, metadata, created_at, tasks
            cfg_id = state.config.get("configurable", {}).get("checkpoint_id", "unknown") if state.config else "unknown"
            history.append({
                "checkpoint_id": cfg_id,
                "values": state.values,
                "metadata": state.metadata,
                "next": state.next,
            })
        return history


def render_checkpoint(idx: int, cp: dict) -> None:
    """Render a single checkpoint."""
    checkpoint_id = cp["checkpoint_id"][:8] if cp["checkpoint_id"] else "N/A"
    values = cp.get("values", {})

    action = values.get("decision", values.get("final_action", "in_progress"))
    conf = values.get("analysis", {}).confidence if values.get("analysis") else 0
    conf_str = f"{conf:.0%}" if conf else "N/A"

    console.print(
        f"[dim]{idx:3d}[/]  "
        f"[cyan]{checkpoint_id}[/]  "
        f"[magenta]{action}[/]  "
        f"[yellow]conf={conf_str}[/]"
    )


async def show_checkpoint_list(thread_id: str) -> None:
    """Show a list of all checkpoints for a thread."""
    checkpoints = await list_checkpoints(thread_id)

    if not checkpoints:
        console.print(f"[red]No checkpoints found for thread {thread_id}[/red]")
        return

    console.rule(f"[bold]Checkpoints for thread {thread_id}[/bold]")

    # Reverse to show newest first
    for idx, cp in enumerate(reversed(checkpoints), 1):
        render_checkpoint(idx, cp)

    console.print(f"\n[dim]Total: {len(checkpoints)} checkpoints[/dim]")


async def resume_from_checkpoint(
    thread_id: str,
    checkpoint_id: str,
    resume_value: dict | None = None,
) -> None:
    """Resume graph execution from a specific checkpoint."""
    async with AsyncSqliteSaver.from_conn_string(db_path()) as checkpointer:
        await checkpointer.setup()
        graph = build_graph(checkpointer)

        # Find the checkpoint
        cfg = {"configurable": {"thread_id": thread_id, "checkpoint_id": checkpoint_id}}

        try:
            # Try to invoke with resume value
            if resume_value:
                console.print(f"[cyan]Resuming from checkpoint {checkpoint_id[:8]}...[/cyan]")
                result = await graph.ainvoke(Command(resume=resume_value), cfg)
            else:
                console.print(f"[cyan]Inspecting checkpoint {checkpoint_id[:8]}...[/cyan]")
                state = await graph.aget_state(cfg)
                console.print(Panel.fit(
                    f"Checkpoint values:\n{state.values}",
                    title="Checkpoint State",
                    border_style="cyan",
                ))
                return

            console.rule("[bold]Resume Result[/bold]")
            console.print(f"final_action = {result.get('final_action', 'N/A')}")

        except Exception as e:
            console.print(f"[red]Error: {e}[/red]")


def prompt_alternative_answer() -> dict:
    """Prompt user for an alternative answer to try."""
    console.print(Panel.fit(
        "Enter alternative answer",
        border_style="blue",
    ))

    choice = console.input("approve/reject/edit? ").strip().lower()
    while choice not in {"approve", "reject", "edit"}:
        console.print("[red]Invalid choice[/red]")
        choice = console.input("approve/reject/edit? ").strip().lower()

    feedback = console.input("Feedback: ").strip()
    return {"choice": choice, "feedback": feedback}


async def interactive_replay(thread_id: str) -> None:
    """Interactive mode: list checkpoints, pick one, try alternative."""
    checkpoints = await list_checkpoints(thread_id)

    if not checkpoints:
        console.print(f"[red]No checkpoints found for thread {thread_id}[/red]")
        return

    console.rule(f"[bold]Interactive Time-Travel for {thread_id}[/bold]")

    # Show checkpoints
    for idx, cp in enumerate(reversed(checkpoints), 1):
        render_checkpoint(idx, cp)

    console.print()

    # Pick checkpoint
    choice = console.input("Checkpoint number to resume from (or 0 to exit): ").strip()
    if choice == "0":
        return

    try:
        idx = int(choice)
        # Account for reversed order
        cp = checkpoints[-idx]
        checkpoint_id = cp["checkpoint_id"]
    except (ValueError, IndexError):
        console.print("[red]Invalid choice[/red]")
        return

    # Ask for alternative answer
    console.print("[yellow]Try a different human response?[/yellow]")
    cont = console.input("y/n? ").strip().lower()

    if cont == "y":
        resume_value = prompt_alternative_answer()
        await resume_from_checkpoint(thread_id, checkpoint_id, resume_value)
    else:
        console.print("[dim]Skipping alternative response[/dim]")


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Time-travel debugging for PR review agent")
    parser.add_argument("--thread", required=True, help="Thread ID to inspect/resume")
    parser.add_argument("--checkpoint", help="Specific checkpoint ID to resume from")
    parser.add_argument("--interactive", action="store_true", help="Interactive mode")
    parser.add_argument("--list", action="store_true", help="Just list checkpoints")
    args = parser.parse_args()

    if args.list or args.interactive:
        if args.interactive:
            asyncio.run(interactive_replay(args.thread))
        else:
            asyncio.run(show_checkpoint_list(args.thread))
    elif args.checkpoint:
        asyncio.run(resume_from_checkpoint(args.thread, args.checkpoint))
    else:
        # Default: just show list
        asyncio.run(show_checkpoint_list(args.thread))


if __name__ == "__main__":
    main()