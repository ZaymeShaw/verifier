# 批量评测暂停与继续实施记录

日期：2026-11-25。分支：`codex/copy-scenario`。用户已授权直接实施。

- 需求：`demand/batch_pause_resume.md`
- 方案：`spec/alg/batch_pause_resume.md`

## 已实现

- `run_store.py`：领取、暂停、确认已暂停、原子恢复；持久化并发及暂停请求；保护暂停批次及候选区；完整案例检查点与展示结果同事务写回，结束后回收；服务中断标识。
- `pipeline.py`：限并发逐步提交；跳过已有结果且保持索引；收完在途结果后暂停；完整批次统一汇总。
- `batch_jobs.py` / `routes.py`：保留 start，新增 pause/resume，复用状态请求协议和启动逻辑；暂停／失败返回全部已保存结果。
- `summary.html`：控制按钮、真实状态、刷新与多页监看、连接错误重试、补跑冷却停止。
- `axes_experiment.js` / `tracing_retention.py`：识别新增状态，避免暂停中被视为已结束。

## 验证

使用 `.env` 指定的 `/Users/xiaozijian/miniconda3/envs/agno/bin/python`，未安装或升级依赖。

1. 联合回归：`python -m pytest tests/test_batch_pause_resume.py tests/test_axes_clustering_frontend.py tests/test_latest_run_store.py tests/test_workspace_tracing.py tests/test_task_progress.py tests/test_axes_clustering.py tests/test_llm_tracing.py tests/test_vnext_mock_case_protocol.py tests/test_materials.py tests/test_axis_assets_release.py tests/test_summary_trace_column.py -q`：当时 166 passed、1 failed。失败是既有 `test_case_pool_keeps_output_reference_adjacent_and_puts_trace_last`：仍断言旧版 `renderEvalAxesCell(v)` 字面量；已将该断言对 `git show HEAD:impl/frontend/summary.html` 执行，确认改动前同样失败。本次未更改这条无关断言或对应表格实现。
2. 最终专项回归：`python -m pytest tests/test_batch_pause_resume.py tests/test_axes_clustering_frontend.py -q`：11 passed，含联合回归后补充的两个防护测试。覆盖 10 个暂停／续跑测试及原聚类浏览器回归；其中真实浏览器验证刷新、断网重连、多页继续、暂停中不可继续、并发显示恢复、完整结果合并及冷却停止。两个已有 websockets 弃用警告未影响执行。
3. 检查点验证：原始响应在恢复后的完整汇总输入中保留；compact 与完整检查点写入失败一起回滚；缺少完整检查点明确拒绝恢复；终态检查点清理。
4. 并发与身份验证：6 个同时 resume 请求及 8 个独立 Store 实例竞争恢复权，均只有一个取得启动权；重复案例名、乱序完成、非连续候选区选中行、已失败案例均保留正确身份与结果。
5. `git diff --check`（仅本次 impl/tests/docs 范围）、总览页内联 JavaScript 与相关 JS 文件语法检查通过；已查看暂停状态截图，确认按钮、数量和恢复后的并发值显示正确。

代码自查按 elegance_review、generalization、aihacking 要求完成：控制由后端事务判定；没有用断开轮询代替暂停；没有重新编号剩余案例；没有用 compact 展示结果替代完整检查点；没有变更评测规则或引入新任务框架。

## 范围

没有部署、重启正在使用的业务服务、修改评测 prompt 或工具，也没有调用真实模型。工作区已有的 MCP 和评测数据改动不属于本次变更。
