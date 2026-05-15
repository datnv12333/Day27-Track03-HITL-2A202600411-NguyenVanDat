"""Exercise 4 — Structured SQLite audit trail + durable checkpointer.

Zero setup — SQLite stores everything in a single file (`./hitl_audit.db`).
The audit_events schema is created automatically on first connection.

Goals:
1. Use AsyncSqliteSaver so the graph can resume after a crash.
2. Define and emit an `AuditEntry` for every meaningful step.
3. Verify with `uv run python -m audit.replay --thread <id>`.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import time
import uuid

from dotenv import load_dotenv
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from rich.console import Console
from rich.panel import Panel

from common.db import db_path, write_audit_event
from common.github import fetch_pr, post_review_comment
from common.llm import get_llm
from common.schemas import (
    AUTO_APPROVE_THRESHOLD,
    ESCALATE_THRESHOLD,
    AuditEntry,
    PRAnalysis,
    ReviewState,
    risk_level_for,
)


console = Console()
AGENT_ID = "pr-review-agent@v0.1"


async def audit(state: ReviewState, entry: AuditEntry) -> None:
    """Write one structured AuditEntry row to the `audit_events` table."""
    # TODO: ✅ Call write_audit_event with thread_id, pr_url, and entry
    await write_audit_event(
        thread_id=state["thread_id"],
        pr_url=state["pr_url"],
        entry=entry,
    )


# ─── Reference example — fully worked ─────────────────────────────────────
async def node_fetch_pr(state: ReviewState) -> dict:
    console.print("[cyan]→ fetch_pr[/cyan]")
    t0 = time.monotonic()
    with console.status("[dim]Fetching PR from GitHub...[/dim]"):
        pr = fetch_pr(state["pr_url"])
    console.print(f"  [green]✓[/green] {len(pr.files_changed)} files, head {pr.head_sha[:7]}")
    await audit(state, AuditEntry(
        agent_id=AGENT_ID,
        action="fetch_pr",
        confidence=0.0,
        risk_level="med",
        decision="pending",
        reason=f"Fetched {len(pr.files_changed)} files, head={pr.head_sha[:7]}",
        execution_time_ms=int((time.monotonic() - t0) * 1000),
    ))
    return {
        "pr_title": pr.title,
        "pr_diff": pr.diff,
        "pr_files": pr.files_changed,
        "pr_head_sha": pr.head_sha,
    }
# ───────────────────────────────────────────────────────────────────────────


async def node_analyze(state: ReviewState) -> dict:
    console.print("[cyan]→ analyze[/cyan]")
    t0 = time.monotonic()
    llm = get_llm().with_structured_output(PRAnalysis)
    with console.status("[dim]LLM reviewing the diff...[/dim]"):
        a: PRAnalysis = await llm.ainvoke([
            {
                "role": "system",
                "content": (
                    "You are a senior software engineer performing a code review. "
                    "Analyze the PR diff carefully and produce structured output. "
                    "Be thorough about security issues, bugs, and code quality. "
                    "Set confidence based on how complete and certain your review is. "
                    "IMPORTANT: If your confidence is below 60%, you MUST populate "
                    "escalation_questions with 2–4 specific, context-rich questions "
                    "referencing the specific file/section in the diff that causes uncertainty."
                ),
            },
            {
                "role": "user",
                "content": f"PR Title: {state['pr_title']}\n\nDiff:\n{state['pr_diff']}",
            },
        ])
    console.print(f"  [green]✓[/green] confidence={a.confidence:.0%}, {len(a.comments)} comment(s)")

    # TODO #2: ✅ Emit AuditEntry after LLM analysis
    await audit(state, AuditEntry(
        agent_id=AGENT_ID,
        action="analyze",
        confidence=a.confidence,
        risk_level=risk_level_for(a.confidence),
        reviewer_id=None,
        decision="pending",
        reason=a.confidence_reasoning,
        execution_time_ms=int((time.monotonic() - t0) * 1000),
    ))
    return {"analysis": a}


async def node_route(state: ReviewState) -> dict:
    console.print("[cyan]→ route[/cyan]")
    t0 = time.monotonic()
    c = state["analysis"].confidence
    if c >= AUTO_APPROVE_THRESHOLD:
        decision = "auto_approve"
    elif c < ESCALATE_THRESHOLD:
        decision = "escalate"
    else:
        decision = "human_approval"
    console.print(f"  [green]✓[/green] decision=[bold]{decision}[/bold] (confidence={c:.0%})")

    # TODO #3: ✅ Emit AuditEntry — first row where decision is real
    await audit(state, AuditEntry(
        agent_id=AGENT_ID,
        action="route",
        confidence=c,
        risk_level=risk_level_for(c),
        reviewer_id=None,
        decision=decision,
        reason=f"Routed to {decision} based on confidence={c:.0%}",
        execution_time_ms=int((time.monotonic() - t0) * 1000),
    ))
    return {"decision": decision}


async def node_human_approval(state: ReviewState) -> dict:
    t0 = time.monotonic()
    a = state["analysis"]

    # TODO #4: ✅ Audit BEFORE interrupt — reviewer hasn't responded yet
    await audit(state, AuditEntry(
        agent_id=AGENT_ID,
        action="human_approval",
        confidence=a.confidence,
        risk_level=risk_level_for(a.confidence),
        reviewer_id=None,
        decision="pending",
        reason=a.summary,
        execution_time_ms=int((time.monotonic() - t0) * 1000),
    ))

    resp = interrupt({
        "kind": "approval_request",
        "pr_url": state["pr_url"],
        "confidence": a.confidence,
        "confidence_reasoning": a.confidence_reasoning,
        "summary": a.summary,
        "comments": [c.model_dump() for c in a.comments],
        "diff_preview": state["pr_diff"][:2000],
    })

    # TODO #5: ✅ Audit AFTER resume — now we know the reviewer's choice
    reviewer_id = os.environ.get("GITHUB_USER")
    await audit(state, AuditEntry(
        agent_id=AGENT_ID,
        action="human_approval",
        confidence=a.confidence,
        risk_level=risk_level_for(a.confidence),
        reviewer_id=reviewer_id,
        decision=resp.get("choice", "unknown"),
        reason=resp.get("feedback"),
        execution_time_ms=int((time.monotonic() - t0) * 1000),
    ))

    return {
        "human_choice": resp.get("choice"),
        "human_feedback": resp.get("feedback"),
    }


def _render_comment_body(state: ReviewState) -> str:
    a = state["analysis"]
    lines = [f"### Automated review (confidence {a.confidence:.0%})", "", a.summary, ""]
    for c in a.comments:
        lines.append(f"- **[{c.severity}]** `{c.file}:{c.line or '?'}` — {c.body}")
    if state.get("human_feedback"):
        lines.append(f"\n_Reviewer note: {state['human_feedback']}_")
    if state.get("escalation_answers"):
        lines.append("\n_Reviewer answered escalation questions:_")
        for q, ans in state["escalation_answers"].items():
            lines.append(f"> **{q}** {ans}")
    return "\n".join(lines)


def _post(state: ReviewState) -> str:
    try:
        post_review_comment(state["pr_url"], _render_comment_body(state))
        console.print(f"  [green]✓[/green] posted comment to {state['pr_url']}")
        return "committed"
    except Exception as e:
        console.print(f"  [red]✗[/red] post failed: {e}")
        return "commit_failed"


async def node_commit(state: ReviewState) -> dict:
    console.print("[cyan]→ commit[/cyan]")
    t0 = time.monotonic()

    if state.get("escalation_answers") or state.get("human_choice") == "approve":
        action = _post(state)
    else:
        console.print(f"  [yellow]·[/yellow] skipping comment (choice={state.get('human_choice')})")
        action = "rejected"

    # TODO #8: ✅ Emit AuditEntry for commit outcome
    await audit(state, AuditEntry(
        agent_id=AGENT_ID,
        action="commit",
        confidence=state["analysis"].confidence,
        risk_level=risk_level_for(state["analysis"].confidence),
        reviewer_id=os.environ.get("GITHUB_USER"),
        decision=action,
        reason=state.get("human_feedback") or ("escalation path" if state.get("escalation_answers") else None),
        execution_time_ms=int((time.monotonic() - t0) * 1000),
    ))
    return {"final_action": action}


async def node_auto_approve(state: ReviewState) -> dict:
    console.print("[cyan]→ auto_approve[/cyan]  [dim]high confidence — posting directly[/dim]")
    t0 = time.monotonic()
    a = state["analysis"]
    action = _post(state)

    # TODO #9: ✅ Emit AuditEntry — no human involved, decision is "auto"
    await audit(state, AuditEntry(
        agent_id=AGENT_ID,
        action="auto_approve",
        confidence=a.confidence,
        risk_level=risk_level_for(a.confidence),
        reviewer_id=None,
        decision="auto",
        reason=a.confidence_reasoning,
        execution_time_ms=int((time.monotonic() - t0) * 1000),
    ))
    return {"final_action": f"auto_{action}"}


async def node_escalate(state: ReviewState) -> dict:
    t0 = time.monotonic()
    a = state["analysis"]
    questions = a.escalation_questions or ["What is the intent of this PR?"]

    # TODO #6: ✅ Audit BEFORE interrupt
    await audit(state, AuditEntry(
        agent_id=AGENT_ID,
        action="escalate",
        confidence=a.confidence,
        risk_level=risk_level_for(a.confidence),
        reviewer_id=None,
        decision="pending",
        reason=a.summary,
        execution_time_ms=int((time.monotonic() - t0) * 1000),
    ))

    answers = interrupt({
        "kind": "escalation",
        "pr_url": state["pr_url"],
        "confidence": a.confidence,
        "confidence_reasoning": a.confidence_reasoning,
        "summary": a.summary,
        "risk_factors": a.risk_factors,
        "questions": questions,
    })

    # TODO #7: ✅ Audit AFTER resume — now we have the answers
    await audit(state, AuditEntry(
        agent_id=AGENT_ID,
        action="escalate",
        confidence=a.confidence,
        risk_level=risk_level_for(a.confidence),
        reviewer_id=os.environ.get("GITHUB_USER"),
        decision="escalate",
        reason=str(answers)[:500] if answers else None,
        execution_time_ms=int((time.monotonic() - t0) * 1000),
    ))
    return {"escalation_answers": answers}


async def node_synthesize(state: ReviewState) -> dict:
    console.print("[cyan]→ synthesize[/cyan]")
    t0 = time.monotonic()

    # Check if this is from escalation or from edit
    escalation_qa = state.get("escalation_answers") or {}
    human_feedback = state.get("human_feedback") or ""

    if escalation_qa:
        # Escalation path: synthesize from Q&A
        qa = "\n".join(f"Q: {q}\nA: {a}" for q, a in escalation_qa.items())
        system_prompt = (
            "You are a senior software engineer. You previously reviewed a PR diff "
            "but had low confidence. A human reviewer has now answered your clarifying "
            "questions. Use their answers to produce a refined, more confident review."
        )
        user_content = (
            f"Original diff:\n{state['pr_diff']}\n\n"
            f"Initial analysis:\n{state['analysis'].summary}\n\n"
            f"Reviewer Q&A:\n{qa}\n\n"
            "Produce a refined PR review with updated confidence."
        )
    elif human_feedback and state.get("human_choice") == "edit":
        # Edit path: rewrite review incorporating human feedback
        qa = ""
        system_prompt = (
            "You are a senior software engineer. A human reviewer has provided feedback "
            "on your initial review. Rewrite the review incorporating their feedback, "
            "making it more actionable and precise."
        )
        user_content = (
            f"Original diff:\n{state['pr_diff']}\n\n"
            f"Initial review summary:\n{state['analysis'].summary}\n\n"
            f"Original comments:\n" +
            "\n".join(f"- {c.file}:{c.line} - {c.body}" for c in state['analysis'].comments) +
            f"\n\nHuman feedback:\n{human_feedback}\n\n"
            "Rewrite the review incorporating the feedback. Improve clarity and actionability."
        )
    else:
        # Fallback: just return original analysis
        return {"analysis": state["analysis"]}

    llm = get_llm().with_structured_output(PRAnalysis)
    with console.status("[dim]LLM refining review...[/dim]"):
        refined: PRAnalysis = await llm.ainvoke([
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ])
    console.print(f"  [green]✓[/green] refined confidence={refined.confidence:.0%}")

    await audit(state, AuditEntry(
        agent_id=AGENT_ID,
        action="synthesize",
        confidence=refined.confidence,
        risk_level=risk_level_for(refined.confidence),
        reviewer_id=None,
        decision="pending",
        reason=refined.confidence_reasoning,
        execution_time_ms=int((time.monotonic() - t0) * 1000),
    ))
    return {"analysis": refined}


def build_graph(checkpointer):
    g = StateGraph(ReviewState)
    for name, fn in [
        ("fetch_pr", node_fetch_pr), ("analyze", node_analyze), ("route", node_route),
        ("auto_approve", node_auto_approve), ("human_approval", node_human_approval),
        ("commit", node_commit), ("escalate", node_escalate), ("synthesize", node_synthesize),
    ]:
        g.add_node(name, fn)

    g.add_edge(START, "fetch_pr")
    g.add_edge("fetch_pr", "analyze")
    g.add_edge("analyze", "route")
    g.add_conditional_edges(
        "route", lambda s: s["decision"],
        {"auto_approve": "auto_approve", "human_approval": "human_approval", "escalate": "escalate"},
    )
    g.add_edge("auto_approve", END)

    # human_approval → conditional: approve→commit, reject→END, edit→synthesize
    def route_after_approval(state: ReviewState) -> str:
        choice = state.get("human_choice")
        if choice == "approve":
            return "commit"
        elif choice == "edit":
            return "synthesize"
        else:  # reject
            return "end"

    g.add_conditional_edges("human_approval", route_after_approval, {
        "commit": "commit",
        "synthesize": "synthesize",
        "end": END,
    })

    g.add_edge("commit", END)
    g.add_edge("escalate", "synthesize")
    g.add_edge("synthesize", "commit")
    return g.compile(checkpointer=checkpointer)


def handle_interrupt(payload: dict) -> dict:
    kind = payload["kind"]
    if kind == "approval_request":
        console.print(Panel.fit(
            payload["summary"],
            title=f"conf={payload['confidence']:.0%}",
            border_style="green",
        ))
        choice = console.input("approve/reject/edit? ").strip().lower()
        return {"choice": choice, "feedback": console.input("Feedback: ").strip()}

    # escalation
    console.print(Panel.fit(
        payload["summary"],
        title=f"Escalation conf={payload['confidence']:.0%}",
        border_style="yellow",
    ))
    if payload.get("risk_factors"):
        console.print(f"  [red]Risk factors:[/red] {', '.join(payload['risk_factors'])}")
    return {q: console.input(f"Q: {q}\nA: ").strip() for q in payload["questions"]}


async def run(pr_url: str, thread_id: str | None) -> None:
    thread_id = thread_id or str(uuid.uuid4())
    console.rule("[bold]Exercise 4 — SQLite audit trail[/bold]")
    console.print(f"[dim]PR: {pr_url}[/dim]")
    console.print(f"[dim]thread_id = {thread_id}[/dim]\n")

    async with AsyncSqliteSaver.from_conn_string(db_path()) as cp:
        await cp.setup()
        app = build_graph(cp)
        cfg = {"configurable": {"thread_id": thread_id}}

        result = await app.ainvoke({"pr_url": pr_url, "thread_id": thread_id}, cfg)
        while "__interrupt__" in result:
            payload = result["__interrupt__"][0].value
            result = await app.ainvoke(Command(resume=handle_interrupt(payload)), cfg)

        console.rule("Final")
        console.print(f"final_action = {result.get('final_action')}")
        console.print(
            f"\n[dim]Replay:[/dim] uv run python -m audit.replay --thread {thread_id}"
        )


def main() -> None:
    load_dotenv()
    p = argparse.ArgumentParser()
    p.add_argument("--pr", required=True)
    p.add_argument("--thread", help="Resume an existing thread")
    args = p.parse_args()
    asyncio.run(run(args.pr, args.thread))


if __name__ == "__main__":
    main()
