#!/usr/bin/env python3
"""Mine local Claude Code JSONL trajectories for Terminal-Bench task candidates.

Implements Step 1 ("找") of James Zhu's Terminal-Bench guide:
1. User pointed out unsatisfactory/broken output + agent reworked files/commands.
2. Multi-turn interaction with long-horizon tool-use trajectory.
3. CLI/code/data domain where failure clues exist in workspace (not subjective taste).
4. Clear inputs, deliverables, and machine-verifiable outputs.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REWORK_PATTERN = re.compile(
    r"(抜け|漏れ|やり直|なおして|直して|動いてない|動かない|壊れ|おかしい|直ってない|"
    r"違う|エラー|バグ|失敗|ずれて|ズレて|二重|消えて|反映され|空っぽ|ゼロにな|"
    r"落ちて|固まっ|ロック|合ってない|計算が|重複|文字化け|見切れ|クラッシュ|"
    r"ダメ|なんで|まだ直|broken|deadlock|mismatch)",
    re.IGNORECASE,
)

CLI_FILE_EXT_PATTERN = re.compile(
    r"\.(py|ts|tsx|js|mjs|sh|sql|json|yaml|yml|toml|sqlite|db|csv)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class TurnSummary:
    index: int
    role: str
    text: str
    tool_names: tuple[str, ...]
    touched_files: tuple[str, ...]


@dataclass(frozen=True)
class CandidateSession:
    path: str
    project: str
    mtime_iso: str
    user_turns: int
    assistant_turns: int
    total_tool_calls: int
    edit_write_calls: int
    rework_turn_indices: tuple[int, ...]
    post_rework_edits: int
    touched_code_files: tuple[str, ...]
    rework_snippets: tuple[str, ...]
    score: float


NOISE_PREFIXES = (
    "<local-command",
    "<command-name>",
    "<task-notification>",
    "<system-reminder>",
    "This session is being continued",
)


def clean_human_text(raw: str) -> str:
    stripped = re.sub(r"<system-reminder>.*?</system-reminder>", "", raw, flags=re.DOTALL).strip()
    if not stripped or stripped.startswith(NOISE_PREFIXES):
        return ""
    return stripped


def extract_user_text(msg: dict[str, Any]) -> str:
    content = msg.get("content", "")
    if isinstance(content, str):
        return clean_human_text(content)
    if not isinstance(content, list):
        return ""
    if any(isinstance(i, dict) and i.get("type") == "tool_result" for i in content):
        return ""
    parts: list[str] = []
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text":
            cleaned = clean_human_text(str(item.get("text", "")))
            if cleaned:
                parts.append(cleaned)
    return "\n".join(parts).strip()


def extract_assistant_tools(msg: dict[str, Any]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    content = msg.get("content", [])
    if not isinstance(content, list):
        return (), ()
    tools: list[str] = []
    files: list[str] = []
    for item in content:
        if not isinstance(item, dict) or item.get("type") != "tool_use":
            continue
        name = str(item.get("name", ""))
        tools.append(name)
        inp = item.get("input", {})
        if isinstance(inp, dict):
            fp = str(inp.get("file_path") or inp.get("path") or "")
            if fp and CLI_FILE_EXT_PATTERN.search(fp):
                files.append(fp)
    return tuple(tools), tuple(files)


def parse_turns(filepath: str) -> tuple[TurnSummary, ...]:
    turns: list[TurnSummary] = []
    idx = 0
    with open(filepath, encoding="utf-8", errors="replace") as handle:
        for raw in handle:
            raw = raw.strip()
            if not raw:
                continue
            try:
                record = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if record.get("isSidechain"):
                continue
            rtype = record.get("type")
            msg = record.get("message")
            if not isinstance(msg, dict):
                continue
            if rtype == "user":
                text = extract_user_text(msg)
                if text and not text.startswith("<local-command") and len(text) < 2000:
                    turns.append(TurnSummary(idx, "user", text, (), ()))
                    idx += 1
            elif rtype == "assistant":
                tools, files = extract_assistant_tools(msg)
                if tools:
                    turns.append(TurnSummary(idx, "assistant", "", tools, files))
                    idx += 1
    return tuple(turns)


def score_session(filepath: str, mtime: float) -> CandidateSession | None:
    turns = parse_turns(filepath)
    user_turns = [t for t in turns if t.role == "user"]
    asst_turns = [t for t in turns if t.role == "assistant"]
    if len(user_turns) < 3 or len(asst_turns) < 10:
        return None

    total_tools = sum(len(t.tool_names) for t in asst_turns)
    edit_tools = {"Edit", "Write", "MultiEdit"}
    edit_calls = sum(sum(1 for n in t.tool_names if n in edit_tools) for t in asst_turns)
    if total_tools < 20 or edit_calls < 3:
        return None

    rework_indices: list[int] = []
    snippets: list[str] = []
    for ut in user_turns[1:]:
        if REWORK_PATTERN.search(ut.text):
            rework_indices.append(ut.index)
            clean = " ".join(ut.text.splitlines())[:160]
            snippets.append(f"[turn {ut.index}] {clean}")

    if not rework_indices:
        return None

    first_rework = rework_indices[0]
    post_edits = sum(
        sum(1 for n in t.tool_names if n in edit_tools)
        for t in asst_turns
        if t.index > first_rework
    )
    if post_edits < 2:
        return None

    unique_files = tuple(dict.fromkeys(f for t in asst_turns for f in t.touched_files))
    if not unique_files:
        return None

    score = (
        min(len(rework_indices), 5) * 12.0
        + min(post_edits, 20) * 2.5
        + min(total_tools, 120) * 0.35
        + min(len(unique_files), 15) * 2.0
    )
    project = Path(filepath).parent.name
    mtime_iso = time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime))
    return CandidateSession(
        path=filepath,
        project=project,
        mtime_iso=mtime_iso,
        user_turns=len(user_turns),
        assistant_turns=len(asst_turns),
        total_tool_calls=total_tools,
        edit_write_calls=edit_calls,
        rework_turn_indices=tuple(rework_indices),
        post_rework_edits=post_edits,
        touched_code_files=unique_files[:8],
        rework_snippets=tuple(snippets[:4]),
        score=round(score, 2),
    )


def discover_files(root: str, days: int, max_files: int) -> list[tuple[str, float]]:
    cutoff = time.time() - days * 86400
    pattern = os.path.join(os.path.expanduser(root), "*", "*.jsonl")
    matched: list[tuple[str, float]] = []
    for path in glob.glob(pattern):
        if "-private-tmp-anqua-" in path:
            continue
        try:
            st = os.stat(path)
        except OSError:
            continue
        if st.st_mtime < cutoff or st.st_size < 50_000 or st.st_size > 40_000_000:
            continue
        matched.append((path, st.st_mtime))
    matched.sort(key=lambda item: item[1], reverse=True)
    return matched[:max_files]


def main() -> int:
    parser = argparse.ArgumentParser(description="Mine trajectories for Terminal-Bench tasks.")
    parser.add_argument("--root", default="~/.claude/projects")
    parser.add_argument("--days", type=int, default=90)
    parser.add_argument("--max-files", type=int, default=600)
    parser.add_argument("--top", type=int, default=25)
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    try:
        files = discover_files(args.root, args.days, args.max_files)
        candidates: list[CandidateSession] = []
        for path, mtime in files:
            cand = score_session(path, mtime)
            if cand is not None:
                candidates.append(cand)
        candidates.sort(key=lambda c: c.score, reverse=True)
        top_items = [c.__dict__ for c in candidates[: args.top]]
        payload = {
            "scanned_files": len(files),
            "matched_candidates": len(candidates),
            "top_candidates": top_items,
        }
        if args.out:
            Path(args.out).parent.mkdir(parents=True, exist_ok=True)
            Path(args.out).write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        return 0
    except Exception as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
