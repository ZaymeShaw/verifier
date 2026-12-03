# ai-sales-trainer 接入与验证

上游仓库：<https://github.com/PA-ALG/ai-sales-trainer>，本次源码版本 `932b8271adf54f83ceb0070330aa8a33ab08554c`。
本机路径 `/Users/xiaozijian/WorkSpace/package/ai-sales-trainer`，独立环境 `.venv`。未修改上游仓库的业务代码或提交文件。

流程：上游源码服务提供 OpenAPI → 提取文档/测试样例为 cURL → 构建器校验源契约并生成 draft → 真实 stdio MCP 自检。构建器不读取历史 config；整个过程中没有手工修改生成的 YAML 或 OpenAPI。

## 运行上游

**客户端 stdio JSON 只启动 MCP 封装，不启动算法服务。** 因此“能列出 13 个工具”不代表业务可调用。
若 `http://127.0.0.1:18080/health` 不通，应先启动下面的上游进程，并保持它运行。
测试时启动的临时进程不能作为永久部署使用。

在 `scripts/openapi_mcpserver` 目录执行：

```bash
.venv/bin/python projects/ai-sales-trainer/serve_upstream.py --repo /Users/xiaozijian/WorkSpace/package/ai-sales-trainer
```

启动器从本项目 `.env` 读取 `ALGO_API_TOKEN`（进程变量优先），使用上游自己的 `.venv`，开启 Bearer 鉴权。
另开终端验证 `curl http://127.0.0.1:18080/health`，应返回 `status: ok`，再在客户端重连 MCP。
该命令前台运行，退出终端或停止进程后业务调用会失败；它不是后台服务管理器。

在上游仓库安装其 requirements.txt，使用其独立 Python 环境。设置 `ALGO_API_TOKEN` 后，用下列命令启用本地鉴权并监听回环地址（配置变化仅作用于进程内）：

```bash
.venv/bin/python -c 'from app.core.config import get_settings; get_settings()["api"]["auth_required"]=True; import uvicorn; from main import app; uvicorn.run(app,host="127.0.0.1",port=18080)'
```

算法接口会使用上游仓库配置的真实模型服务并产生模型调用。本文档不保存模型密钥。固定 Bearer Token 写在业务 cURL 的 `Authorization: Bearer ${env.ALGO_API_TOKEN}` 中；本项目没有获取 Token 的 HTTP 接口，不创建虚构的 auth_curls。

## 构建和调用

以下命令在 `scripts/openapi_mcpserver` 目录执行。该目录使用自己的 `.venv`，与算法服务环境分开。

1. 提取原始文档样例，用于检查文档是否与实际服务契约一致：

```bash
.venv/bin/python projects/ai-sales-trainer/prepare.py --repo /Users/xiaozijian/WorkSpace/package/ai-sales-trainer
.venv/bin/python generate_openapi.py projects/ai-sales-trainer/inputs/curls --source-openapi projects/ai-sales-trainer/inputs/upstream.openapi.json --no-auth-curl --output-dir projects/ai-sales-trainer/draft
```

本次原始文档有 4 份样例未通过源 Schema 校验，构建器一次汇总并拒绝写出草稿：

| 接口 | 失败字段 | 约束 |
|---|---|---|
| evaluation_detail_review | current_task.compliance_rules | minItems |
| evaluation_overall_review | current_task.customer_profile.acquaintance_duration | enum |
| evaluation_score | current_task.customer_profile.acquaintance_duration | enum |
| hint_content | current_task.customer_profile.hidden_concerns | type |

这些是原始输入与服务契约不一致，不能靠放宽工具 Schema 修复。

2. 使用仓库已有测试样例继续验证。`--examples tests` 明确用该仓库 4 份对应测试 fixture 替代上述文档样例，并由**上游自己的请求模型**执行校验和标准序列化（部分 fixture 包含上游仍支持的旧输入形态）；其余 9 份仍来自文档。来源记录在 `sources.json`，没有通过 MCP 配置改变业务内容。

```bash
.venv/bin/python projects/ai-sales-trainer/prepare.py --repo /Users/xiaozijian/WorkSpace/package/ai-sales-trainer --examples tests --source-python /Users/xiaozijian/WorkSpace/package/ai-sales-trainer/.venv/bin/python --output-dir projects/ai-sales-trainer/verified-inputs
.venv/bin/python generate_openapi.py projects/ai-sales-trainer/verified-inputs/curls --source-openapi projects/ai-sales-trainer/verified-inputs/upstream.openapi.json --no-auth-curl --timeout-seconds 180 --output-dir projects/ai-sales-trainer/draft-validated
```

`prepare.py` 是这个项目的源样例提取器，按文档格式定位示例，检查路径存在，并显式标记 session_id / trace_id / user_id 的注入来源。它不会猜测其他项目的身份字段或业务规则。通用生成器负责契约、鉴权绑定、类型校验及输出；没有保险项目专属规则。

3. 首次复制本目录 `.env.example` 为 `.env`，填写与上游一致的测试 Token。生成结果直接运行，无需搬文件、改名或补 YAML。

```bash
.venv/bin/python server.py --env-file projects/ai-sales-trainer/.env --check
.venv/bin/python probe.py --env-file projects/ai-sales-trainer/.env --curls projects/ai-sales-trainer/verified-inputs/curls --offline
.venv/bin/python probe.py --env-file projects/ai-sales-trainer/.env --curls projects/ai-sales-trainer/verified-inputs/curls
```

最后一条会真实调用本地服务及其模型上游。自检报告和脱敏响应写入 `.probe/`。stdio 客户端配置由所用 Python 环境自动生成在 `MCP_CLIENT_CONFIG_DIR`，无需手动保持 MCP server 进程。

输入快照和输出目录禁止覆盖；重新提取时显式指定新的 `--output-dir`，并让构建命令和 `.env` 指向新版本。生成物留本地，可由上述命令重建。

## 已验证范围

- 13 个已实现接口生成并通过真实 MCP 注册。另一个 `customer/generate-by-relation` 源码明确暂缓并返回 501，没有有效请求样例，未把它当成可用工具。
- 出站捕获核对 13 个工具：源 cURL 的字段、类型、值、URL、Bearer Header 一致，未出现额外 body 字段。该项使用真实 MCP 调用链和内存 HTTP transport，不请求模型。
- 首轮真实模型测试：11 个接口返回 code=0；chat_reply 因封装未支持 SSE 而失败；hint_content 返回 code=-1，源服务日志记录模型调用失败。报告 `.probe/trainer-first/report.md`。
- SSE 已通过 HTTP 库的标准事件解析器支持，返回有序 events；不按本项目的 text_chunk 等名称硬编码。鉴权请求仍限定 JSON。
- 修复后的真实复测报告：`.probe/trainer-sse-fixed/report.md`。首轮失败不会因为后续复测成功被删除。

单个样例和 code=0 不能证明算法质量或长期稳定性。源码中自定义校验器的条件规则不一定能进入 OpenAPI，模型输出也可能失败；因此仍需保留真实调用自检，不能只看工具注册或离线 Schema 通过。

连接失败现在会向 MCP 客户端返回固定类别 `upstream_connection_failed`；参数校验失败包含 JSON Pointer 位置和约束名称，不回显参数值、凭据或上游错误体。若仍只看到旧的泛化错误，请重启客户端管理的 MCP 子进程，使代码更新生效。
