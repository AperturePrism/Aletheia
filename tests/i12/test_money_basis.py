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
from pathlib import Path

import pytest
from tests.i12.cost_benchmark import DEFAULT_PRICING, HEAVY, _money

from aletheia.providers.pricing import (
    PricingError,
    currency_cost_from_splits,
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


def test_incomparable_config_does_not_claim_the_criterion() -> None:
    """★ 有失败调用的配置**不可比** —— 不得用它宣称达标。

    实测踩过：某配置 55 次调用失败 22 次（整档位全灭），货币降幅显示 70.1%。
    那是**被失败"省"出来的**：少一次调用就少一份成本，降幅的分母偏小 → 降幅偏大。
    """
    pricing = load_pricing(DEFAULT_PRICING)
    baseline = _run([_entry(HEAVY, "planning", 1000, 1000)])
    broken = _run([_entry(HEAVY, "planning", 1000, 1000)])
    runs = {
        "single_model": baseline,
        "tiered": broken,
        "optimized": _run([_entry("deepseek-flash", "rank", 1000, 1000)]),
        "tiered_reasoning_off": _run([_entry("deepseek-flash", "rank", 1000, 1000)]),
    }
    # broken 有 1 次失败
    runs["tiered"]["errors"] = 1
    runs["optimized"]["errors"] = 0
    runs["tiered_reasoning_off"]["errors"] = 0
    runs["single_model"]["errors"] = 0

    out = _money(runs, pricing)
    assert out["comparable"]["tiered"] is False
    assert out["money_drop_pct_tiered"] is None
    assert out["all_configs_clean"] is False


def test_money_drop_is_none_not_crash_when_incomparable() -> None:
    """不可比配置 → `money_drop_pct_*` 是 None，判定逻辑**不得**因 None 崩掉。

    实测踩过：`.get(key, -1)` 在**键存在但值为 None** 时返回 None →
    `None >= 60.0` 直接抛 TypeError，报告组装最后一步崩，25 分钟的原始数据全丢。
    """
    pricing = load_pricing(DEFAULT_PRICING)
    runs = {
        "single_model": _run([_entry(HEAVY, "planning", 1000, 1000)]),
        "tiered": _run([_entry(HEAVY, "planning", 1000, 1000)]),
        "optimized": _run([_entry("deepseek-flash", "rank", 1000, 1000)]),
        "tiered_reasoning_off": _run([_entry("deepseek-flash", "rank", 1000, 1000)]),
    }
    for r in runs.values():
        r["errors"] = 0
    runs["tiered"]["errors"] = 3
    out = _money(runs, pricing)  # 不得抛异常
    assert out["money_drop_pct_tiered"] is None
    # 达标判定只采信**干净**配置（这里是 optimized / reasoning_off），
    # 判定本身必须是布尔值而不是异常 —— 崩在这里就意味着整份报告丢了。
    assert isinstance(out["dod2_pass_60pct_money"], bool)


# ---- 归档报告的可复算性（证据级断言） ----

REPO_ROOT = Path(__file__).resolve().parents[2]  # 仓库根（tests/i12/x.py → parents[2]）
REPORT = REPO_ROOT / "tests" / "i12" / "last_run_2026-12-07_trae.json"
REPORT_RUN1 = REPO_ROOT / "tests" / "i12" / "last_run_2026-12-07_trae_run1.json"
REPORT_MIMO = REPO_ROOT / "tests" / "i12" / "last_run_2026-12-07_trae_mimo.json"


def test_saved_report_money_is_recomputable_from_the_json() -> None:
    """★ 已保存的报告必须**自己**能复算出货币成本 —— 不需要重跑、不需要烧钱。

    这条断言锁住两件事：
    ① 报告里记了按模型的 prompt/completion 拆分（`by_model_usage`）；
    ② 报告里的 `money.total` 与用官方价目表复算的结果一致。
    任何人拿到这个 JSON + 价目表，都能独立核对 DoD② 的数字。
    """
    if not REPORT.exists():
        pytest.skip("尚无归档报告")
    report = json.loads(REPORT.read_text(encoding="utf-8"))
    pricing = load_pricing(DEFAULT_PRICING)
    money = report.get("money")
    assert isinstance(money, dict) and "error" not in money, f"归档报告的 money 段异常：{money}"

    for cfg in ("single_model", "tiered", "optimized", "tiered_reasoning_off"):
        splits = report[cfg]["by_model_usage"]
        recomputed = currency_cost_from_splits(splits, pricing)
        assert recomputed["total"] == pytest.approx(money["total"][cfg], abs=1e-6), cfg
        assert recomputed["by_model"] == pytest.approx(money["by_model"][cfg], abs=1e-6), cfg


def test_second_full_run_is_also_recomputable_and_below_the_target() -> None:
    """★ 第二次全量运行（换最优轻档 `mimo-v2.6-flash`）同样可复算，
    且**同样未达 60%** —— 两次独立运行给出同一个答案。

    这条断言锁住"未达成"这个事实：任何人改动归档报告里的数字（把 55.55 改成 60+），
    这里立刻红。
    """
    if not REPORT_MIMO.exists():
        pytest.skip("尚无归档报告")
    report = json.loads(REPORT_MIMO.read_text(encoding="utf-8"))
    pricing = load_pricing(DEFAULT_PRICING)
    money = report["money"]
    assert "error" not in money

    for cfg in ("single_model", "tiered", "optimized", "tiered_reasoning_off"):
        recomputed = currency_cost_from_splits(report[cfg]["by_model_usage"], pricing)
        assert recomputed["total"] == pytest.approx(money["total"][cfg], abs=1e-6), cfg

    assert money["all_configs_clean"] is True
    assert money["dod2_pass_60pct_money"] is False
    best = max(v for k, v in money.items() if k.startswith("money_drop_pct_") and v is not None)
    assert best < 60.0, f"归档报告的最佳货币降幅变成了 {best}% —— 结论变了就该重写裁定请求"


def test_archived_run1_is_marked_incomparable_not_passed() -> None:
    """★ 第一次全量运行（rank 档整档位 500 失败）必须被标为**不可比**，不得宣称达标。

    那次运行显示 70.1% 的货币降幅 —— 那是**被失败"省"出来的**。
    这条断言是那次事故的防回归锁。
    """
    if not REPORT_RUN1.exists():
        pytest.skip("尚无归档报告")
    report = json.loads(REPORT_RUN1.read_text(encoding="utf-8"))
    money = report.get("money") or {}
    if "comparable" not in money:
        pytest.skip("归档报告为旧格式（无 comparable 段）")
    assert money["comparable"]["tiered"] is False
    assert money["money_drop_pct_tiered"] is None
