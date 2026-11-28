---
name: trajectory-to-tbench
description: ローカルのClaude Code / Codex実行軌跡（JSONL）からTerminal-Bench規格のベンチマーク問題（task.yaml + Dockerfile + Oracle + Verifier）を発掘・切り出し・環境化・ブラインド検証するスキル。「軌跡からベンチ作って」「ベンチマーク問題化して」「terminal-bench化して」「trajectory-to-tbench」で発動。
---

# Trajectory-to-Terminal-Bench スキル

James Zhu「大bench時代生存指南」の4段階フロー（找 → 切 → 造環境 → 跑＋Verifier/Oracle洗練）を、ローカルの実行軌跡に対して決定論的に回す手順。

## 発動ワード・呼び出し方

- 自然文トリガー: 「軌跡からベンチ作って」「ベンチマーク問題化して」「terminal-bench化して」「最近の失敗からベンチ問題作って」
- スラッシュ指定（Claude Code / Codex）: `/trajectory-to-tbench`（または `$trajectory-to-tbench`）

## 4段階ワークフロー

### Step 1: 找（軌跡マイニング）
同梱の `scripts/mine_trajectories.py` で `~/.claude/projects/*/*.jsonl` を走査し、以下の4条件をすべて満たすセッションだけを抽出する。
1. **手戻りの実在**: ユーザーが成果物の欠陥・抜け・不整合を指摘し、その後に複数回のコード編集（`post_rework_edits >= 2`）で結果が変化した。
2. **長程の実行軌跡**: 複数ターンの対話と20回以上のツール呼び出しがある。
3. **後出しジャンケンでない難所**: 主観的な好み（色・声・文体）や後出し仕様追加ではなく、**失敗前の時点で既にコード・設定・DB内に手掛かりが揃っていた具体的判断ミス**である。
4. **機械検証可能性**: 明確な入力・成果物・`pytest` で1/0または連続スコア判定できる合否基準がある。

```bash
python3 ~/.claude/skills/trajectory-to-tbench/scripts/mine_trajectories.py --days 30 --max-files 2000 --top 10 --out /tmp/mined_candidates.json
```

### Step 2: 切（核心区間の切り出しと匿名化）
`scripts/slice_extractor.py` で該当 JSONL の核心区間（判断ミス直前〜修復完了）を抽出する。
- 複数の独立難点を機械的に詰め込まず、単体で自然な業務単位に切る。
- **匿名化必須**: 実在の固有名詞・本名・商品ID・APIキー・独自商材名・本番URLはすべて合成データ（例: `Acme Retail`, `SKU-101`）へ置換し、**バグと制約の構造だけ**を100%保持する。

```bash
python3 ~/.claude/skills/trajectory-to-tbench/scripts/slice_extractor.py --input <SESSION_JSONL> --start <START_LINE> --end <END_LINE> --out /tmp/sliced_segment.json
```

### Step 3: 造環境（Terminal-Bench 公式ディレクトリ構成）
各タスクを以下の構成でパッケージ化する（参考実装: `tasks/etl-settlement-watchdog`）。
- `task.yaml`: CLI/関数インターフェースと入出力契約は曖昧さゼロで明記し、**業務判断の罠（過度提示）は書かない**。
- `Dockerfile` / `docker-compose.yaml`: 初期状態生成スクリプト（`seed_broken_db.py` 等）はイメージビルド時に実行した直後に `rm -f` で削除し、解答エージェントに種明かしコメントを見せない。
- `solution.sh`: 満点参考解（Oracle）。
- `run-tests.sh` + `tests/test_outputs.py`: 初期DBの修復結果だけでなく、**未知の合成テストケース**と**ミューテーション検査（わざと壊した実装が確実にFAILすること）**の両方を検証し、ハードコード（チート）と誤殺（偽陰性）を防ぐ。

### Step 4: 跑（クリーンコンテキスト実行と軌跡分析）
1. Oracle検証＋ミューテーション検査を通す。
2. 事前文脈ゼロの新規エージェント（`codex exec --sandbox workspace-write --ephemeral --ignore-user-config --ignore-rules --json` 等）に隔離サンドボックスと `task.yaml` のみを渡して実際に解かせる。
3. `scripts/analyze_solver_trajectory.py` で解答軌跡（ステップ数・所要時間・思考配分・サンドボックス逸脱ゼロ・引っかかった罠）を解析し、問題文の曖昧さや Verifier の過不足を修正する。
4. 公開・コミット前チェック: 機密情報・ローカル絶対パス・個人名・実メールアドレスがゼロであることを機械スキャンで確認してから完了とする。
