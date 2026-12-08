# i13 —— 轨迹收集（微调数据）

> 目的：为 I13 的「高频子任务（parse_assist / rank）微调小模型」收集**真实的输入输出对**。

---

> **★ 2026-12-08 裁定：本目录的方向已变更。**
> 项目负责人决定 **云端为主，不做本地部署/微调**（`DEC-2026-12-08-i13-cloud-first.md`）。
> 本目录保留为**决策证据与度量工具**：留出集 + 评测器仍用于**云端模型选型**；
> 本地模型相关脚本与结果（`--backend mlx`、`local_qwen3_*.json`）**不再维护**。

## 1. 为什么要留痕

I13 的 DoD 是「高频子任务降本 ≥70% **且质量不降**」。解法是微调小模型，
而微调需要**真实任务分布**的输入输出对。

此前 `Provider.chat()` 返回后 prompt 与 content 就消失了 —— 没有轨迹，
就只能拿评测集的合成 prompt 去微调，而那会偏离真实分布。

## 2. 怎么采

轨迹记录器挂在 `OpenAICompatProvider` 上（`agents/src/aletheia/providers/recorder.py`）：

```bash
# 任何走 Provider 的调用都可以带 --record（目前使用方：成本基准）
ALETHEIA_LLM_KEY=... python tests/i12/cost_benchmark.py \
  --record tests/i13/trajectories_<日期>.jsonl ...
```

每行一条 JSON：

| 字段 | 内容 |
|---|---|
| `ts` | epoch 秒（与 `CostLedger` 同口径） |
| `model` / `tier` | 实际模型与任务档位 |
| `prompt` | **实际发给模型的文本** |
| `content` | 模型输出 |
| `usage` | prompt / completion / reasoning / total |
| `latency_ms` | 往返延迟 |

**格式选择 JSONL 的理由**：逐行追加（崩溃时已写出的行仍有效）、可流式读
（清洗不必整文件入内存）、每行自带元信息（可与成本账本对齐）。

## 3. 失败语义

记录器抛错时**向上传播**，不在 Provider 里吞掉 —— 轨迹是实验数据，
"悄悄少记几条"会让微调集与真实调用对不上，而这一点在训练前发现不了。

## 4. 当前状态

| 项 | 状态 |
|---|---|
| 记录器 | ✅ 已实现并测试（`agents/tests/providers/test_recorder.py`，5 个用例） |
| 接线 | ✅ `cost_benchmark.py --record` |
| 首批数据 | 🟡 `trajectories_seed.jsonl` —— **本地文件，不入库**（`.gitignore`）。`--small` 规模 88 条，按档位 parse 32 / rank 32 / analysis 16 / planning 8，零失败。不入库的理由：轨迹含 prompt 原文，真实会话采集会带实验室目标，而 `docs/09` §8.3 禁止提交真实目标信息 |
| 真实会话采集 | ✅ **已打通（2026-12-08）**：`run-session.py --agent`（LLM 规划 → 确定性拓扑 → Agent 选工具 → 证据入图 → 上下文装配 → 轨迹记录）。实测 5 任务会话：4 DONE（各带证据）+ 1 SKIPPED（报告角色无工具，诚实上报） |
| 质量口径（"质量不降"） | ✅ **已定案**：`DEC-2026-12-08-i13-quality-basis.md`（选项 A：非劣效 −3pp） |
| 留出集 | ✅ **已构造**（2026-12-08）：`heldout.jsonl` —— parse_assist **407** / rank **212**（要求各 ≥200）。来源：`labs/bizlogic/observations_20261208.json` 的 **361 条真实靶场观测** |
| 微调 | ⛔ **阻塞**：本机无 GPU |

## 4.1 留出集怎么来的（可复现）

```bash
# 1) 起靶场（纯 Python，仅回环）
python labs/bizlogic/app.py &

# 2) 采集真实观测（参数矩阵：用户 × 订单 × 端点 × 金额）
python tests/i13/collect_lab_observations.py --rounds 40
#   → labs/bizlogic/observations_<date>.json（361 条）

# 3) 构造留出集（规则抽取金标准 + 按实验室切分）
python tests/i13/build_heldout.py --labs labs --out tests/i13/heldout.jsonl
```

**金标准由规则产生，不由模型产生**（被评测者不能给自己出标准答案）：

| 档位 | 输入 | 金标准 |
|---|---|---|
| parse_assist | 观测的 `body_prefix` | 规则抽取的字段值（owner / status / requested_by） |
| rank | 观测背景 + 六类候选 + **优先级规则** | 按 prompt 里给出的规则排序 |

> **更正（2026-12-08）**：`M8`/`08` **没有**定义 BL1–BL6 的利用优先级。
> 最初把我们的排序标注成"来自文档"是错的，已改：优先级规则现在**写在 prompt 里**，
> 金标准由"给定规则"唯一确定 —— 否则测的是"模型能否猜中我们的偏好"，不是一个可复现的指标。

**不足即失败**（退出码 3）：缺口不编造、不用合成数据补 —— 那和"没测"一样，只是更贵。

### 三条路径的对比实验（2026-12-08 起）

| 路径 | 模型 | 命令 |
|---|---|---|
| A 云端轻档 | deepseek-v4.1-flash / mimo | `--tiers-json ... --out tests/i13/baseline.json` |
| A' 云端重档 | glm-5.3（质量上限） | `--tiers-json '{"parse_assist":"glm-5.3","rank":"glm-5.3",...}'` |
| B 本地零样本 | Qwen3-1.7B-4bit（mlx） | `--backend mlx --mlx-model mlx-community/Qwen3-1.7B-4bit` |

**判定规则**：若本地零样本与云端轻档的差距在 **−3pp** 以内 → **不需要训练**；
若本地明显落后而云端达标 → 用云端，同样不需要训练；只有两者都不达标才考虑 C（微调）。

#### ⚠️ 重大更正（2026-12-08）：原留出集不合法，此前结论作废

**发现**：原 `heldout.jsonl`（619 条）是**变体重复**堆出来的 ——
按结构模式归一后，parse_assist 只有 **5 个独立模式**、rank 只有 **9 个**，
最大重复 81–82 次。这违反 `DEC-2026-12-08-i13-quality-basis` 的样本独立性要求。

**证据**：4B 在同一份 rank 集上分段准确率为 **31.67% → 98.33% → 100% → 100%**
（前 60 条多样、后 152 条近乎重复），总分 80.19% 是重复样本抬出来的。

**处置**：
- `build_heldout.py` 改为**按结构模式限流**（`--max-per-pattern`，默认 3），
  不再是"文本去重"；
- 重建后：**parse 21 条 / 7 个模式，rank 26 条 / 10 个模式** ——
  **远低于 ≥200 条的要求**，脚本以退出码 3 如实报告缺口；
- 因此下列历史数字**全部作废**，不得引用。

**扩充后的上限**（已加入未认证/404/缺参数/类型错误/重复兑换等请求）：
parse **7 个模式 / 21 条**，rank **15 个模式 / 32 条** —— 合计 53 条。
**这套靶场产不出 200 个独立模式**（rank 的模式数 = 端点 × 状态码，封顶约 15）。

因此规模问题升级为**判据层面的决策**：
`docs/decisions/DEC-2026-12-08-i13-heldout-size.md`（PENDING，选项 A 降样本量 / B 扩来源 / C 换判据）。

#### 历史结果（作废，仅留档）

> **下表基于不合法的 619 条样本集，已作废 —— 不要引用。**

| 模型 | parse_assist（407） | rank（212） | 合计 |
|---|---|---|---|
| **Qwen3-1.7B-4bit（本地零样本）** | 95.09% | **0.0%** | 62.5% |
| **Qwen3-4B-Instruct-2507-4bit（本地零样本）** | **100%** | **80.19%** | 93.2% |
| 云端轻档（deepseek-flash / mimo） | **100%** | **77.36%** | 92.2% |

> **公平性说明**：云端基线为提速把 `max_tokens` 限到 128，而 deepseek/mimo 是**推理型**模型——
> 额度可能被思考 token 吃掉、从而低估其成绩。4B 是**非推理**模型，128 足够输出答案，
> 不受此影响。因此"4B rank 80.19% vs 云端 77.36%"这一比较**对云端不利**，
> 正在用 512 token 跑子集复核（结果出来后更新本表）。

**1.7B 的失败模式（值得记住）**：
- rank 212 条里 **164 条把 BL1 排第一** —— 完全无视 prompt 里给的优先级规则；
- parse 的 20 条错例**全部**是把 `requested_by`（alice）当成 `owner`（bob）——
  不是格式问题，是把相邻字段看混。

**4B 的结论**：指令遵循能力跨过了阈值（rank 0% → 80.2%，parse 95→100%）。
在当前留出集上，**4B 的 rank 与云端轻档相当甚至更高**（80.19% vs 77.36%），parse 同为 100%。

**所以"必须微调"不成立**：本地 4B 零样本已达到（甚至略优于）当前路由的质量水平。
但要注意本留出集的局限：单一靶场（bizlogic）、规则生成的金标准、分布较窄 ——
结论适用范围是"这两类机械活 + 这类观测"，不是通用能力。

### 评测器（`evaluate.py`）

```bash
# 冻结基线（微调前必须跑一次并归档）
ALETHEIA_LLM_KEY=... python tests/i13/evaluate.py   --tiers-json '{"parse_assist":"deepseek-v4.1-flash","rank":"mimo-v2.6-flash",...}'   --out tests/i13/baseline.json
```

打分：parse 归一化后精确匹配；rank 抽取 `BLx` 序列并与金标准**逐位相等**（顺序错一位即错）。
20 条冒烟（2026-12-08）：parse 100% / rank 87.5% —— 唯一的 miss 是模型没按给定规则排序，
属真实测量而非打分器缺陷。

## 4.2 云端选型（严格集 53 条，2026-12-08 起）

裁定云端为主后，本目录的用途变为**云端模型选型**：同一份严格留出集上比较候选模型。

| 候选（parse / rank） | parse（21） | rank（32） | 结论 |
|---|---|---|---|
| **deepseek-v4.1-flash / deepseek-v4.1-flash** | **100%** | **96.88%** | ✅ **推荐**（两档同款，少一个模型依赖） |
| mimo-v2.6-flash / mimo-v2.6-flash | 100% | 84.38% | rank 落后 12.5pp |
| glm-5.3-flash / glm-5.3-flash | — | — | 跳过：推理开销大，机械活上过慢 |

**推荐映射**（渠道配置里用 `--tiers-json` 注入，不改代码里的 `DEFAULT_TIERS`）：

```json
{"planning":"glm-5.3","analysis":"glm-5.3",
 "parse_assist":"deepseek-v4.1-flash","rank":"deepseek-v4.1-flash",
 "default":"deepseek-v4.1-flash"}
```

> 32 条 rank 样本下，1 条 = 3.1pp；96.88% vs 84.38% 的差距是 4 条样本。
> 方向明确但**统计功效弱** —— 若后续扩大留出集，应重测确认。

> 严格集只有 53 条（7/15 个独立模式）—— 这些百分比是**小样本**结果，
> 用于"候选之间谁更好"的相对比较，不得当作绝对质量结论。
> 规模问题见 `DEC-2026-12-08-i13-heldout-size.md`。

## 5. 隐私与入库

**轨迹不入库**（`.gitignore` 的 `tests/i13/trajectories_*.jsonl`）。理由有两条：

1. **含 prompt 原文** —— 真实会话采集时会带实验室目标地址，而 `docs/09` §8.3
   禁止提交真实目标信息（示例目标请用 RFC 5737 文档网段 `192.0.2.0/24`）；
2. **实验数据体积会增长** —— 入库会把仓库变成数据仓库。

轨迹里的 `prompt` 是**发往模型的文本**。真实会话采集时，
它必须取自 **Privacy Gateway 处理之后**的形态 —— 与出站请求一致，
不得额外落盘未脱敏的原始值（`docs/09` R7）。

> 本仓库此前若干测试文件里硬编码了实验室 IP（`10.40.23.191`），
> 2026-12-08 起**新增内容**一律使用文档网段；存量文件在后续清理中处理。
