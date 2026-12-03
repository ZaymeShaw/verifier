# 多候选盲测对比与通用作用域（scope）实施记录

日期：2026-12-01。分支：`exp/blind-compare`（独立工作区 `.runtime/worktrees/blind-compare`，基于 `20261129` 提交 `8c2298c7` + 同步 `criteria` 改动）。

- 需求：`demand/blind_compare.md`
- 方案：`spec/alg/blind_compare.md`

## 实施进度与落点汇总

1. **[已完成] 离线交付信息源 `case_outputs` 与按 `case_id` 投喂链路**
   - `impl/projects/llm_probe_loop/eval_axes/sources/registry.py`、`__init__.py`：新增 `case_outputs` 信息源注册、结构校验、检查与场景引用删源保护；
   - `impl/core/capability_store.py`、`impl/projects/llm_probe_loop/capability.py`：场景预设支持可选 `case_outputs: {source}` 及 `axes[].scope`；
   - `impl/core/live_protocol.py`、`impl/projects/llm_probe_loop/live_schema.py`、`live.py`、`mock.py`：通过 `_EXEC_CASE_ID` 在 `deliver_provided` 按当前 `case_id` 取数，支持无需 `service.url` 与 `mock_body` 的纯离线评测，与 `from_trace` 互斥拦截，缺失 `case_id` 立即 fail-fast。

2. **[已完成] `axis_loop` 内核通用分域（`scope`）机制**
   - `impl/core/axis_loop/definitions.py`：新增通用 `ScopeDef(id, over, key, bindings)` 解析；
   - `impl/core/axis_loop/materials.py`：新增 `MaterialTable.for_room()` 隔离房间视图，支持根级结果 $1 \to N$ 广播、同房间结果 $1 \to 1$ 传递、根级读取子 `scope` 结果按 `[{slot, value}]` $N \to 1$ 收拢；
   - `impl/core/axis_loop/validate.py`：新增 `_check_scopes`、跨 `scope` 标准校验错位拦截与 `_scope_wait_cycle` 循环等待检测；
   - `impl/core/axis_loop/loop.py`：单 case 内按槽位顺序严格串行调度各子房间，扩展 `LoopReport.scoped`。

3. **[已完成] 候选切分轴 `split_candidates` 与对比排序轴 `ranking`**
   - `impl/projects/llm_probe_loop/eval_axes/axis_code/loops/split_candidates/dispatch.py`、`split_candidates/checks.py`、`split_candidates/synth.py`：支持结构化候选 JSON 零调用直拆（含单回答业务 JSON 防误拆保护）与自由文本起止锚点无损切片；
   - `impl/projects/llm_probe_loop/eval_axes/axis_code/ranking/checks.py`、`ranking/synth.py`：实现逐槽位专属引文核对、必达期望与核事实/分房结果一致性门禁、硬底线单调性校验，确定性合成四态 `verdict`（`优 / 劣 / 平等 / 判不了`）、`win_basis`（`hard / soft / tie / undecidable`）、归一化软排序 Borda 分 `rank_score` 与 HealthBench 式 `rubric_score` / `blocking_rubric_score`；
   - `impl/projects/llm_probe_loop/eval_axes/axis_definitions.json`、`impl/data/llm_probe_loop/axis_display.json`：登记 `per_candidate` 作用域、`split_candidates` 与 `ranking` 定义及展示策略。

4. **[已完成] 场景配置、判官出口与前端资料页**
   - `impl/projects/llm_probe_loop/eval_axes/validate.py`、`registry.py`、`__init__.py`：校验 `case_outputs` 与多候选场景下的 `per_candidate` 约束，输出分房与对比摘要项以无缝对接 `table_view` 令牌筛选；
   - `impl/projects/llm_probe_loop/judge.py`：支持 `ranking` 作为独立主结论轴，遵循 `JudgeResult` 标准期望派生（`判不了 -> not_evaluable`，其余正常完成为 `fulfilled`，不误标 `evaluation_execution_failed`）；
   - `impl/frontend/materials.html`：支持 `case_outputs` 信息源管理/选用与评估轴 `scope` 下拉选择。

5. **[已完成] 系统外盲测洗牌复原工具与全套测试**
   - `scripts/blind_compare/`：统一收口 `sample`（分层抽样冻结与中性题号映射）、`collect`（内置本机模型覆写中继与审计流水的真实交付采集）、`pack`（密码学乱序打包、防泄漏阻断、密钥外置落盘）、`evaluate`（隔离实例盲评执行与零泄漏审计）与 `unblind`（支持批次 JSON / 目录 / SQLite 复原，输出达标率、软排序均分、期望达成率、硬/软胜负矩阵与 Bradley-Terry Elo）；
   - `tests/test_blind_compare.py`：覆盖三层登记、未启用零字节差异、双路径切分、路线 A/B 执行、V7 违规拦截与 `pack -> judge -> unblind` 端到端闭环验证。
