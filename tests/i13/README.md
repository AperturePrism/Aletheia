# i13 —— 轨迹收集（微调数据）

> 目的：为 I13 的「高频子任务（parse_assist / rank）微调小模型」收集**真实的输入输出对**。

---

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
| 首批数据 | 🟡 `trajectories_seed.jsonl`（`--small` 规模，用于打通链路与验证格式） |
| 真实会话采集 | ⬜ **待办**：`run-session.py` 当前是确定性工具链（无 LLM 调用）；<br>需要把 `ExecutionLoop` 的 Agent 接进会话后才有真实分布 |
| 质量口径（"质量不降"） | ⬜ **未定义**：需在 I13 内定案（参照 `DEC-2026-11-03` 的成本口径做法） |
| 微调 | ⛔ **阻塞**：本机无 GPU |

## 5. 隐私

轨迹里的 `prompt` 是**发往模型的文本**。真实会话采集时，
它必须取自 **Privacy Gateway 处理之后**的形态 —— 与出站请求一致，
不得额外落盘未脱敏的原始值（`docs/09` R7）。
