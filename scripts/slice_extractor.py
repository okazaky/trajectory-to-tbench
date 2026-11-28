#!/usr/bin/env python3
"""Extract and summarize a trajectory slice for Step 2 ('切') of Terminal-Bench task creation."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any


def mask_sensitive(text: str) -> str:
    masked = re.sub(r"(?<![A-Za-z0-9])B0[A-Z0-9]{8}(?![A-Za-z0-9])", "B0XXXXXXXX", text, flags=re.IGNORECASE)
    masked = re.sub(r"\bPROD-[A-Z0-9]{6,}\b", "PROD-XXXXXX", masked)
    masked = re.sub(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", "10.0.0.X", masked)
    masked = re.sub(r"secret-key=[^\s&\"']+", "secret-key=***", masked)
    return masked


def summarize_record(line_no: int, rec: dict[str, Any]) -> dict[str, Any] | None:
    rtype = rec.get("type")
    if rtype not in ("user", "assistant") or rec.get("isSidechain"):
        return None
    msg = rec.get("message", {})
    content = msg.get("content", [])
    if not isinstance(content, list):
        return None
    if rtype == "user":
        if any(isinstance(c, dict) and c.get("type") == "tool_result" for c in content):
            return None
        texts = [
            str(c.get("text", "")).strip()
            for c in content
            if isinstance(c, dict) and c.get("type") == "text"
        ]
        joined = "\n".join(t for t in texts if t and not t.startswith("<task-notification>"))
        if not joined:
            return None
        return {
            "line": line_no,
            "role": "user",
            "timestamp": rec.get("timestamp"),
            "text": mask_sensitive(joined)[:300],
        }
    tools = [str(c.get("name")) for c in content if isinstance(c, dict) and c.get("type") == "tool_use"]
    texts = [str(c.get("text", "")).strip() for c in content if isinstance(c, dict) and c.get("type") == "text"]
    if not tools and not any(texts):
        return None
    return {
        "line": line_no,
        "role": "assistant",
        "timestamp": rec.get("timestamp"),
        "model": msg.get("model"),
        "tools": tools,
        "text_preview": mask_sensitive(" ".join(t for t in texts if t))[:240],
    }


def extract_slice(path: str, start_line: int, end_line: int) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    tool_counts: dict[str, int] = {}
    with open(path, encoding="utf-8", errors="replace") as handle:
        for idx, raw in enumerate(handle):
            if idx < start_line or idx > end_line:
                continue
            raw = raw.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                continue
            item = summarize_record(idx, rec)
            if item is None:
                continue
            for tname in item.get("tools", []):
                tool_counts[tname] = tool_counts.get(tname, 0) + 1
            events.append(item)
    return {
        "source_session_id": Path(path).stem,
        "slice_start_line": start_line,
        "slice_end_line": end_line,
        "extracted_events": len(events),
        "tool_counts_in_slice": tool_counts,
        "key_events": [e for e in events if e["role"] == "user" or e.get("text_preview")][:30],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True)
    parser.add_argument("--start", type=int, required=True)
    parser.add_argument("--end", type=int, required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    try:
        result = extract_slice(args.input, args.start, args.end)
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"extracted {result['extracted_events']} events, tools={result['tool_counts_in_slice']}")
        return 0
    except Exception as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
