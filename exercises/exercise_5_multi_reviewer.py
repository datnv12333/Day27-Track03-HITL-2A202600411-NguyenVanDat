"""Multi-reviewer fan-out — escalate same PR to multiple reviewers in parallel.

Usage:
    uv run python exercises/exercise_5_multi_reviewer.py --pr <url> --reviewers alice,bob
"""

from __future__ import annotations

import argparse
import asyncio
import os
import uuid

from dotenv import load_dotenv
from langchain_openai import ChatOpenAI
from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from common.github import fetch_pr
from common.llm import get_llm
from common.schemas import PRAnalysis, ReviewState, risk_level_for


console = Console()


def node_fetch_pr(state: ReviewState) -> dict:
    console.print("[cyan]→ fetch_pr[/cyan]")
    pr = fetch_pr(state["pr_url"])
    console.print(f"  [green]✓[/green] {len(pr.files_changed)} files")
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
        {"role": "system", "content": "You are a senior code reviewer."},
        {"role": "user", "content": f"Title: {state['pr_title']}\n\nDiff:\n{state['pr_diff']}"},
    ])
    console.print(f"  [green]✓[/green] confidence={a.confidence:.0%}")
    return {"analysis": a}


def node_route(state: ReviewState) -> dict:
    console.print("[cyan]→ route[/cyan]")
    c = state["analysis"].confidence
    ESCALATE_THRESHOLD = 0.58
    if c < ESCALATE_THRESHOLD:
        decision = "escalate"
        console.print(f"  [yellow]·[/yellow] escalating to {len(state.get('reviewers', []))} reviewers")
        return {"decision": decision}
    console.print(f"  [green]✓[/green] confidence OK (={c:.0%})")
    return {"decision": "pass"}


def send_escalate(reviewer_name: str) -> dict:
    """Create a Send task for one reviewer."""
    def node_escalate_for_reviewer(state: ReviewState) -> dict:
        console.print(f"[cyan]→ escalate@{reviewer_name}[/cyan]")

        # Simulate reviewer analysis (in real impl, call external API)
        llm = ChatOpenAI(
            model="openai/gpt-4o-mini",
            base_url=os.environ.get("LLM_BASE_URL", "https://openrouter.ai/api/v1"),
            api_key=os.environ.get("OPENAI_API_KEY"),
            temperature=0.1,
        )
        analyzer = llm.with_structured_output(PRAnalysis)

        # Ask reviewer to analyze with their perspective
        prompt = f"""You are {reviewer_name}, a code reviewer with expertise in security.
Review this PR and provide your assessment.

PR Title: {state['pr_title']}

Diff:
{state['pr_diff']}

Provide:
1. Your confidence in the code quality (0.0-1.0)
2. Security concerns
3. Recommendations"""

        analysis: PRAnalysis = analyzer.invoke([{"role": "user", "content": prompt}])
        console.print(f"  [green]✓[/green] {reviewer_name}: conf={analysis.confidence:.0%}")

        return {
            "reviewer_name": reviewer_name,
            "reviewer_analysis": analysis,
            "reviewer_confidence": analysis.confidence,
        }

    return node_escalate_for_reviewer


def node_aggregate_reviews(state: ReviewState) -> dict:
    """Aggregate all reviewer responses and produce final recommendation."""
    console.print("[cyan]→ aggregate[/cyan]")

    reviews = state.get("escalate_responses", [])
    if not reviews:
        console.print("  [red]✗[/red] No reviews received")
        return {"final_recommendation": "reject", "reason": "No reviews"}

    # Calculate consensus
    confidences = [r["reviewer_confidence"] for r in reviews]
    avg_confidence = sum(confidences) / len(confidences)
    min_confidence = min(confidences)
    max_confidence = max(confidences)

    console.print(f"  [dim]Reviews: {len(reviews)}, Avg conf: {avg_confidence:.0%}[/dim]")
    console.print(f"  [dim]Range: {min_confidence:.0%} - {max_confidence:.0%}[/dim]")

    # Check for disagreement
    consensus_threshold = 0.2  # Max 20% disagreement
    disagreement = max_confidence - min_confidence

    all_concerns = []
    for r in reviews:
        if r["reviewer_analysis"].risk_factors:
            all_concerns.extend(r["reviewer_analysis"].risk_factors)

    if disagreement > consensus_threshold:
        console.print(f"  [yellow]·[/yellow] High disagreement ({disagreement:.0%})")
        recommendation = "needs_discussion"
    elif avg_confidence >= 0.7 and not all_concerns:
        recommendation = "approve"
    elif avg_confidence >= 0.5:
        recommendation = "approve_with_comments"
    else:
        recommendation = "reject"

    # Aggregate findings
    all_comments = []
    for r in reviews:
        all_comments.extend(r["reviewer_analysis"].comments)

    return {
        "final_recommendation": recommendation,
        "average_confidence": avg_confidence,
        "disagreement": disagreement,
        "review_count": len(reviews),
        "all_concerns": list(set(all_concerns)),
        "all_comments": all_comments,
        "reviews": reviews,
    }


def node_approve(state: ReviewState) -> dict:
    console.print("[cyan]→ approve[/cyan]")
    return {"final_action": "approved"}


def node_reject(state: ReviewState) -> dict:
    console.print("[cyan]→ reject[/cyan]")
    return {"final_action": "rejected"}


def node_discuss(state: ReviewState) -> dict:
    console.print("[cyan]→ discuss[/cyan]")
    console.print("[yellow]·[/yellow] Consensus needed — reviewers should discuss")
    return {"final_action": "discussion_required"}


def build_multi_reviewer_graph(reviewers: list[str]):
    """Build graph with fan-out to multiple reviewers."""
    g = StateGraph(ReviewState)

    # Add main nodes
    g.add_node("fetch_pr", node_fetch_pr)
    g.add_node("analyze", node_analyze)
    g.add_node("route", node_route)
    g.add_node("aggregate", node_aggregate_reviews)
    g.add_node("approve", node_approve)
    g.add_node("reject", node_reject)
    g.add_node("discuss", node_discuss)

    # Add reviewer nodes dynamically
    for reviewer in reviewers:
        reviewer_node = f"escalate_{reviewer}"
        g.add_node(reviewer_node, send_escalate(reviewer))

    # Wire edges
    g.add_edge(START, "fetch_pr")
    g.add_edge("fetch_pr", "analyze")
    g.add_edge("analyze", "route")

    # Conditional routing from route
    def route_decision(state: ReviewState) -> str:
        if state["decision"] == "escalate":
            return "fanout"
        return "pass"

    g.add_conditional_edges("route", route_decision, {
        "fanout": "aggregate",  # Multi-reviewer fan-out path
        "pass": "approve",      # High confidence, auto approve
    })

    # From aggregate to final decision
    def final_decision(state: ReviewState) -> str:
        rec = state.get("final_recommendation", "reject")
        return rec

    g.add_conditional_edges("aggregate", final_decision, {
        "approve": "approve",
        "approve_with_comments": "approve",
        "reject": "reject",
        "needs_discussion": "discuss",
    })

    g.add_edge("approve", END)
    g.add_edge("reject", END)
    g.add_edge("discuss", END)

    return g.compile(checkpointer=None)


async def run_multi_reviewer(pr_url: str, reviewers: list[str]) -> None:
    """Run multi-reviewer analysis."""
    thread_id = str(uuid.uuid4())
    console.rule(f"[bold]Multi-Reviewer Analysis[/bold]")
    console.print(f"PR: {pr_url}")
    console.print(f"Reviewers: {', '.join(reviewers)}")
    console.print(f"Thread: {thread_id}\n")

    graph = build_multi_reviewer_graph(reviewers)

    # Prepare initial state with reviewers list
    initial_state = {
        "pr_url": pr_url,
        "thread_id": thread_id,
        "reviewers": reviewers,
    }

    # Invoke with parallel sends to reviewers
    # In a real implementation, this would be:
    # result = await graph.ainvoke(initial_state, config={
    #     "recursion_limit": 100,
    # })

    # For demo, run single-threaded
    result = graph.invoke(initial_state)

    console.rule("[bold]Result[/bold]")
    console.print(f"Recommendation: {result.get('final_recommendation', 'N/A')}")
    console.print(f"Final action: {result.get('final_action', 'N/A')}")
    console.print(f"Review count: {result.get('review_count', 0)}")

    if result.get("average_confidence"):
        console.print(f"Average confidence: {result['average_confidence']:.0%}")

    if result.get("disagreement", 0) > 0.2:
        console.print("[yellow]⚠ High disagreement among reviewers[/yellow]")

    if result.get("all_concerns"):
        console.print("\n[red]Concerns:[/red]")
        for concern in result["all_concerns"]:
            console.print(f"  • {concern}")


def parse_reviewers(reviewers_str: str) -> list[str]:
    """Parse comma-separated reviewer list."""
    return [r.strip() for r in reviewers_str.split(",") if r.strip()]


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Multi-reviewer PR analysis")
    parser.add_argument("--pr", required=True, help="PR URL to review")
    parser.add_argument("--reviewers", required=True, help="Comma-separated list of reviewer names")
    args = parser.parse_args()

    reviewers = parse_reviewers(args.reviewers)
    if not reviewers:
        console.print("[red]No reviewers specified[/red]")
        return

    asyncio.run(run_multi_reviewer(args.pr, reviewers))


if __name__ == "__main__":
    main()