# trajectory-to-tbench

Turn real local AI coding-agent trajectories (Claude Code / Codex JSONL logs) into verified **Terminal-Bench** benchmark tasks — end-to-end from trajectory mining and slicing to Dockerized task environments, Oracle solutions, mutation-tested Verifiers, and blind clean-context evaluation.

Inspired by James Zhu's guide ([X post](https://x.com/jameszhu1102/status/2126350662892138733)): *1. Mine (找) → 2. Slice (切) → 3. Build Environment (造環境) → 4. Run & Refine via Trajectory Inspection (跑)*.

## Repository Structure

- `scripts/mine_trajectories.py` — **Step 1 (Mine)**: Scans local agent JSONL logs for multi-turn rework trajectories in CLI/code/DB domains where all clues existed prior to the mistake.
- `scripts/slice_extractor.py` — **Step 2 (Slice)**: Extracts and sanitizes the failure-to-fix segment from a candidate session.
- `tasks/etl-settlement-watchdog/` — **Step 3 (Environment + Oracle + Verifier)**: Official Terminal-Bench format task (`task.yaml`, `Dockerfile`, `docker-compose.yaml`, `environment/`, `solution.sh`, `run-tests.sh`, `tests/test_outputs.py`).
- `scripts/run_local_eval.py` — **Step 4 (Evaluate)**: Provisions isolated sandboxes, runs Oracle verification (`11/11` pytest assertions), and runs 6 mutation negative checks (`6/6` caught).
- `scripts/analyze_solver_trajectory.py` — **Step 4 (Inspect)**: Parses solver trajectories to measure steps, latency, token usage, and sandbox isolation.
- `benchmarks/` — Clean-context benchmark evaluation summary (`eval_summary.json`) and solver outputs across iterative prompt refinements (`v1` → `v2` → `v3`).
- `skill/trajectory-to-tbench/SKILL.md` — Reusable Agent Skill definition (`trajectory-to-tbench`).
- `report/` — Full execution walkthrough report (Markdown + responsive HTML).

## Quick Start

```bash
# 1. Verify the included Terminal-Bench task with the Oracle solution (11/11 tests)
python3 scripts/run_local_eval.py --mode oracle

# 2. Run 6 mutation negative checks to verify zero false positives in the Verifier
python3 scripts/run_local_eval.py --mode mutations

# 3. Mine your own local trajectories for new Terminal-Bench candidates
python3 scripts/mine_trajectories.py --days 30 --max-files 1000 --top 10 --out /tmp/candidates.json
```
