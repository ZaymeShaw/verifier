# Java 服务自动构建 MCP：可运行样例

这里验证三种输入风格，使用两个真正的 Java HTTP 服务，全部为合成数据。
服务只监听本机，不调用数据库或模型。鉴权接口是固定测试凭据的夹具，**不是生产 OAuth 实现**。
每次运行自动导出 OpenAPI、生成 cURL/auth cURL、生成 draft、启动真实 stdio MCP、执行对照测试。
没有读取旧 config，也没有手动修改生成后的 draft。

## 三种方案

| 类型 | 契约来源 | 自动化路线 | 边界 |
|---|---|---|---|
| Spring MVC DTO | Java 字段类型、枚举、`@NotNull`、`@Size`、`@Min/@Max`、嵌套 `@Valid` | springdoc `/v3/api-docs` → OpenAPI 3.1 → 生成器 → MCP | 自定义业务判断不一定出现在文档里 |
| Map/JSONObject 风格 | 单独的 Map 只能说明“字典”，不知道必填字段 | 在上游用 `@RequestBody` 的 OpenAPI 注解声明 `@Schema(implementation=Query.class)`，再走同一路线 | 无契约版本作为反例保留；不能从一次 cURL 猜出业务规则 |
| Quarkus/JAX-RS DTO | JAX-RS 参数、Bean Validation、Java 枚举 | SmallRye OpenAPI `/q/openapi?format=json` → OpenAPI 3.1 → 生成器 → MCP | 与 Spring 一样需要验证文档与真实处理逻辑是否一致 |

Map 样例复现的是旧项目常见的**入参风格**，运行时仍是 Spring Boot 3；未声称验证了 Boot 2、Java 8 或某个 JSONObject 库。
`/map/query` 与 `/documented-map/query` 调用同一个业务方法，后者仅在源代码增加请求契约；没有修改业务规则以迎合测试。

固定版本：JDK 17、Spring Boot 3.5.7 + springdoc 2.8.9、Quarkus 3.20.3。
Python 复用 `openapi_mcpserver` 已有独立环境。Maven 依赖缓存位于本目录 `.m2/`，不修改 verifier 的 Python 环境。

## 一条命令复现

在 `scripts/openapi_mcpserver` 目录执行（Java 17 和 Maven 已在 PATH 时无需 `--java-home`）：

```bash
.venv/bin/python projects/java-contract-lab/run.py \
  --java-home /opt/homebrew/opt/openjdk/libexec/openjdk.jdk/Contents/Home \
  --output-dir projects/java-contract-lab/runs/my-run
```

Windows CMD 示例，按实际位置替换 JDK/Maven 路径：

```bat
"D:\Program Files\package\openapi_mcpserver\.venv\Scripts\python.exe" -X utf8 projects\java-contract-lab\run.py --java-home "C:\Program Files\Java\jdk-17" --mvn "C:\path\to\maven\bin\mvn.cmd" --output-dir projects\java-contract-lab\runs\my-run
```

本轮实际运行平台是 macOS ARM + JDK 17；Windows 命令未在 Windows 主机实测。
首次需要访问 Maven 仓库下载依赖。之后可以加 `--skip-build` 复用已编译的 jar（源码改动后必须重新构建）。
输出目录必须不存在；端口 18181、18182 必须空闲。脚本结束或失败都会关闭它启动的 Java 服务。

## 实际链路

```text
Java 源码 → Maven 构建 → 本机服务 → 实际 OpenAPI JSON
                                       ↓
业务 cURL + 同名 auth cURL ─────────→ generate_openapi.py --source-openapi
                                       ↓
                          原样使用 draft + 自动写入样例 .env
                                       ↓
                        probe.py → stdio MCP → token → 业务 HTTP
                                       ↓
                      HTTP/MCP 参数变体对照 → summary.md/json
```

`run.py` 为这个实验生成合成 cURL 输入，通用生成器不包含 Java 或本项目的业务特例。
正常案例中 `agentNo: ${env.LAB_AGENT}` 自动移入注入配置；工具参数只保留 page、conditions。
鉴权返回 `/data/access_token`，`${token}` 自动用于业务 Authorization Header。
原始无契约 Map 无法证明身份字段的位置，保留字面量样例，只用作拒绝发布的反例。

每条有效路线执行：

- 现有 `probe.py` 正常调用一次，检查 MCP 状态和业务错误信号。
- 另一个真实 MCP 会话执行 1 个正常样例 + 11 个参数变体。
- 与直接 HTTP 调用对照，验证正常请求的全部回显字段、类型和值一致。
- 验证每个正常 MCP 调用获取一次 token；非法参数在调用鉴权前被拦截。
- 直接发送错误 token，确认上游返回 401。

变体包括缺 page/conditions、page 数字字符串/零/超上限/null、空 conditions、嵌套 sex 缺失/未知枚举、null 数组元素，以及未声明的额外顶层字段。
原始 Map 的变体只请求本机 HTTP，记录文档接受但业务拒绝的差异。
这些具有明确测试目标的请求**只在本实验中执行**；没有把随机真实请求加进通用 `probe.py`。

## 结果与本轮发现

2026-11-17 实测：

| 路线 | 自动生成 | 正常 MCP | 11 个非法参数 |
|---|---|---|---|
| Spring DTO | 成功 | 成功，原始 body 与回显一致 | 全部在鉴权前拒绝 |
| Spring Map 无契约 | 提前阻断 | 不发布 | 直接 HTTP 发现 9 个契约缺口 |
| Spring Map 声明请求契约 | 成功 | 成功，原始 body 与回显一致 | 全部在鉴权前拒绝 |
| Quarkus DTO | 成功 | 成功，原始 body 与回显一致 | 全部在鉴权前拒绝 |

三条可用路线共执行 39 次真实 MCP 调用：6 次正常调用（probe + 对照各一次）和 33 次非法参数调用。

两次失败的排查结果也保留在 `runs/first`、`runs/second`：

1. Spring 设置 `springdoc.explicit-object-schema=true` 后，`Map<String,Object>` 被导出为 `additionalProperties: {type: object}`，与包含字符串/数字的正常 cURL 冲突。生成器已能在生成前发现；最终样例去掉了这个非必要设置。
2. 去掉设置后，无契约 Map 允许任意值，但 FastMCP 未建立 body 字段映射，合法样例经 MCP 到上游变成空请求。probe 返回“疑似业务失败”，而不是把 HTTP 200 当作通过。通用生成器现在检查：cURL 的顶层工具参数必须在源契约 properties 中声明；否则拒绝生成并要求补齐上游契约。**不会偷偷用样例结构覆盖源契约，也不凭空添加 required。** 工具 Schema 将额外顶层字段明确设为拒绝，避免模型额外传参时发生同样的问题；完整原始上游 Schema 仍保留用于注入后校验。

另一个集成差异是 FastMCP 展开 body 参数时未保留根级 `additionalProperties: false`。运行器通过公开的 `mcp_component_fn` 扩展点发布原始工具 body Schema，使模型看到的声明与本地校验一致；实测逐项比较了二者。

最终结果在 `runs/verified/summary.md`。每条路线还有 `comparison.json`、实时导出的 OpenAPI、实际 MCP `advertised-schema.json`、生成日志、服务日志和 probe 报告。
Map 的拒绝生成是预期反例，实验脚本退出码 0 表示预期结果均被验证，**不表示原始 Map 可以上线**。

这轮没有测试生产 Java 服务、所有 Java 技术栈或全部 OpenAPI 特性。目前生成器仍限定 JSON POST、固定路径和 OpenAPI 3.1；任意 Map、查询参数、多态/循环引用等不能默默当作已支持。
测试只能验证覆盖到的案例；源头有 DTO 并不自动保证所有业务语义完整。

## 官方依据

- [springdoc Spring Boot 3 文档与版本矩阵](https://springdoc.org/v2/)
- [springdoc OpenAPI 配置项](https://springdoc.org/v2/properties.html)
- [Quarkus 3.20 OpenAPI](https://quarkus.io/version/3.20/guides/openapi-swaggerui/)
- [Quarkus Bean Validation](https://quarkus.io/version/3.20/guides/validation/)
