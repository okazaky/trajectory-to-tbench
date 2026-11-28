# trajectory-to-tbench

手元の AI エージェント（Claude Code / Codex 等）の実行軌跡（JSONL ログ）から、実務で実際に起きた「AI の判断ミス・手戻り」を掘り起こし、**Terminal-Bench 規格のベンチマーク問題**（Docker 環境・問題文・満点参考解 Oracle・自動採点 Verifier）へ変換・検証するツールキット＆エージェントスキルです。

James Zhu 氏の記事「大bench時代生存指南」（[X投稿](https://x.com/jameszhu1102/status/2126350662892138733)）で示された **「1. 找（探す） → 2. 切（切り出す） → 3. 造環境（環境を作る） → 4. 跑（クリーン環境で走らせて軌跡から磨く）」** の4段階ワークフローをそのまま実装しています。

---

## このリポジトリでできること

1. **找（軌跡マイニング）**: ローカルの会話・実行ログを走査し、「ユーザーの後出し要件や好みの変更」ではなく、**失敗前の時点でコードや DB 内に手掛かりが揃っていた具体的な技術判断ミス**を含むセッションを自動で抽出・採点します。
2. **切（核心区間の切り出し・匿名化）**: 長いセッションから「判断ミスの直前〜修復完了」までの区間だけを切り出し、固有名詞や機密情報を合成データへ置き換えます。
3. **造環境（Terminal-Bench タスク化）**: `Dockerfile`・`task.yaml`・`solution.sh`（Oracle）・`tests/test_outputs.py`（Verifier）の公式構成で再現可能な評価環境を構築します。
4. **跑（ブラインド実走・ミューテーション検査・軌跡分析）**:
   - 満点参考解（Oracle）で全テストが通ることを確認します。
   - わざと手抜き・バグを入れた実装（ミューテーション）が確実に FAIL することを確認し、「ズルや偶発合格を通さない採点器」であることを保証します。
   - 事前文脈ゼロの新規エージェントに隔離環境で解かせ、その実行軌跡（ステップ数・所要時間・つまずいた箇所）を解析して問題文の曖昧さを取り除きます。

---

## ディレクトリ構成

- `scripts/mine_trajectories.py` — **Step 1（找）**: ローカル JSONL 軌跡から候補セッションを自動抽出・スコアリング
- `scripts/slice_extractor.py` — **Step 2（切）**: 採用セッションから核心区間を切り出し・マスク処理
- `tasks/etl-settlement-watchdog/` — **Step 3（造環境）**: 実軌跡から構築した Terminal-Bench 準拠タスク一式
  - `task.yaml` — 問題文・CLI 入出力仕様（罠のネタバレを含まない設計）
  - `Dockerfile` / `docker-compose.yaml` — 評価コンテナ定義（ビルド時に初期 DB 生成後、種明かしスクリプトを自動削除）
  - `environment/` — 解答エージェントに渡される初期コード一式
  - `solution.sh` — 満点参考解（Oracle）
  - `run-tests.sh` / `tests/test_outputs.py` — 自動採点テスト（本番 DB 検証＋未知の合成シナリオ検証の計11項目）
- `scripts/run_local_eval.py` — **Step 4（跑）**: 隔離サンドボックス生成・Oracle 検証・ミューテーション陰性検査（6種）
- `scripts/analyze_solver_trajectory.py` — **Step 4（軌跡分析）**: 解答エージェントの実行ログ（ステップ数・時間・トークン・隔離違反有無）を解析
- `benchmarks/` — クリーン実走3回（`v1` → `v2` → `v3`）の検証サマリ（`eval_summary.json`）と生成コード
- `skill/trajectory-to-tbench/SKILL.md` — Claude Code / Codex / Gemini で再利用できるスキル定義
- `report/` — 4段階の全実践記録レポート（Markdown およびスマホ対応 HTML）

---

## クイックスタート（動作確認）

Python 3.11 以上と `pytest` が入った環境で、同梱のベンチマーク問題をすぐに検証できます。

```bash
# 1. 満点参考解（Oracle）で全11テストが合格することを確認
python3 scripts/run_local_eval.py --mode oracle

# 2. 6種類のバグ注入（ミューテーション）がすべて採点器に検出されることを確認
python3 scripts/run_local_eval.py --mode mutations

# 3. 自分のローカルの Claude Code 軌跡から新しい問題候補を発掘
python3 scripts/mine_trajectories.py --days 30 --max-files 1000 --top 10 --out /tmp/candidates.json
```

---

## スキルとして登録・発動する方法

`skill/trajectory-to-tbench` と `scripts/` を各エージェントのスキルフォルダへ配置すると、自然言語やスラッシュコマンドで呼び出せます。

```bash
mkdir -p ~/.claude/skills/trajectory-to-tbench/scripts
cp skill/trajectory-to-tbench/SKILL.md ~/.claude/skills/trajectory-to-tbench/
cp scripts/mine_trajectories.py scripts/slice_extractor.py scripts/analyze_solver_trajectory.py ~/.claude/skills/trajectory-to-tbench/scripts/
```

登録後の呼び出し例:
- 自然文: **「軌跡からベンチ作って」「最近の失敗からベンチマーク問題化して」**
- コマンド指定: `/trajectory-to-tbench`（Claude Code） / `$trajectory-to-tbench`（Codex）
