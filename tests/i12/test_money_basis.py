"""货币口径核算的测试（tests/i12/test_money_basis.py）。

覆盖三件事：

1. **官方价目表能加载**，且**覆盖路由里用到的每一个模型** ——
   新增一个档位模型却忘了报价时，这里立刻红（fail-closed：
   缺单价不得按 0 处理，也不做部分核算）。
2. **货币口径降幅**按 `aletheia.providers.pricing` 算出，且与 token 口径**独立**
   （两者不是同一个数 —— 把 token 降幅当货币降幅是本项目明确禁止的）。
3. **`_money` 在缺价模型时报错**，不产出偏小的总额。

真源：`docs/decisions/DEC-2026-11-03-i12-cost-basis.md`（主判据 = 货币口径 ≥60%）
"""

from __future__ import annotations

import json

import pytest
from tests.i12.cost_benchmark import DEFAULT_PRICING, HEAVY, _money

from aletheia.providers.pricing import (
    PricingError,
    load_pricing,
    reduction_ratio,
)
from aletheia.providers.provider import (
    DEFAULT_TIER_EXTRAS,
    DEFAULT_TIERS,
    CostLedger,
    LedgerEntry,
    Usage,
)


def _entry(model: str, tier: str, prompt: int, completion: int) -> LedgerEntry:
    return LedgerEntry(
        ts=0.0,
        model=model,
        task_tier=tier,
        usage=Usage(
            prompt_tokens=prompt,
            completion_tokens=completion,
            reasoning_tokens=0,
            total_tokens=prompt + completion,
        ),
        latency_ms=1,
    )


def _run(entries: list[LedgerEntry]) -> dict:
    led = CostLedger()
    for e in entries:
        led.record(e)
    return {"_ledger": led, "total_tokens": sum(e.usage.total_tokens for e in entries)}


def test_official_pricing_table_loads_and_is_not_the_example() -> None:
    pricing = load_pricing(DEFAULT_PRICING)
    assert pricing.currency == "CNY"
    assert pricing.version
    assert not pricing.source.upper().startswith("EXAMPLE")


def test_official_pricing_covers_every_model_used_by_the_router() -> None:
    """★ 路由里用到的每个模型都必须有单价 —— 新增档位模型时这里会红。"""
    pricing = load_pricing(DEFAULT_PRICING)
    used = set(DEFAULT_TIERS.values()) | {HEAVY}
    missing = sorted(used - set(pricing.prices))
    assert not missing, f"官方价目表缺少这些模型的单价：{missing}"


def test_extras_referenced_models_are_priced_too() -> None:
    """`DEFAULT_TIER_EXTRAS` 里的模型也在路由里出现（关推理开关的那些）。"""
    pricing = load_pricing(DEFAULT_PRICING)
    used = set(DEFAULT_TIERS.values()) | set(DEFAULT_TIER_EXTRAS.keys()) | {HEAVY}
    missing = sorted(used - set(pricing.prices))
    assert not missing, f"官方价目表缺少这些模型的单价：{missing}"


def test_money_drop_is_computed_independently_of_token_drop() -> None:
    """货币降幅与 token 降幅是**两个数** —— 这里用构造数据把它们拉开。

    基线：全走 glm-5.2（贵）；优化：多数调用走 deepseek-flash（便宜）。
    token 上只降一点点，但货币上降很多 —— 这正是"token 只是下界"的具体含义。
    """
    pricing = load_pricing(DEFAULT_PRICING)

    baseline = _run([_entry(HEAVY, "planning", 1000, 1000)])
    optimized = _run(
        [
            _entry("deepseek-flash", "parse_assist", 1000, 1000),
            _entry("deepseek-flash", "rank", 1000, 1000),
        ]
    )
    runs = {
        "single_model": baseline,
        "tiered": optimized,
        "optimized": optimized,
        "tiered_reasoning_off": optimized,
    }
    out = _money(runs, pricing)

    assert out["currency"] == "CNY"
    assert out["pricing_version"] == pricing.version
    # 基线成本 = 1000×¥8/1e6 + 1000×¥28/1e6 = ¥0.036
    assert out["total"]["single_model"] == pytest.approx(0.036, rel=1e-6)
    # 优化成本 = 2 × (1000×¥2/1e6 + 1000×¥8/1e6) = ¥0.02
    assert out["total"]["optimized"] == pytest.approx(0.02, rel=1e-6)
    assert out["money_drop_pct_optimized"] == pytest.approx(44.44, abs=0.01)
    assert out["dod2_pass_60pct_money"] is False


def test_money_refuses_to_report_when_a_model_is_unpriced() -> None:
    """缺价模型 → 报错，不产出偏小的总额（部分核算最危险）。"""
    pricing = load_pricing(DEFAULT_PRICING)
    runs = {
        "single_model": _run([_entry("some-unpriced-model", "planning", 10, 10)]),
        "tiered": _run([_entry("some-unpriced-model", "planning", 10, 10)]),
        "optimized": _run([_entry("some-unpriced-model", "planning", 10, 10)]),
        "tiered_reasoning_off": _run([_entry("some-unpriced-model", "planning", 10, 10)]),
    }
    with pytest.raises(PricingError):
        _money(runs, pricing)


def test_money_returns_empty_without_pricing() -> None:
    """不带价目表时不产出 money 段（而不是产出一段假的 0）。"""
    runs = {
        "single_model": _run([]),
        "tiered": _run([]),
        "optimized": _run([]),
        "tiered_reasoning_off": _run([]),
    }
    assert _money(runs, None) == {}


def test_reduction_ratio_is_monotonic_in_cheaper_models() -> None:
    """便宜的模型占比越高，货币降幅越大 —— 方向性自检（防止算反）。"""
    pricing = load_pricing(DEFAULT_PRICING)
    all_heavy = _run([_entry(HEAVY, "planning", 1000, 1000)])
    half_light = _run(
        [_entry(HEAVY, "planning", 500, 500), _entry("deepseek-flash", "rank", 500, 500)]
    )
    assert (
        reduction_ratio(pricing and _breakdown(all_heavy, pricing), _breakdown(half_light, pricing))
        > 0
    )


def _breakdown(run: dict, pricing) -> object:
    from aletheia.providers.pricing import currency_cost

    return currency_cost(run["_ledger"], pricing)


def test_official_price_table_is_valid_json_and_has_no_extra_top_level_keys() -> None:
    """价目表结构受约束 —— 防止有人往里塞临时字段（如本地覆盖价）。"""
    raw = json.loads(DEFAULT_PRICING.read_text(encoding="utf-8"))
    extra = set(raw) - {"_comment", "currency", "source", "version", "prices"}
    assert not extra, f"价目表出现未登记的顶层字段：{sorted(extra)}"
