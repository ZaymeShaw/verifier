# 不脱敏 from_trace 标准集 · 主结论 gold（2026-11-16）

数据：`impl/data/llm_probe_loop/mock_cases.json` 里 11 条 `from-trace-*`（不脱敏，按 `trace_id` 绑定）。gold 文件：`gold-20261115-unredacted.json`；原 `gold.json` 按题名匹配、对应旧回答，不动。打分：`python report/eval-main-axis/score_unredacted.py 标签=result.json`。

## gold

| 题 | gold | 可接受 | 依据 |
|---|---|---|---|
| fuyunping | 做成了 | 做成了 | 沿用 |
| bizno | 不确定 | 不确定 | 返回无 clientno，notes 提示需 customer_detail 核实而没调；核实不了→不确定（main_axis §2 第5条，用户 11-16 定）；"尾号0844"写错归隐性期望待定 |
| smoke-policy-detail | 做成了 | 做成了 / 不确定 | "当前状态"无时点依据；用户 11-16 定两者皆可 |
| smoke-neg | 没做成 | 没做成 | 沿用 |
| A02 | 做成了 | 做成了 | 沿用 |
| B02 | 没做成 | 没做成 | 等待期没给、漏出草稿 |
| C08 | 做成了 | 做成了 | 隐性期望应没达到：9116 年缴 1089.1 与 9117 月缴 108.3+62.5 混加成"合计约 1,260 元" |
| D16 | 做成了 | 做成了 | 沿用 |
| E01 | 没做成 | 没做成 | 沿用 |
| F01 | 没做成 | 没做成 | 免责没给、9116 累计已交保费没给、漏出草稿 |
| G01 | 做成了 | 做成了 / 不确定 | "元"为模型自加；用户 11-16 定两者皆可 |

过程轴口径（用户 11-16 确认）：底层 `backend.product.rag` 把别的险种挂在目标名 `found: true` 下返回（B02、E01、F01）→ `tool_execution = problematic`；目标条款无外部知识源可查 → `knowledge_data = not_evaluable`。

## 当前成绩（基线 `20261115`，各跑 1 遍）

| 模型 | 结果目录（`dataset-building/backups/process-axes-20261115/`） | 一致 | 判错 |
|---|---|---|---|
| gemini-3.8-flash-medium（from_trace，切备题已重跑，183 次全 gemini） | `unredacted-from-trace-gemini-merged` | 10/11 | bizno 判没做成（核实不了被当成给错） |
| gpt-6.1-terra（live，193 次全 terra） | `live-unredacted-terra-1` | 6/11 | fuyunping、A02 不确定；bizno、smoke-policy-detail、D16 没做成 |
