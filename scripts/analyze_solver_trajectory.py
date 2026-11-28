#!/usr/bin/env python3
"""Analyze a clean-context solver's transcript.jsonl for Step 4 ('跑' & trajectory inspection)."""

from __future__ import annotations

import argparse
import collections
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any


def parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def analyze_transcript(path: Path, allowed_prefix: str) -> dict[str, Any]:
    steps: list[dict[str, Any]] = []
    with path.open(encoding="utf-8", errors="replace") as handle:
        for raw in handle:
            raw = raw.strip()
            if not raw:
                continue
            try:
                steps.append(json.loads(raw))
            except json.JSONDecodeError:
                continue

    planner_steps = [s for s in steps if s.get("type") == "PLANNER_RESPONSE"]
    timestamps = [parse_iso(s.get("created_at")) for s in steps]
    valid_ts = [t for t in timestamps if t is not None]
    duration_sec = round((max(valid_ts) - min(valid_ts)).total_seconds(), 1) if len(valid_ts) >= 2 else 0.0

    tool_counts: collections.Counter[str] = collections.Counter()
    outside_paths: list[str] = []
    step_breakdown: list[dict[str, Any]] = []

    for ps in planner_steps:
        calls = ps.get("tool_calls") or []
        names: list[str] = []
        for c in calls:
            tname = str(c.get("name") or c.get("tool_name") or "unknown")
            tool_counts[tname] += 1
            names.append(tname)
            args = c.get("arguments") or c.get("args") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = {}
            if isinstance(args, dict):
                p = str(args.get("Path") or "").strip('"')
                if p and not (p.startswith(allowed_prefix) or p.startswith("/tmp") or p.startswith("/private/tmp")):
                    outside_paths.append(p)
        thinking = str(ps.get("thinking") or "")
        step_breakdown.append({
            "step_index": ps.get("step_index"),
            "created_at": ps.get("created_at"),
            "input_tokens": ps.get("input_tokens", 0),
            "output_tokens": ps.get("output_tokens", 0),
            "thinking_chars": len(thinking),
            "thinking_preview": " ".join(thinking.splitlines())[:220],
            "tools": names,
        })

    total_out_tok = sum(int(ps.get("output_tokens") or 0) for ps in planner_steps)
    total_in_tok = sum(int(ps.get("input_tokens") or 0) for ps in planner_steps)
    return {
        "transcript_path": str(path),
        "total_logged_events": len(steps),
        "planner_turns": len(planner_steps),
        "wall_clock_sec": duration_sec,
        "total_input_tokens": total_in_tok,
        "total_output_tokens": total_out_tok,
        "tool_counts": dict(tool_counts),
        "total_tool_calls": sum(tool_counts.values()),
        "sandbox_violations": outside_paths,
        "step_breakdown": step_breakdown,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--transcript", required=True)
    parser.add_argument("--allowed-prefix", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    try:
        report = analyze_transcript(Path(args.transcript), args.allowed_prefix)
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({k: v for k, v in report.items() if k != "step_breakdown"}, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
