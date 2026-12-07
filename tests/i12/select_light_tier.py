#!/usr/bin/env python3
"""轻档选型实验：在真实渠道上量「哪些轻档模型真的既便宜、又不啰嗦」。

**为什么需要这个实验**

`docs/decisions/DEC-2026-12-07-i12-cost-verdict.md` 算出来的事实是：
DoD② 的降幅**天花板**（把轻档成本当 0）只有 61.83% —— 60% 悬在天花板之下，
而不可约的部分是重档（27% 权重，贡献基线成本的 38–45%）。

要抬高天花板，只能换**既便宜又不啰嗦**的轻档模型：

* "便宜"由**厂商官方价**决定（查得到，写在 `pricing.official.json` 里）；
* "不啰嗦"**必须实测** —— 本次实测里，该渠道的 `glm-5.3-flash` 在 rank 任务上
  **821 token/次、98% 是推理**：它只是便宜，并不轻。

所以本脚本量三件事（都在真实渠道上跑）：
1. 每个候选轻档模型在 **rank / parse** 两个机械档位上的 token 画像与失败率；
2. 用官方价算出的**每次调用成本**；
3. 把该候选放进「分级路由」后，**预测的货币降幅与天花板**。

**输出是证据，不是结论**：预测值基于"其他配置不变"，真实降幅仍需全量基准确认
（`tests/i12/cost_benchmark.py`）。

用法：

```bash
ALETHEIA_LLM_KEY=... ALETHEIA_LLM_BASE=... python tests/i12/select_light_tier.py \\
    --models deepseek-v4.1-flash,glm-5.3-flash,glm-5.3-flashx,mimo-v2.6-flash,minimax-m3.1-flash \\
    --out tests/i12/light_tier_selection.json
```

**fail-closed**：候选模型若不在官方价目表里 → **直接报错**（不按 0 计价）。
这不是刁难 —— 没有官方价的模型，它的"便宜"无从核对。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve()
sys.path.insert(0, str(_HERE.parents[2] / "agents" / "src"))
sys.path.insert(0, str(_HERE.parents[2]))  # 仓库根：为了 import tests.i12.cost_benchmark

from tests.i12.cost_benchmark import DEFAULT_PRICING, build_workload  # noqa: E402 —— 同上

from aletheia.providers.pricing import load_pricing  # noqa: E402 —— 需先补 sys.path
from aletheia.providers.provider import CostLedger, OpenAICompatProvider  # noqa: E402 —— 同上

#: 机械档位的任务（rank + parse_assist）—— 轻档只该干这些活。
MECHANICAL_TIERS = ("rank", "parse_assist")

#: 全量基准的变体数（与 `cost_benchmark.py` 默认一致）—— 投影时用它算轻档调用数。
FULL_BENCHMARK_VARIANTS = 5

#: 已归档的全量运行（提供基线成本与重档成本，用于预测降幅）。
BASELINE_REPORT = Path(__file__).resolve().parent / "last_run_2026-12-07_trae.json"


def measure(
    model: str,
    workload: list[tuple[str, str]],
    base: str,
    key: str,
    extras: dict | None,
) -> dict:
    """在真实渠道上跑一个负载，返回 token 画像与失败数。"""
    ledgers: dict[str, CostLedger] = {}
    providers: dict[str, OpenAICompatProvider] = {}
    for tier, _ in workload:
        if tier not in ledgers:
            led = CostLedger()
            ledgers[tier] = led
            providers[tier] = OpenAICompatProvider(base, key, ledger=led, task_tier=tier)

    errors = 0
    samples = 0
    t0 = time.monotonic()
    for tier, prompt in workload:
        try:
            providers[tier].chat(prompt, model=model, max_tokens=1024, extras=extras)
            samples += 1
        except Exception as exc:  # noqa: BLE001 —— 选型实验要容忍单次失败并计数
            errors += 1
            print(f"  [{model}] {tier} 失败: {exc}", file=sys.stderr)
            time.sleep(2)
    elapsed = time.monotonic() - t0

    prompt_tokens = sum(e.usage.prompt_tokens for led in ledgers.values() for e in led.entries)
    completion_tokens = sum(
        e.usage.completion_tokens for led in ledgers.values() for e in led.entries
    )
    reasoning_tokens = sum(
        e.usage.reasoning_tokens for led in ledgers.values() for e in led.entries
    )
    total = prompt_tokens + completion_tokens
    return {
        "model": model,
        "calls": len(workload),
        "samples": samples,
        "errors": errors,
        "elapsed_s": round(elapsed, 1),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "reasoning_tokens": reasoning_tokens,
        "total_tokens": total,
        "tokens_per_call": round(total / samples, 1) if samples else None,
        "reasoning_share_pct": round(reasoning_tokens * 100 / completion_tokens, 1)
        if completion_tokens
        else None,
    }


def cost_of(profile: dict, price_in: float, price_out: float) -> float:
    """按官方价算一次负载的货币成本。"""
    return (
        profile["prompt_tokens"] * price_in + profile["completion_tokens"] * price_out
    ) / 1_000_000.0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="轻档模型选型实验（真实渠道）")
    ap.add_argument("--models", required=True, help="候选模型，逗号分隔")
    ap.add_argument("--variants", type=int, default=2, help="每档位变体数（默认 2）")
    ap.add_argument(
        "--reasoning-effort",
        default=None,
        help='关推理的参数（JSON，如 {"reasoning_effort":"none"}）',
    )
    ap.add_argument("--pricing", type=Path, default=DEFAULT_PRICING)
    ap.add_argument(
        "--out", type=Path, default=Path(__file__).with_name("light_tier_selection.json")
    )
    args = ap.parse_args(argv)

    base = os.environ.get("ALETHEIA_LLM_BASE", "https://token.sensenova.cn/v1")
    key = os.environ.get("ALETHEIA_LLM_KEY")
    if not key:
        print("ALETHEIA_LLM_KEY 未设置", file=sys.stderr)
        return 2

    pricing = load_pricing(args.pricing)
    extras = json.loads(args.reasoning_effort) if args.reasoning_effort else None

    # 机械档位的负载（rank + parse_assist）
    workload = [(t, p) for t, p in build_workload(args.variants) if t in MECHANICAL_TIERS]

    # 基线与重档成本来自已归档的全量运行（不重跑）
    baseline = None
    if BASELINE_REPORT.exists():
        baseline = json.loads(BASELINE_REPORT.read_text(encoding="utf-8"))

    models = [m.strip() for m in args.models.split(",") if m.strip()]
    missing = [m for m in models if m not in pricing.prices]
    if missing:
        print(
            f"以下候选模型在官方价目表里没有单价：{missing}\n"
            f"  价目表：{pricing.source}@{pricing.version}\n"
            "  ★ 没有官方价就没有可核对的'便宜'——请先补价（不放行按 0 计价）。",
            file=sys.stderr,
        )
        return 1

    results = []
    for model in models:
        print(f"== 探测 {model} …", file=sys.stderr)
        profile = measure(model, workload, base, key, extras)
        price = pricing.prices[model]
        profile["money"] = round(
            cost_of(profile, price.prompt_per_mtok, price.completion_per_mtok), 6
        )
        profile["money_per_call"] = (
            round(profile["money"] / profile["samples"], 8) if profile["samples"] else None
        )
        profile["official_price"] = {
            "prompt_per_mtok": price.prompt_per_mtok,
            "completion_per_mtok": price.completion_per_mtok,
        }
        results.append(profile)

    # 预测：把该候选当作 parse+rank 两个轻档时的货币降幅与天花板
    projections = []
    if baseline:
        money = baseline.get("money") or {}
        base_total = (money.get("total") or {}).get("single_model")
        heavy_model = ((baseline.get("routing") or {}).get("heavy_model")) or "glm-5.3"
        heavy_cost = ((money.get("by_model") or {}).get("tiered") or {}).get(heavy_model)
        for profile in results:
            if not profile["samples"]:
                continue
            # 轻档在**全量基准**里承担 parse+rank 两个档位：
            #   每档位调用数 = 变体(5) × 权重(4) = 20 → 两个档位共 40 次。
            #   （用全量的 5 变体，与 `cost_benchmark.py` 的默认负载一致；
            #     本次选型实验自己的变体数只影响"每次调用的画像"，不影响投影。）
            light_calls = 2 * 4 * FULL_BENCHMARK_VARIANTS
            light_cost = profile["money_per_call"] * light_calls
            if base_total and heavy_cost is not None:
                tiered = heavy_cost + light_cost
                projections.append(
                    {
                        "model": profile["model"],
                        "light_cost": round(light_cost, 6),
                        "projected_tiered_total": round(tiered, 6),
                        "projected_drop_pct": round((1 - tiered / base_total) * 100, 2),
                        "ceiling_pct": round((1 - heavy_cost / base_total) * 100, 2),
                        "light_calls_in_full_benchmark": light_calls,
                    }
                )

    report = {
        "channel": {"base_url": base, "api_key_in_report": False},
        "workload": {
            "tiers": list(MECHANICAL_TIERS),
            "variants": args.variants,
            "calls_per_model": len(workload),
        },
        "reasoning_extras": extras,
        "pricing": {
            "source": pricing.source,
            "version": pricing.version,
            "currency": pricing.currency,
        },
        "baseline_report": str(BASELINE_REPORT.name) if baseline else None,
        "profiles": results,
        "projections": projections,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"\n{'模型':26s} {'tok/次':>8s} {'推理占比':>8s} {'¥/次':>10s} {'预测降幅':>8s}")
    for profile, projection in zip(results, projections + [None] * len(results), strict=False):
        proj = projection["projected_drop_pct"] if projection else None
        print(
            f"{profile['model']:26s} {profile['tokens_per_call'] or 0:8.1f} "
            f"{profile['reasoning_share_pct'] or 0:7.1f}% {profile['money_per_call'] or 0:10.6f} "
            f"{proj if proj is not None else '-':>8}"
        )
    print(f"\n已写出：{args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
