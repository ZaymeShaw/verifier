# 数据集 A（`dataset-a-120`）主轴兑现 Gold 基准集

对象：2026-11-18 直接调业务 `18066` 重跑的 120 题（共 174 轮），每轮按 W3C `traceparent` 关联 Langfuse 不脱敏 `trace_id`（`[REDACTED]` 0 处）。
用途：用于 `llm_probe_loop` 按 `from_trace` 复评并衡量主轴兑现（`fulfillment` 三态：`fulfilled` / `not_fulfilled` / `not_evaluable`）。

## 标注结果总览

| 项 | 统计 |
|---|---|
| 主标分布 | 兑现 `51`、没兑现 `59`、说不清 `6`、并列主标 `4`（`C07 / E19 / F20`：兑现+说不清；`F07`：没兑现+兑现） |
| 各类（兑现/没兑现/说不清/并列） | A `18/2/0/0`，B `4/14/2/0`，C `4/13/2/1`，D `12/7/1/0`，E `6/12/1/1`，F `7/11/0/2` |
| 来源构成 | 人工标注 `48` 题（第一批 32、第二批 12、第三批 4），独立起草定稿 `72` 题 |
| 含备选标签（`0.5` 分） | `18` 题：`A07 A08 A11 A20 B07 B15 C08 C11 C12 D02 D08 E07 E11 E13 E20 F07 F12 F16` |
| 不计标签分、只核对理由 | `3` 题：`C08 C11 F07`（计标签分满分 `117.0`） |

## 目录文件清单

| 文件 | 说明 |
|---|---|
| `gold.json` | 120 题最终分数制真值（`scores`、`label_scored`、`reasons`、`source`、`trace_ids`、`turns`） |
| `cases.json` | 配套的 120 条 `MockCase[]` 复评输入（`id` 为 `dataset-a-120-<题号>`，可直接导入前端候选区或由命令行运行） |
| `human.json` | 48 道人工标注题的结构化记录（主标、备选、各标签理由、批注原话） |
| `drafts.json` | 120 道题独立起草查证记录汇总 |
| `RULES.md` | 18 条判定与打分口径 |
| `sheets/` | 三批人工标注原始 Excel 台账归档 |

## 常用命令（代码位于 `impl/projects/llm_probe_loop/gold_eval/`）

```bash
# 1. 修改 human.json 或备选分值后重新合成 gold.json
bash run.sh python -m impl.projects.llm_probe_loop.gold_eval.consolidate --dataset dataset-a-120

# 2. 按 cases.json 批量跑 from_trace 复评并自动打分（支持 --ids 试跑子集、断点续跑）
bash run.sh python -m impl.projects.llm_probe_loop.gold_eval.run_eval baseline-v1 --port 8036 --workers 4

# 3. 直接对实例端口（只读读取 latest_runs.sqlite3）或导出 JSON / results.jsonl 打分与多版本 A/B 对比
bash run.sh python -m impl.projects.llm_probe_loop.gold_eval.score 8043=port:8043
bash run.sh python -m impl.projects.llm_probe_loop.gold_eval.score base=port:8043 cand=run2.json
```
