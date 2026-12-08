#!/usr/bin/env python3
"""在留出集上评测基线与（未来的）微调模型 —— I13「质量不降」的度量工具。

# 依据

`docs/decisions/DEC-2026-12-08-i13-quality-basis.md`（选项 A）：
微调模型在留出集上的准确率 ≥ **基线 − 3 个百分点**。基线必须在微调开始前**冻结**。

# 它做什么

1. 读 `tests/i13/heldout.jsonl`（parse_assist / rank 样本 + 金标准）；
2. 按档位把每个样本发给当前路由的模型（`DEFAULT_TIERS` 或 `--tiers-json`）；
3. 打分：
   · **parse_assist**：归一化后精确匹配（大小写、标点、空白容忍）；
   · **rank**：抽取回复里的 `BLx` 标记序列，与金标准序列**逐位相等**；
4. 输出每档位准确率、样本数、失败数、token 消耗；写入 `--out`。

# 判分口径为什么这么严

DoD 要的是"质量不降"，不是"看起来差不多"。parse 必须精确匹配一个**确定性字段**
（owner / status / requested_by）；rank 必须与既定优先级序**完全一致** ——
顺序错一位即错，因为优先级序的用途就是决定先打什么。

# 用法

```bash
ALETHEIA_LLM_KEY=... python tests/i13/evaluate.py \
    --tiers-json '{"parse_assist":"deepseek-v4.1-flash","rank":"mimo-v2.6-flash",...}' \
    --out tests/i13/baseline.json            # 冻结基线
# 微调后：同一个命令 + --model-override 指向微调模型
```

**成本提醒**：全量 619 个样本 = 619 次调用。先用 `--limit 20` 验证接线。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_SRC = _REPO / "agents" / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aletheia.providers.pricing import load_pricing  # noqa: E402
from aletheia.providers.provider import (  # noqa: E402
    DEFAULT_TIERS,
    OpenAICompatProvider,
    Router,
)

HELDOUT = Path(__file__).resolve().parent / "heldout.jsonl"

#: 归一化：去掉空白/标点/引号，统一小写（只用于 parse 的精确比对）。
_NORMALIZE_RE = re.compile(r"[\s'\"`.,;:!?，。；：！？]+")


def normalize_answer(text: str) -> str:
    return _NORMALIZE_RE.sub("", text).strip().lower()


def extract_bl_sequence(text: str) -> list[str]:
    """从回复里抽取 `BLx_TYPE` 序列（顺序保留）。"""
    return re.findall(r"BL\d_[A-Z_]+", text.upper())


def score_sample(sample: dict, answer: str) -> bool:
    tier = sample["tier"]
    if tier == "parse_assist":
        return normalize_answer(answer) == normalize_answer(sample["expected"])
    if tier == "rank":
        expected = sample["expected"].split(",")
        return extract_bl_sequence(answer) == expected
    raise ValueError(f"未知档位 {tier!r}")


def load_samples(path: Path, limit: int | None) -> list[dict]:
    samples = [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    samples = [s for s in samples if s.get("tier") in ("parse_assist", "rank")]
    if limit is not None:
        samples = samples[:limit]
    return samples


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="I13 留出集评测（基线 / 微调后）")
    ap.add_argument("--heldout", type=Path, default=HELDOUT)
    ap.add_argument("--out", type=Path, default=Path("tests/i13/baseline.json"))
    ap.add_argument("--limit", type=int, default=None, help="只跑前 N 条（验证接线）")
    ap.add_argument("--tiers-json", default=None)
    ap.add_argument("--model-override", default=None, help="所有档位统一走该模型（微调后用）")
    ap.add_argument("--max-tokens", type=int, default=256)
    args = ap.parse_args(argv)

    base = os.environ.get("ALETHEIA_LLM_BASE")
    key = os.environ.get("ALETHEIA_LLM_KEY")
    if not base or not key:
        print("需要 ALETHEIA_LLM_BASE 与 ALETHEIA_LLM_KEY", file=sys.stderr)
        return 2

    tiers = dict(DEFAULT_TIERS)
    if args.tiers_json:
        tiers.update(json.loads(args.tiers_json))
    if args.model_override:
        tiers = dict.fromkeys(tiers, args.model_override)

    provider = OpenAICompatProvider(base, key)
    router = Router(provider=provider, tiers=tiers)

    samples = load_samples(args.heldout, args.limit)
    if not samples:
        print(f"{args.heldout} 里没有可用样本", file=sys.stderr)
        return 2

    results = []
    errors = 0
    for i, sample in enumerate(samples, 1):
        try:
            out = router.chat(sample["tier"], sample["prompt"])
            answer = getattr(out, "content", "")
            ok = score_sample(sample, answer)
            results.append(
                {
                    "id": sample["id"],
                    "tier": sample["tier"],
                    "ok": ok,
                    "expected": sample["expected"],
                    "answer": answer[:300],
                }
            )
        except Exception as exc:  # noqa: BLE001 —— 单条失败计数，不中断整批评测
            errors += 1
            results.append(
                {"id": sample["id"], "tier": sample["tier"], "ok": False, "error": str(exc)[:200]}
            )
        if i % 20 == 0 or i == len(samples):
            done = len(results)
            ok_n = sum(1 for r in results if r["ok"])
            print(
                f"  [{i}/{len(samples)}] 累计准确率 {ok_n}/{done} = {ok_n / done:.1%}",
                file=sys.stderr,
            )

    by_tier: dict[str, dict[str, int]] = {}
    for r in results:
        b = by_tier.setdefault(r["tier"], {"n": 0, "ok": 0})
        b["n"] += 1
        b["ok"] += 1 if r["ok"] else 0

    pricing = None
    try:
        pricing = load_pricing(_REPO / "agents/src/aletheia/providers/pricing.official.json")
    except Exception:  # noqa: BLE001 —— 价目表缺失不影响准确率结论
        pricing = None

    report = {
        "heldout": str(args.heldout),
        "samples": len(samples),
        "errors": errors,
        "tiers": {
            t: {**v, "accuracy": round(v["ok"] / v["n"], 4) if v["n"] else None}
            for t, v in by_tier.items()
        },
        "routing": tiers,
        "model_override": args.model_override,
        "pricing_version": pricing.version if pricing else None,
        "results": results,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(json.dumps({t: v["accuracy"] for t, v in report["tiers"].items()}, ensure_ascii=False))
    print(f"已写出：{args.out}")
    return 0 if errors == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
