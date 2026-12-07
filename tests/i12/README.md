# I12 成本基准：分级路由 vs 单一前沿模型（真实渠道）

真源判据：`docs/04` §I12 DoD②③。

## 运行

```bash
ALETHEIA_LLM_KEY=... python tests/i12/cost_benchmark.py [--small]
```

四配置对比：单一前沿模型（全走 glm-5.2）/ 分级路由（DEFAULT_TIERS）/
优化路由（rank→deepseek-flash）/ **分级路由+机械档关推理**
（DEFAULT_TIER_EXTRAS）。负载按真实 agent 分布构造
（planning:analysis:parse:rank = 1:2:4:4，prompt 基于 NAS 靶场真实
扫描观测）。CostLedger 记账：按模型/按档位聚合 + reasoning_tokens 分列。

配套：`probe_reasoning_control.py` —— 渠道推理控制参数能力探测
（结果 `reasoning_probe.json`）。

## 全量结果（55 调用/配置，2026-10-26，真实渠道）

| 配置 | total tokens | reasoning 占比 | 降幅（token 口径） |
|---|---|---|---|
| 单一 glm-5.2（基线） | 25516 | **89%** | — |
| 分级路由 | 21153 | 79% | 17.1% |
| 优化路由（rank→deepseek） | 17167 | 83% | **32.72%** |
| 分级+机械档关推理 | 19336 | 78% | 24.22% |

**DoD③（分级路由生效 + 成本账本验证）：✅ 达成** —— 四配置真实
渠道账本、按档/按模型聚合、路由确定性（live 测试另有机制级断言）。

**DoD②（降 ≥60%）：❌ token 口径结构性不可达**（最佳 32.72%），原因
链完整有据：

1. **推理 token 是绝对大头**（基线 89%）—— 渠道三个模型全部推理型；
2. **思考档是降幅天花板**：planning/analysis 占负载权重 27%，走
   glm-5.2 且**推理保留是质量要求**（机械档关推理不适用于此）——
   它们贡献了基线约一半 token 且不可动；
3. 机械档关推理确实生效（探测：deepseek/glm 认 `reasoning_effort=none`
   → reasoning 0；flash-lite 认 `enable_thinking=false` → 部分），
   deepseek 关推理后 599 tokens/22 调用（≈33/调用）——但机械档基数
   本就不大，救不动总账；
4. `reasoning_effort=low` 实测无效（371→372）。

## 货币口径（DoD② 主判据，≥60%）

**主判据 = 货币口径降幅 ≥60%**（`docs/decisions/DEC-2026-11-03-i12-cost-basis.md`）。
token 口径只是货币降幅的**下界估计**，不能当主判据用。

### 价目表：厂商官方价（不是渠道价）

`agents/src/aletheia/providers/pricing.official.json` —— 厂商公开标价，单位 CNY/百万 token，
版本 `2026-12-07`：

| 模型 | 输入 | 输出 | 出处 |
|---|---|---|---|
| `glm-5.2` | ¥8（缓存命中 ¥2） | ¥28 | 智谱 BigModel 官方价 |
| `deepseek-flash` | ¥2（缓存命中 ¥0.04） | ¥8 | DeepSeek 官方价（**高峰档**；非高峰为一半） |
| `sensenova-6.8-flash-lite` | ¥15 | ¥90 | 商汤官方价 |

**为什么用官方价而不是渠道价**：当前渠道（商汤日日新 token 平台）处于公测免费期，
按渠道价算会得到「降本 100%」这种没有意义的数字；厂商公开标价是跨渠道、跨时间可比的基准。
**取保守档**（DeepSeek 用高峰价、缓存命中不单列）→ 结论偏保守，不会虚报降幅。

### 跑法

```bash
ALETHEIA_LLM_KEY=... python tests/i12/cost_benchmark.py            # 默认用官方价目表
ALETHEIA_LLM_KEY=... python tests/i12/cost_benchmark.py --pricing <你的价目表.json>
ALETHEIA_LLM_KEY=... python tests/i12/cost_benchmark.py --no-pricing  # 只出 token 口径
```

产出在 `last_run.json` 的 `money` 段：`total`（各配置货币成本）、`by_model`、
`money_drop_pct_*`（相对基线的货币降幅）、`dod2_pass_60pct_money`。

**缺价模型 → 直接报错**，不做部分核算（部分核算的总额偏小，却看起来像个完整数字）。
新增档位模型却忘了报价 → `tests/i12/test_money_basis.py` 立刻红。

---

## 真实渠道运行记录（2026-12-07）

### 渠道与模型映射

渠道：**TraeWork2API**（`https://trae.binbim.top/v1`，OpenAI 兼容）。
凭据**不入库**（本机 `~/.config/aletheia/channel.env`，仓库外）。

| 档位 | 模型 | 官方价（¥/百万 token，输入/输出） |
|---|---|---|
| planning / analysis（重档 27% 权重） | `glm-5.3` | 8 / 28 |
| parse_assist / default（机械档 80% 权重） | `deepseek-v4.1-flash` | 2 / 8（高峰档） |
| rank（机械档） | `qwen3.8-flash` | 0.8 / 2.7 |

映射与 2026-10-26 那次运行**同构**（重档=GLM 旗舰、轻档=Flash 系），且
`glm-5.3` 的官方价与当时的 `glm-5.2` **完全相同（¥8/¥28）** ——
所以两轮结果在货币口径上可直接对照。

```bash
python tests/i12/cost_benchmark.py \
  --heavy-model glm-5.3 \
  --tiers-json '{"planning":"glm-5.3","analysis":"glm-5.3","parse_assist":"deepseek-v4.1-flash","rank":"qwen3.8-flash","default":"deepseek-v4.1-flash"}' \
  --optimized-rank-model deepseek-v4.1-flash \
  --extras-json '{"deepseek-v4.1-flash":{"reasoning_effort":"none"}}' \
  --out tests/i12/last_run_2026-12-07_trae.json
```

### 2026-12-07 全量实测结果（220 次真实调用，全部成功）

单价基准：**厂商官方价**（`pricing.official.json`，CNY/百万 token，保守档）；
负载：55 调用/配置（5 变体，权重 1:2:4:4）；产物：`last_run_2026-12-07_trae.json`。

| 配置 | token 降幅 | 货币成本 | **货币降幅** | 降幅天花板 |
|---|---|---|---|---|
| 基线：全部 `glm-5.3` | — | ¥0.696588 | — | — |
| 分级路由 | **−27.03%**（token 更多） | ¥0.392457 | 43.66% | 54.69% |
| 优化路由（rank→deepseek） | −0.17% | ¥0.470416 | 32.47% | 44.60% |
| 分级路由 + 机械档关推理 | 5.56% | ¥0.315734 | **54.67%** | **61.83%** |

**第二次全量运行（换选型胜出的轻档 `mimo-v2.6-flash`，同样零失败）**：

| 配置 | token 降幅 | 货币成本 | 货币降幅 | 天花板 |
|---|---|---|---|---|
| 基线（全走 `glm-5.3`） | — | ¥0.762724 | — | — |
| 分级路由（轻档 mimo） | **35.24%** | ¥0.339068 | **55.55%** | 57.07% |
| 优化路由（rank→minimax-m3.1-flash） | 20.80% | ¥0.361858 | 52.56% | 55.56% |
| 分级路由 + 机械档关推理 | 32.68% | ¥0.368792 | 51.65% | 53.08% |

**两次独立全量运行（不同轻档）都未达 60%，天花板也都在 62% 以下。**
换轻档确实有效（54.67% → 55.55%，token 降幅 5.56% → 35.24%），
但**天花板也随之下降** —— 天花板由重档当次输出长度决定（两次基线成本差 9.5%）。
**判据结果由噪声决定 → 这种判据不能做门禁。**

**结论：DoD② 主判据（货币口径 ≥60%）未达成**，且已贴着**结构天花板**：

- **降幅天花板** = 把轻档成本当 0 时的降幅 —— 不可约的部分是**基线也用到的模型**
  （重档 `glm-5.3`，27% 权重，贡献基线成本的 38–45%）。天花板 61.83% 意味着
  **60% 只有在"轻档真的更便宜"或"I13 把重档也换掉"之后才谈得上**。
- **token 与货币给出相反答案**：轻档（`glm-5.3-flash`）在 rank 任务上
  821 token/次、98% 是推理 —— 它只是**便宜**，并不**轻**。降本靠单价差，不是省 token。
- 口径裁定见 `docs/decisions/DEC-2026-12-07-i12-cost-verdict.md`（PENDING）。

**复算（不需要重跑）**：

```python
import json
from pathlib import Path
from aletheia.providers.pricing import currency_cost_from_splits, load_pricing

report = json.loads(Path("tests/i12/last_run_2026-12-07_trae.json").read_text())
pricing = load_pricing(Path("agents/src/aletheia/providers/pricing.official.json"))
for cfg in ("single_model", "tiered", "optimized", "tiered_reasoning_off"):
    print(cfg, currency_cost_from_splits(report[cfg]["by_model_usage"], pricing)["total"])
```

### 轻档选型实验（`select_light_tier.py`）

天花板才是瓶颈时，先量一遍"哪些轻档模型真的既便宜、又不啰嗦"：

```bash
ALETHEIA_LLM_KEY=... python tests/i12/select_light_tier.py \
  --models deepseek-v4.1-flash,glm-5.3-flash,glm-5.3-flashx,mimo-v2.6-flash,minimax-m3.1-flash \
  --out tests/i12/light_tier_selection.json
```

真实渠道实测（机械档位 16 调用/候选，2026-12-07）：

| 候选轻档 | 官方价（¥/Mtok 入/出） | tok/次 | 推理占输出 | ¥/次 | 预测降幅 |
|---|---|---|---|---|---|
| **mimo-v2.6-flash** | 1.0 / 2.0 | **165.3** | 91.7% | **0.000299** | **52.97%** |
| glm-5.3-flash | 0.8 / 2.8 | 211.5 | 93.8% | 0.000524 | 51.68% |
| minimax-m3.1-flash | 1.0 / 4.0 | 298.8 | 87.3% | 0.000523 | 51.68% |
| glm-5.3-flashx | 2.0 / 7.0 | 222.8 | 94.1% | 0.001388 | 46.72% |
| deepseek-v4.1-flash | 2.0 / 8.0 | 247.2 | 95.9% | 0.001664 | 45.13% |
| qwen3.8-flash | 0.8 / 2.7 | — | — | — | 16/16 全部 500 |

**这个渠道的"flash"模型都在思考**（推理占输出 87–96%）—— "flash"≠"轻"，
它们只是**便宜**。换轻档最多把降幅抬到 ~53%，天花板（61.83%）才是瓶颈。

**缺官方价 → 直接报错**（不按 0 计价）：没有官方价的模型，它的"便宜"无从核对。

### ★ 失败即不可比（这条是踩出来的）

第一次全量运行（`last_run_2026-12-07_trae_run1.json`）里，
「分级路由 + 机械档关推理」配置有 **22/55 次调用失败**（整档位全灭），
货币降幅因此显示 **70.1%** —— 但那是**被失败"省"出来的**：少一次调用就少一份成本，
降幅的分母偏小 → 降幅偏大。**报告里看不出来**。

两道修复：

1. **基准层重试上游瞬时故障**（502/503/504 / 连接重置）—— 一次网关抖动
   不该让测量少一条样本（`Provider` 自身刻意不重试 5xx，那是运行时不掩盖根因的策略；
   这里是**测量仪器**，重试是测量方法的一部分）。
2. **有失败调用的配置不参与达标判定** —— `_money` 里 `comparable: false`，
   `money_drop_pct_*` 置 `null`，`dod2_pass_60pct_money` 不采信它。

### 该渠道的推理控制参数兼容性（实测）

| 模型 | 参数 | 结果 |
|---|---|---|
| `deepseek-v4.1-flash` | `reasoning_effort: none` | ✅ 接受（推理量下降，但未清零） |
| `qwen3.8-flash` | `enable_thinking: false` | ❌ **HTTP 500**（整档位调用全灭） |
| `qwen3.8-flash` | `reasoning_effort: none` | ❌ **HTTP 500** |
| `glm-5.3` | — | ✅ 正常（推理占输出 97%，极重） |

→ **推理控制参数必须逐模型实测**，不能假设"厂商都支持同一套参数"。
这是 `tests/i12/probe_reasoning_control.py` 存在的理由，现在它有了第二个渠道的对照数据。

---

## DoD② 的达成路径

| 路径 | 依据 | 依赖 |
|---|---|---|
| **货币口径核算** | token 降幅 33% + 轻档单价通常低 5-10 倍 → 货币降幅大概率 ≥60% | 渠道计费单价数据（外部） |
| **I13 微调小模型** | 高频子任务（parse/rank 占 73% 权重）token 大头是推理开销，微调非推理小模型是结构性解法——正是 I13 降 ≥70% 的设计目标 | 训练基础设施 |
| 思考档换小模型 | 质量权衡，超出路由范畴，需质量基准支撑 | I11 基准适配器 |

本基准同时是 I13 的动机证据。

## 复现说明

`last_run.json` 为全量数据；渠道限流（429）由 Provider 退避处理，
偶发失败计入 errors 不中断。单次运行的 glm 输出长度存在方差
（±10% 级），判定以全量单次 + 方向一致性（small 试跑与全量同序：
optimized > reasoning-off > tiered）为准。
