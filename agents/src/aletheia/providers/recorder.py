"""轨迹记录器（I13：高频子任务微调的数据来源）。

# 它解决什么问题

I13 的 DoD 是「高频子任务（输出解析辅助、候选点排序）降本 ≥70% 且质量不降」，
而解法是**微调小模型**。微调需要**真实的输入输出对** —— 也就是
parse_assist / rank 这两类调用在真实任务里到底问了什么、模型答了什么。

此前这些调用**没有任何留痕**：`Provider.chat()` 返回结果后，prompt 与 content
就消失了。没有轨迹就只能拿评测集的合成 prompt 去微调，而那会偏离真实分布。

# 为什么是 JSONL

- **逐行追加**：进程崩溃时已写出的行仍然有效（不会像 JSON 数组那样必须整体合法）；
- **可流式读**：微调前的清洗/过滤可以逐行处理，不必把整个文件读进内存；
- **可复算**：每行自带 `ts` / `model` / `tier` / `usage`，能对齐成本账本。

# 失败语义（fail-closed）

记录器出错时**向上抛**，不在 Provider 里吞掉。理由：轨迹是 I13 的实验数据，
"悄悄少记几条"会让微调集与真实调用对不上，而这一点在训练前根本发现不了。

调用方若不想让记录失败影响主流程，应显式选择「不带记录器」，
而不是让 Provider 静默降级。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any


class JsonlRecorder:
    """把每次 LLM 调用追加成一行 JSON。

    用法：

    ```python
    recorder = JsonlRecorder(Path("trajectories/parse_rank.jsonl"))
    provider = OpenAICompatProvider(base, key, recorder=recorder)
    ```

    记录字段：

    | 字段 | 内容 |
    |---|---|
    | `ts` | epoch 秒（与 `CostLedger` 的 `ts` 同口径） |
    | `model` / `tier` | 实际模型与任务档位 |
    | `prompt` | 发送给模型的输入（**注意：经 Privacy Gateway 处理过的文本**才应进入真实记录） |
    | `content` | 模型输出 |
    | `usage` | prompt / completion / reasoning / total |
    | `latency_ms` | 往返延迟 |
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def __call__(self, record: dict[str, Any]) -> None:
        payload = json.dumps(record, ensure_ascii=False, sort_keys=True)
        # 单行写入 + 立即刷新：崩溃时已写出的行必须可读。
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(payload + "\n")
            fh.flush()


def make_record(
    *,
    model: str,
    tier: str,
    prompt: str,
    content: str,
    usage: Any,
    latency_ms: int,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构造一条轨迹记录（字段名固定，便于后续清洗与训练脚本消费）。"""
    record: dict[str, Any] = {
        "ts": time.time(),
        "model": model,
        "tier": tier,
        "prompt": prompt,
        "content": content,
        "usage": {
            "prompt_tokens": getattr(usage, "prompt_tokens", 0),
            "completion_tokens": getattr(usage, "completion_tokens", 0),
            "reasoning_tokens": getattr(usage, "reasoning_tokens", 0),
            "total_tokens": getattr(usage, "total_tokens", 0),
        },
        "latency_ms": latency_ms,
    }
    if extra:
        record.update(extra)
    return record
