# `scripts/blind_compare` — 多模型盲测对比实验管理包

本目录统一管理多模型盲测对比（Blind Multi-Candidate Comparison）从题集抽样、真实模型交付采集、防泄漏乱序打包、路线 A/B 评测到评后解密统计的全生命周期。

## 模块分工

| 模块 | 子命令 | 核心职责 |
|---|---|---|
| `sample_cases.py` | `sample` | 从基准集抽样高区分度单轮题目，改写为中性题号（`bc-01..bc-N`），将原始题号与 Gold 对照表隔离写入 `secret/cases_meta.json` |
| `collect_models.py` | `collect` | 内置本机 OpenAI 兼容模型覆写中继（逐请求审计真实响应模型至 `gateway_audit.jsonl`），启动隔离端口业务服务并顺序采集各模型 `raw/` 与脱敏 `clean/` 交付 |
| `pack_unblind.py` | `pack` / `unblind` | 逐题密码学独立随机乱序分配 `1号 / 2号 / ...` 槽位（生成 `case_outputs` 源与评测库外 `secret/blind_key.json`）；评后解密复原客观达标率、OpenAI/HealthBench 式 `rubric_score`、Borda 软排序 `rank_score`、Bradley-Terry `Elo` 与两两硬/软胜平负 |
| `run_experiment.py` | `evaluate` | 在隔离实例中自动挂载 `case_outputs` 与路线 A 对比场景（`expectations + blocking + split_candidates + ranking`），并发执行盲评、执行零身份泄漏审计并输出 `unblind_report.{json,md}` |

## 标准实验目录结构（`.runtime/blind_compare/<exp_id>/`）

```text
.runtime/blind_compare/<exp_id>/
├── cases.json                 # 冻结的中性题号评测请求（不含原题号与模型信息）
├── gateway_audit.jsonl        # 采集阶段上游真实请求/响应模型逐次审计流水
├── raw/<model>.json           # 各模型原始响应与耗时存档
├── clean/<model>.json         # 剥离 trace_id/session_id/耗时后的纯交付物
├── blind_case_outputs.json    # 逐题乱序盲化后的 case_outputs 数据源（仅 1号/2号/3号）
├── case_reports/bc-*.json     # 逐题 AxisLoop 盲评完整报告
├── batch_results.json         # 批次盲评结果汇总
├── unblind_report.json        # 解密复原后的完整统计与逐题对决明细
├── unblind_report.md          # 可读排行榜与两两胜平负矩阵
└── secret/                    # 严格隔离于评测实例数据目录之外
    ├── blind_key.json         # 逐题槽位 -> 真实模型名密钥
    └── cases_meta.json        # 中性题号 -> 原始题号及历史基准参考标注
```

## 快速命令示例

```bash
# 1. 抽样冻结 10 道代表题
bash run.sh python -m scripts.blind_compare sample \
  --source-cases .runtime/instances/<inst>/data/llm_probe_loop/mock_cases-120.json \
  --gold impl/data/llm_probe_loop/gold/dataset-a-120/gold.json \
  --out-dir .runtime/blind_compare/<exp_id>

# 2. 顺序采集三个模型在同一批题目上的真实业务输出
bash run.sh python -m scripts.blind_compare collect \
  --cases .runtime/blind_compare/<exp_id>/cases.json \
  --models qwen3.6-35b-a3b qwen3.8-27b qwen3.6-27b \
  --out-dir .runtime/blind_compare/<exp_id> \
  --upstream-env-file <gateway_env_file> \
  --starter-script <start_insurance_qa_local.py> \
  --agent-python <agent_venv_python> \
  --agent-root <insurance-qa-agent-eval>

# 3. 盲化打包 + 隔离实例路线 A 对比评测 + 零泄漏审计 + 解密出榜
bash run.sh python -m scripts.blind_compare evaluate \
  --cases .runtime/blind_compare/<exp_id>/cases.json \
  --run qwen3.6-35b-a3b=.runtime/blind_compare/<exp_id>/clean/qwen3.6-35b-a3b.json \
  --run qwen3.8-27b=.runtime/blind_compare/<exp_id>/clean/qwen3.8-27b.json \
  --run qwen3.6-27b=.runtime/blind_compare/<exp_id>/clean/qwen3.6-27b.json \
  --exp-dir .runtime/blind_compare/<exp_id> \
  --template-instance .runtime/instances/<template_inst> \
  --instance-dir .runtime/instances/<isolated_inst> \
  --cases-meta .runtime/blind_compare/<exp_id>/secret/cases_meta.json
```
