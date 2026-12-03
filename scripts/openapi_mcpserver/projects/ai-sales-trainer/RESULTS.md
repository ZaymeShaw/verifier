# ai-sales-trainer 实测结果

验证日期：2026-11-17。源码版本：`932b8271adf54f83ceb0070330aa8a33ab08554c`。

本地源码服务（开启 Bearer 鉴权）→ 真实 stdio MCP → Dashscope 真实模型。模型调用未 mock；customer_adapt_by_difficulty 本身不调用模型。生成后的配置未手工修改。

| 工具 | 本轮结果 | 耗时（秒） |
|---|---|---|
| analytics_ability_assessment | MCP 成功；code=0 | 5.424 |
| chat_dynamics | MCP 成功；code=0 | 1.208 |
| chat_reply | MCP 成功；8 个 SSE 事件，末事件 stream_end | 2.472 |
| compliance_check | MCP 成功；code=0 | 1.436 |
| customer_adapt_by_difficulty | MCP 成功；code=0 | 0.008 |
| evaluation_action_check | MCP 成功；code=0 | 1.785 |
| evaluation_detail_review | MCP 成功；code=0 | 4.416 |
| evaluation_overall_review | MCP 成功；code=0 | 5.353 |
| evaluation_score | MCP 成功；code=0 | 7.057 |
| hint_content | MCP 成功；code=0 | 2.217 |
| task_edit | MCP 成功；code=0 | 5.304 |
| task_generate | MCP 成功；code=0 | 25.888 |
| task_generate_remedial | MCP 成功；code=0 | 17.886 |

首轮真实测试发现 chat_reply 的 SSE 无法被 JSON 解析器处理，已通过通用 HTTP/SSE 解码支持修复。首轮 hint_content 返回 code=-1，源服务日志为模型调用失败；相同样例复测 code=0。未修改其模型提示词或业务处理，不把单次复测通过视为消除了模型输出不稳定。

构建前发现 4 份文档样例违反源契约：detail_review 的 compliance_rules/minItems；overall_review 和 score 的 acquaintance_duration/enum；hint 的 hidden_concerns/type。保留该失败记录，随后明确改用仓库对应测试 fixture，由上游请求模型做标准序列化，再重新自动生成；没有放宽 Schema 或修改生成结果。

额外验证：13 个工具的捕获请求与源 cURL 字段、类型、值、URL、鉴权 Header 一致，无额外字段。原始文档 / 测试样例的来源记录在 inputs / verified-inputs。152 项完整回归通过，随后新增 3 项引用/注入边界测试通过（契约测试共 9 项）。

本地证据：

- 首轮：`../../.probe/trainer-first/report.md`
- 本轮：`../../.probe/trainer-sse-fixed/report.md`
- 离线参数边界：`../../.probe/trainer-offline-final/report.md`
- 请求一致性：`../../.probe/trainer-request-parity.json`

本次只覆盖每个工具的一份样例，未评估算法回答质量、全部枚举组合或长期稳定性。无实现的 customer/generate-by-relation（501）未发布。

## 客户端失败后的复查（2026-11-17）

用户在客户端发现工具调用失败后，直接读取 `draft-validated/mcp.client.stdio.json` 的 command/args 创建 stdio 客户端重新测试：

- 本地 18080 端口无服务监听，`/health` 连接失败；仍能列出 13 个 MCP 工具。
- 使用此前通过的 `customer_adapt_by_difficulty` 样例复现了相同的泛化 `Error calling tool`。
- 恢复真实上游（Bearer 鉴权开启），不修改客户端 JSON 或业务参数，同一调用返回 `code=0`。
- 运行器改为暴露固定的安全连接错误类别；非法参数错误补充位置、规则及缺失字段。未暴露原始异常中的 URL、凭据或响应体。
- 用户单独授权后，按同一客户端 JSON 发起 1 次 `task_generate` 工具调用：`is_error=false`、`code=0`、耗时 21.991 秒，返回完整任务（标题、场景、目标、客户画像、关键动作、合规规则等）。上游日志记录相关性判断及三阶段生成共 4 笔 Dashscope HTTP 200 请求；本次没有再次调用该工具。证据：`../../.probe/trainer-client-recheck/task_generate.json`。

本次恢复证据：`../../.probe/trainer-client-recheck/customer_adapt_by_difficulty.json`；缺参数诊断：`../../.probe/trainer-client-recheck/invalid-arguments.json`。
本轮复查覆盖上述 2 个接口，没有重新调用其余 11 个工具，也未评估生成内容的业务质量。
截图中的具体非法参数未提供，所以不能确定那次 `invalid_tool_arguments` 对应哪个字段；上游离线和参数非法是两个独立问题。

交付补充：stdio 配置仅启动 MCP 封装，不负责启动或守护算法服务。使用 `serve_upstream.py` 在独立终端前台启动上游并保持运行，详情见 README。原 13/13 记录是当时固定样例的测试结果，不是持续可用性或自由对话调用质量保证。
