"""Pool per-condition trial files into one comparison table (Table 1).

Conditions are never pooled with each other: each JSONL file must contain a
single agent condition, and the comparison keeps them as separate rows.
"""

from __future__ import annotations

import csv
from io import StringIO
from pathlib import Path

from shopping_agent.contracts import TrialResult
from shopping_agent.eval.report import read_records, summarize

CONDITION_LABELS = {
    "rules": "Deterministic rules",
    "single_prompt": "Single-prompt LLM (offline surrogate)",
    "react": "Vanilla ReAct (offline surrogate)",
    "no_verifier": "Proposed agent (offline, no verifier)",
    "full": "Proposed agent (offline, with verification gate)",
    "claude": "Claude (live, full agent)",
    "snippets_only": "Claude (live, snippets only)",
}

COLUMNS = (
    ("label", "Condition"),
    ("success", "Successful / trials"),
    ("success_rate", "Success rate"),
    ("product_constraint_satisfaction", "Hard constraints met"),
    ("median_tool_calls", "Median calls"),
    ("median_duration_seconds", "Median seconds"),
    ("p95_duration_seconds", "p95 seconds"),
    ("evidence_trials", "Trials with claim evidence"),
    ("prose_claim_contradiction_rate", "Prose claim contradiction rate"),
    ("verification_calls", "Verification calls"),
)


def load_conditions(paths: dict[str, Path]) -> dict[str, list[TrialResult]]:
    loaded: dict[str, list[TrialResult]] = {}
    for condition, path in paths.items():
        records = read_records(path)
        if not records:
            raise ValueError(f"{path}: no trial records")
        found = {record.agent_name for record in records}
        if found != {condition}:
            raise ValueError(
                f"{path}: expected only {condition!r} trials, found {sorted(found)}; "
                "do not pool conditions"
            )
        loaded[condition] = records
    return loaded


def comparison(paths: dict[str, Path], *, protocol_note: str | None = None) -> dict:
    """Build a comparison-ready summary from per-condition JSONL files."""
    return compare_records(load_conditions(paths), protocol_note=protocol_note)


def compare_records(loaded: dict[str, list[TrialResult]], *, protocol_note: str | None = None) -> dict:
    """Build the same comparison directly from completed runs."""
    rows = {}
    for condition, records in loaded.items():
        report = summarize(records)
        overall = report["overall"]
        identity = report["identity"]
        rows[condition] = {
            "condition": condition,
            "label": CONDITION_LABELS.get(condition, condition),
            "agent_name": identity["agent_name"],
            "model_id": identity["model_id"],
            "prompt_id": identity["prompt_id"],
            "agent_surface": identity["agent_surface"],
            "trials": overall["trials"],
            "successful": overall["successful"],
            "success_rate": overall["success_rate"],
            "product_constraint_satisfaction": overall["product_constraint_satisfaction"],
            "median_tool_calls": overall["median_tool_calls"],
            "median_duration_seconds": overall["median_duration_seconds"],
            "p95_duration_seconds": overall["p95_duration_seconds"],
            "evidence_trials": sum(bool(record.evidence) for record in records),
            "tool_calls_by_purpose": overall["tool_calls_by_purpose"],
            "unsupported_claim_rate": overall["unsupported_claim_rate"],
            "prose_claim_contradiction_rate": overall["prose_claim_contradiction_rate"],
            "failure_categories": overall["failure_categories"],
            "termination_reasons": overall["termination_reasons"],
        }

    first = next(iter(loaded.values()))
    sample = first[0].run_metadata
    seeds = sorted({record.run_metadata.get("seed") for record in first if record.run_metadata.get("seed") is not None})
    tasks = sorted({record.task_id for record in first})
    return {
        "conditions": rows,
        "protocol": {
            "tasks": tasks,
            "task_count": len(tasks),
            "seeds": seeds,
            "trials_per_condition": len(first),
            "max_tool_calls": sample.get("max_tool_calls"),
            "timeout_seconds": sample.get("timeout_seconds"),
            "source_sha256": sample.get("source_sha256"),
            "git_commit": sample.get("git_commit"),
            "agent_surface": sample.get("agent_surface"),
            "note": protocol_note,
        },
    }


def _rate(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def _seconds(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.4f}"


def markdown_table(result: dict) -> str:
    lines = [
        "| " + " | ".join(title for _, title in COLUMNS) + " |",
        "|---|" + "---:|" * (len(COLUMNS) - 1),
    ]
    for row in result["conditions"].values():
        lines.append(
            f"| {row['label']} | {row['successful']}/{row['trials']} | {_rate(row['success_rate'])} | "
            f"{_rate(row['product_constraint_satisfaction'])} | "
            f"{row['median_tool_calls']} | {_seconds(row['median_duration_seconds'])} | "
            f"{_seconds(row['p95_duration_seconds'])} | {row['evidence_trials']}/{row['trials']} | "
            f"{_rate(row['prose_claim_contradiction_rate'])} | "
            f"{row['tool_calls_by_purpose'].get('verification', 0)} |"
        )
    return "\n".join(lines)


def csv_text(result: dict) -> str:
    output = StringIO()
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(header for _, header in COLUMNS)
    for row in result["conditions"].values():
        values = {
            "label": row["label"],
            "success": f"{row['successful']}/{row['trials']}",
            "success_rate": _rate(row["success_rate"]),
            "product_constraint_satisfaction": _rate(row["product_constraint_satisfaction"]),
            "median_tool_calls": row["median_tool_calls"],
            "median_duration_seconds": row["median_duration_seconds"],
            "p95_duration_seconds": row["p95_duration_seconds"],
            "evidence_trials": f"{row['evidence_trials']}/{row['trials']}",
            "prose_claim_contradiction_rate": _rate(row["prose_claim_contradiction_rate"]),
            "verification_calls": row["tool_calls_by_purpose"].get("verification", 0),
        }
        writer.writerow(values[key] for key, _ in COLUMNS)
    return output.getvalue()


def protocol_lines(result: dict) -> list[str]:
    protocol = result["protocol"]
    lines = [
        f"- Tasks: {protocol['task_count']} ({protocol['agent_surface']} input)",
        f"- Seeds: {', '.join(str(seed) for seed in protocol['seeds'])} "
        f"({len(protocol['seeds'])} per task)",
        f"- Trials per condition: {protocol['trials_per_condition']}",
        f"- Limits: {protocol['max_tool_calls']} tool calls, {protocol['timeout_seconds']} seconds per trial",
        f"- Source SHA-256: `{protocol['source_sha256']}`",
    ]
    if protocol.get("note"):
        lines.append(f"- Note: {protocol['note']}")
    return lines
