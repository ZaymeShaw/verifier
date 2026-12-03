# 批量评测暂停与继续方案

日期：2026-11-25。需求：`demand/batch_pause_resume.md`。用户已授权直接实施。

## 分层改动

| 层 | 改不改 | 改什么 |
|---|---|---|
| Prompt / Hook / 工具 / 评测校验 / 单条合成 | 不改 | 案例按现有链路执行到结束 |
| 分发 | 改 | `pipeline.batch_run` 按并发槽位逐步领取并提交案例；领取失败后收完在途结果，返回暂停 |
| 持久化 | 改 | `LatestRunStore` 保存暂停状态、原并发、案例领取状态；SQLite 事务串行化暂停与领取、恢复与启动权 |
| 任务与 API | 改 | 原 start 保留；pause 请求停止领取；resume 仅由取得状态转换的请求启动线程，复用原执行器逻辑 |
| 批次汇总 | 改 | 抽出 `summarize_batch`；只在完整结果齐备后调用，接受原生及持久化协议对象 |
| 前端 | 改 | 总览暂停／继续按钮、状态监看、重连、补跑停止；聚类页识别暂停状态 |
| Trace | 接线调整 | 原批次 ID 与原案例索引保持不变；暂停中仍视为运行，防止清理在途日志；恢复取得运行权时使用现有日志锁 |

## 状态与存储

批次：`running → pausing → paused → running → completed / failed`。
案例：`pending → running → 已有结果状态`。案例领取是暂停边界，领取与暂停请求在同一个 SQLite 写事务机制下判定；暂停后仅已经领取的案例可以继续。

现有 `current_batches` 保存状态及原绑定，`current_cases` 保存案例与结果。新增 `batch_execution(project, job_id, concurrency, pause_requested)` 保存异步批次的执行参数和是否收到过暂停请求，随批次覆盖或清空，既不改造旧表也不增加历史数据或兼容分支。旧版已经运行的任务不补造可恢复状态。

暂停请求仅在仍有 pending 案例时切到 pausing；全部已领取时让原批次正常汇总。只有所有在途案例保存后才设置 paused。暂停进程不需要常驻，正常暂停后的服务重启可手动继续。

resume 在事务中取得 `paused → running` 转换、更新 owner_pid 并读出原案例、并发与已保存结果；未取得转换的请求仅返回状态，不启动线程。原始 request_index 不因过滤已完成案例而重新编号。线程启动失败则持久化 failed，避免留下没有执行器的 running。

页面 compact run 会删除原始响应，不能直接用作完整汇总输入。`batch_checkpoints(project, job_id, request_index, run_json)` 保存当前未结束批次的完整案例结果，与 compact 展示结果同事务提交；resume 从检查点读取，禁止缺失时降级使用展示结果。批次完成、失败、清空或替换时删除检查点，只保留原有展示结果，不扩展为历史库。

## API

- `POST /api/batch_start`：原参数和响应结构；创建新批次。未结束的批次保护候选区。
- `POST /api/batch_pause`、`POST /api/batch_resume`：复用 `BatchStatusRequest`（project、job_id），返回当前批次状态。过期身份 409；已结束及重复操作返回实际状态，不启动新任务。
- `POST /api/batch_status`：增加 running、pending、case_states；暂停／失败返回全部已保存 runs，避免事件窗口截断造成结果丢失。完成时仍返回 result。

## 页面行为

页面状态监看与控制请求分离。控制请求不直接写最终状态，由轮询统一同步，避免控制响应覆盖较新的状态。正常暂停期间仍监看，以支持其他页面继续同一任务。

查询断网显示连接异常并重试，绝不推断案例失败；明确的批次失败使用后端 case_states 和 runs。刷新从 run_workspace 恢复实际状态。

自动补跑看到持久化的 pause_requested 或本页点击暂停后，停止余下轮次；即使别页快速暂停再继续、原页面没有恰好轮询到 paused，也不会漏掉停止意图。恢复只继续当前批次。轮间冷却提供停止后续补跑按钮。暂停期间不允许替换、清空、新建批次，不增加放弃入口。

## 验证边界

使用实际 API、SQLite、线程池和浏览器，替换案例中的业务执行及模型依赖，用事件控制案例完成时机。验证重复身份、乱序完成、重复控制、暂停前后合并、服务重启、断网及跨页面继续。真实模型和业务服务不在本次回归中调用。
