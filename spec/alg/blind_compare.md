# 多候选盲测对比与通用作用域（scope）方案

> 状态：草稿，待用户确认。
> 上游：`demand/blind_compare.md`。相关：`spec/alg/axis_loop.md`、`spec/alg/trace-replay.md`、`spec/alg/fulfilled.md`。

## 1. 整体数据流与交接边界

```text
系统外（物理真盲）                       信息源与投递交接点                     内层：axis_loop（通用 scope）
多次接口结果 ──► pack 洗牌脱敏 ─┬─► case_outputs 源 ──► deliver_provided ──► case.deliveries（合并文本/JSON）
                               │     （按 case_id 取回）                             │
                               └─► blind_key.json（仅留本地）                        ├─► expectations ──► blocking（根级 1 次）
                                                                                    ├─► split_candidates（JSON 0 调用 / 自由文本锚点切分）
                                                                                    ├─► [可选] scope=per_candidate 逐房串行跑存量轴
                                                                                    └─► ranking（根级收拢：产 verdict + ranking + scores）
                                                                                              │
真实模型胜率 / Elo / Rubric 汇总 ◄── unblind 脚本（读导出结果 + blind_key.json）◄─────────────┘
```

1. **题库零改动**：`cases.json` 保持原单轮请求结构（`id`、`capability_ref`、`body`）。
2. **存量路径零扰动**：未选用 `case_outputs`、未配置 `scope`、未开启 `split_candidates / ranking` 的场景，投递、提示词、工具 schema 与报告结构逐字节不变。

---

## 2. 离线交付源（`case_outputs`）与投递取数

### 2.1 三层登记与选用（与 `case_criteria` 对称）

1. **全局登记**（`knowledge_sources.json`）：
   ```json
   {
     "ab-run-20261201": {
       "type": "case_outputs",
       "description": "盲测批次说明（不含模型身份映射）",
       "cases": {
         "case-001": {"1号": "每人每次不超过 30 元。", "2号": "最高报销 50 元。"}
       }
     }
   }
   ```
   - `cases` 的键为非空 `case_id`；值允许非空字符串（单点离线文本或自由排版多段文本）或非空 JSON 对象/数组（多候选键值结构）。
2. **场景选用**（`capability_map.json`）：
   - 场景条目可选填 `"case_outputs": {"source": "ab-run-20261201"}`。
   - 场景同时选用 `case_outputs` 且单条 Case 又写了 `from_trace` 时，校验报错拒绝（同一轮只能有一个离线来源）。

### 2.2 `deliver_provided` 取回与存档

- `live_protocol._run_provided` 将当前会话 `ctx.case_id` 填入 `LiveRequest.case_id`。
- `LlmProbeLive.case_provides_output(request)`：带 `from_trace` **或** 请求所属 `capability_ref` 场景选用了 `case_outputs` 时返回 `True`，走 provided 单轮路径，不发 HTTP 请求。
- `LlmProbeLive.deliver_provided(live_request)`：按 `live_request.case_id` 从 `case_outputs` 源精确取回该题产出：
  - `case_id` 为空或不在源 `cases` 中：直接抛错记该 Case 运行失败，不退回在线调用；
  - 取回的值经现有 `extract_output` 统一转为 `output_text`（字典/列表自动 `json.dumps(..., ensure_ascii=False)`），运行记录自动标为 `execution_mode = "provided"`。

---

## 3. 内核通用作用域（`scope`）

### 3.1 定义与配置形状

1. **轴定义顶层可选 `scopes`**（`axis_definitions.json`）：
   ```json
   "scopes": {
     "per_candidate": {
       "over": "result.split_candidates.items",
       "key": "slot",
       "bindings": {
         "case.deliveries": "deliveries"
       }
     }
   }
   ```
   - `over`：材料路径，末端必须为对象数组（`type: "array"`，`items.type: "object"`）；
   - `key`：数组元素内作为房间标识的字符串字段名（运行时各元素该字段非空且唯一）；
   - `bindings`：`{标准内置材料名: 元素内字段路径}`——进入该 `scope` 房间后，读取左侧内置材料名时替换为当前元素的右侧字段值。
2. **场景轴绑定**（`capability_map.json` 的 `axes[]`）：
   - 每项 `{type, enabled, description, scope?}`，`scope` 缺省为 `""`（根级）。
   - 静态校验（`check_scenario`）：
     1. 非空 `scope` 必须在 `defs.scopes` 中存在；
     2. 若 `over` 指向 `result.<上游轴>...`，该上游轴在场景中必须启用，且它自身必须处于根级（`scope == ""`）；
     3. 处于根级的轴可以依赖子 `scope` 轴（收拢），处于子 `scope` 的轴可以依赖根级轴（广播）或同 `scope` 轴（直传）；**禁止**子 `scope` 轴依赖已依赖过子 `scope` 的下游根级轴（防跨界成环），**禁止**两个不同非空 `scope` 之间直接依赖。

### 3.2 台账坐标与三条寻址规则

`MaterialTable` 与 `AxisLoop` 将轴状态与结果主键扩展为二维坐标 **`(room_key, axis_id)`**（根级 `room_key = ""`，子房间 `room_key = f"{scope_name}:{slot_id}"`）：

| 读取方位置 | 被读材料 `entry` | 寻址行为 |
|---|---|---|
| 根级 `""` | 内置材料 `case.* / scenario.*` | 原样调注册表 loader（与现行完全一致） |
| 子房间 `(S, id)` | 命中 `S.bindings` 的内置材料 | 取 `over` 列表中 `key == id` 那一项对应的绑定字段值 |
| 子房间 `(S, id)` | 未命中 `bindings` 的内置材料 | 回退读根级缓存（只读共享） |
| 子房间 `(S, id)` | `result.<轴>`（该轴在本场景 `scope == S`） | 读同房间 `((S, id), 轴)` 的结果，应用 `entry.path`（$1 \to 1$ 直传） |
| 子房间 `(S, id)` | `result.<轴>`（该轴在本场景 `scope == ""`） | 回退读根级 `("", 轴)` 的结果，应用 `entry.path`（$1 \to N$ 广播） |
| 根级 `""` | `result.<轴>`（该轴在本场景 `scope == S`） | 按 `over` 列表顺序遍历各房间 `id`，对每房结果应用 `entry.path` 后打包为 `[{"slot": id, "value": ...}, ...]`（$N \to 1$ 收拢；`slot` 键名即 `S.key`） |

### 3.3 串行调度

- 根级 `case` loop 与不依赖子 `scope` 的根级 `ready` loop（如 `expectations`、`blocking`、`split_candidates`）先行运行；
- 当某 `scope` $S$ 的 `over` 材料就绪、且 $S$ 内各轴所依赖的根级上游均已 `DONE / ABSENT` 时，`AxisLoop` 取出 `over` 列表的元素顺序 `[id_1, id_2, ...]`，**严格串行**对每个 `id_i` 执行 $S$ 内的全部启用轴（按 $S$ 内轴原有的主/ready loop 拓扑完整跑完当前房间，再进下一个房间）；
- $S$ 所有房间的轴全部结算后，依赖 $S$ 内轴的根级下游 `ready` loop（如 `ranking`）满足 `waits_for` 条件，自动唤醒收尾。

---

## 4. 候选切分轴（`split_candidates`）与对比排序轴（`ranking`）

### 4.1 `split_candidates`（分析轴，独立 ready loop）

- **职责**：把 `case.deliveries` 中的多候选内容统一归一化为 `items: [{slot, deliveries: [{turn, output_text}]}]`（至少 2 项）。
- **双路径执行**：
  1. **确定性快路径（`dispatch.py` 返回 `[]`，0 次模型调用）**：
     当 `case.deliveries` 单轮 `output_text` 可解析为 JSON 对象（至少 2 个非空键值，如 `{"1号": ..., "2号": ...}`）或候选数组（`[{"slot": ..., "output_text": ...}, ...]`）时，不调模型，`synth.py` 直接保持原键序拆成 `items`（值为对象/数组时转 JSON 字符串存入该槽位的 `deliveries[0].output_text`）。
  2. **自由文本锚点路径（1 次模型调用）**：
     当 `output_text` 为非结构化多段文本时，模型只提交 `segments: [{slot, start_anchor, end_anchor}]`（起止锚点各为该段原文首尾连续片段，通过 `quote_in_material` 校验逐字存在）；`checks.py` 校验 `len(segments) >= 2`、`slot` 唯一、各段在原文中定位唯一且起止顺序不反转不重叠；`synth.py` 直接在原字符串上切片截取正文，零改写损耗。

### 4.2 `ranking`（评估轴，独立 ready loop）

- **依赖**：
  - 硬依赖：`expectations`、`blocking`、`split_candidates`
  - 软依赖：`fulfillment`、`truthfulness`、`criteria`
- **可读材料**：`result.split_candidates.items[]`、`result.expectations.expectations[]`、`result.blocking.items[].{expectation_id, blocking}`、`scenario.evidence`，以及可选的 `result.truthfulness`、`result.fulfillment`、`result.criteria`（若软依赖在场景中配了 `scope="per_candidate"`，收到按槽位收拢的列表；单题标准 `case.criteria` 保持由专责 `criteria` 轴唯一消化，不重复直读）。
- **模型提交字段**：
  - `candidates[]`（由通用 `covers` 锁死覆盖全部 `slot`）：
    - `slot`：候选槽位号
    - `gate`：`"达标" | "未达标" | "存疑"`
    - `unmet_expectations`：`string[]`（未满足的 `expectation_id` 列表，全满足为 `[]`；通用 `refs_in` 锁死在 `result.expectations` 内）
    - `evidence`：`string[]`（支撑判定的候选原文引句，通用 `quote_in_material` + `checks.py` 锁死逐字出自该槽位自身交付）
    - `claim_refs`：`string[]`（关联的核事实 `claim_id`，未开核事实时为 `[]`）
    - `basis`：`{ref, quote}[]`（轻量模式下直接调用 `search_knowledge` 补查的引文依据，`checks.py` 核验 `found` 与原文逐字存在；未补查为 `[]`）
    - `note`：`string`（该候选单点表现简述）
  - `ranking`：`string[][]`（二维带并列弱序数组，从最优档到最劣档，如 `[["2号"], ["1号"]]` 或 `[["1号", "2号"]]`；证据不足无法排出首档时允许全并列并标 `gate="存疑"`）
  - `reason`：`string`（横向对比理由：硬底线差异指明具体未达项/证伪事实；同水位软排序指明准确性细节、简洁度或附加标准差异）
- **V7 强校验（`axis_code/ranking/checks.py`）**：
  1. `ranking` 各档非空，摊平后与 `candidates[].slot` 集合一一对应（不重、不漏）；
  2. 硬底线单调性：`gate == "达标"` 的槽位在 `ranking` 中的档位下标必须严格小于（排在前面）所有 `gate == "未达标"` 的槽位；
  3. 客观证据一致性：
     - `unmet_expectations` 中若含 `blocking == true` 的期望，该槽位 `gate` 不得为 `"达标"`；
     - `claim_refs` 中若含 `truthfulness` 判为 `refuted` 的说法，该槽位 `gate` 不得为 `"达标"`；
     - 若场景开启了分房 `fulfillment`（或分房 `criteria`），本槽位分房结果为 `not_fulfilled`（或 `没达标`）时，该槽位 `gate` 不得为 `"达标"`。
- **确定性合成字段（`axis_code/ranking/synth.py`，`x-fill: program`）**：
  设按切分原序排列的槽位列表为 $[s_0, s_1, \dots, s_{K-1}]$（$K \ge 2$）：
  1. **`verdict`（四态枚举：`优 / 劣 / 平等 / 判不了`）**：
     - 若排在首档 `ranking[0]` 中存在 `gate == "存疑"` 且无法确定唯一达标胜者（例如 `len(ranking) == 1` 且含 `"存疑"`，或首档 `"存疑"` 与 `"达标"` 混排）：`"判不了"`；
     - 否则若 `len(ranking) == 1`（全部候选同档并列）：`"平等"`；
     - 否则若首顺位候选 $s_0 \in \text{ranking}[0]$：`"优"`（$K=2$ 时即 $s_0$ 胜 $s_1$）；
     - 否则（有其他候选排在 $s_0$ 前面）：`"劣"`（$K=2$ 时即 $s_1$ 胜 $s_0$）。
  2. **`win_basis`（`"hard" | "soft" | "tie" | "undecidable"`）**：
     - `verdict == "判不了"` $\to$ `"undecidable"`；
     - `verdict == "平等"` $\to$ `"tie"`；
     - 首档槽位与末档槽位的 `gate` 不同（如首档 `"达标"`、次档 `"未达标"`） $\to$ `"hard"`（硬底线分胜负）；
     - 首档与次档槽位 `gate` 相同（如双双 `"达标"` 内优选，或双双 `"未达标"` 内损失更小） $\to$ `"soft"`（同档软排序分胜负）。
  3. **`scores`（逐槽位客观计分，供跨题汇总直接消费）**：
     对每个槽位 $s$：
     - `rank_score`（归一化 Borda 软排序分 $\in [0, 1]$）：设排在 $s$ 后面的槽位数为 $W_s$，与 $s$ 同档的其他槽位数为 $T_s$，则
       $$\text{rank\_score}(s) = \frac{W_s + 0.5 \cdot T_s}{K - 1}$$
       （$K=2$ 时严格为：胜 `1.0`、平 `0.5`、负 `0.0`）；
     - `rubric_score`（HealthBench 式原子期望达成率 $\in [0, 1]$）：设总期望条数为 $E$，该槽位 `unmet_expectations` 条数为 $U_s$，则 $\frac{\max(0, E - U_s)}{E}$（同时单列必达项达成率 `blocking_rubric_score`）。

---

## 5. 判官出口与系统外盲测工具

1. **`judge.py` 出口兼容**：
   - `main_axis_enabled` 认可根级启用 `fulfillment` **或** 根级启用 `ranking` 的场景；
   - 根级仅启用 `ranking`（无根级单点 `fulfillment`）时，`ranking`（及其硬依赖和已启用的上游轴）成功即记整案评估成功，`JudgeResult.overall_fulfillment.status` 按评估正常完结落位（`ranking.verdict == "判不了"` 落 `"not_evaluable"`，其余落 `"fulfilled"` 表示对比裁决已完成），`reasoning_summary` 写入 `[对比结论: <verdict> (<win_basis>)] <reason>`。
2. **系统外实验管理与洗牌复原工具（`scripts/blind_compare/`）**：
   - `pack`：接收 2 份（或 $K$ 份）带模型标签的响应源（结果文件或在线端点），剥除元数据只取业务交付，对每道 `case_id` 用加密随机源独立打乱顺位编为 `1号, 2号, ...`，分别写出：
     - 盲测交付源 JSON（仅含 `{case_id: {"1号": ..., "2号": ...}}`，可一键写入或上传为 `case_outputs` 源）；
     - 私密顺位映射 `blind_key.json`（`{case_id: {"1号": "model_B", "2号": "model_A"}}`，留在用户指定本地路径，不入库）。
   - `unblind`：读取评测运行结果（支持实例 `port:<端口>` / `latest_runs.sqlite3` / 导出 JSON）与 `blind_key.json`，按题还原真实模型顺位，汇总输出：
     - 各模型绝对底线达标率（`gate == "达标"` 占比）、平均 `rubric_score` / `blocking_rubric_score`；
     - 模型间成对胜负平计数（拆出 `hard` 硬胜与 `soft` 软胜）、平均 `rank_score`（净胜率）与多模型 Bradley-Terry / Elo 分；
     - 逐题复原明细表（JSON / Markdown / CSV）。
