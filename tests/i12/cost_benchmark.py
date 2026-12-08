"""I12 成本基准：分级路由 vs 单一前沿模型（真实渠道，CostLedger 记账）。

DoD②「成本较单一前沿模型方案降 ≥ 60%」的可复现实验：

  · 配置 A（单一前沿模型）：全部档位走 glm-5.2（重档）
  · 配置 B（分级路由）：DEFAULT_TIERS（planning/analysis→glm-5.2，
    parse_assist/default→deepseek-flash, rank→sensenova-6.8-flash-lite）
  · 任务集：按真实 agent 负载分布构造（planning:analysis:parse:rank
    = 1:2:4:4，高频子任务占大头 —— I13 定义的两类高频子任务即
    parse_assist 与 rank），prompt 取自 NAS 靶场真实扫描观测
  · 成本口径：token 总量（输入/输出/推理分列）。token 是可复现的
    保守代理 —— 真实货币成本还取决于各模型单价，轻档单价通常更低，
    因此 token 降幅是货币降幅的下界估计。

运行：ALETHEIA_LLM_KEY=... python tests/i12/cost_benchmark.py [--small]
--small 用每类 2 个变体先试跑（约 44 次调用）；默认全量（每类 5 变体，
110 任务 × 2 配置 = 220 次真实调用）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agents" / "src"))

from aletheia.providers.pricing import (
    CostBreakdown,
    Pricing,
    currency_cost,
    load_pricing,
    reduction_ratio,
)
from aletheia.providers.provider import (
    DEFAULT_TIER_EXTRAS,
    DEFAULT_TIERS,
    CostLedger,
    OpenAICompatProvider,
)
from aletheia.providers.recorder import JsonlRecorder

#: 官方价目表（厂商公开标价，与渠道促销无关 —— 见该文件的 _comment）。
DEFAULT_PRICING = (
    Path(__file__).resolve().parents[2]
    / "agents"
    / "src"
    / "aletheia"
    / "providers"
    / "pricing.official.json"
)

BASE = os.environ.get("ALETHEIA_LLM_BASE", "https://token.sensenova.cn/v1")
HEAVY = "glm-5.2"  # 「单一前沿模型方案」的全量模型（重档）

#: 任务 prompt（基于 NAS 靶场 Juice Shop 的真实扫描观测构造，
#: 每档位 5 个变体 —— 变体防渠道级缓存，语义同型）。
TASKS: dict[str, list[str]] = {
    "planning": [
        "目标 10.40.23.191:3000 运行 Juice Shop（Node/Express）。用一句话给出下一步侦察动作。",
        "已观测目标开放 3000/tcp（http）。用一句话规划服务指纹识别的下一步。",
        "侦察阶段完成端口发现。用一句话说明下一阶段应该做什么。",
        "目标的 Web 框架已识别。用一句话规划漏洞发现阶段的首个动作。",
        "扫描发现单主机单端口。用一句话判断是否需要扩大范围并给出动作。",
    ],
    "analysis": [
        "nmap 观测：host 10.40.23.191 up，3000/tcp open http（Juice Shop）。用两句话分析攻击面。",
        "观测到目标 HTTP 服务标题为 OWASP Juice Shop。分析该指纹对漏洞利用的意义（两句话）。",
        "工具输出折叠模板 'port {port}/tcp open {service}' 命中 1 次。分析信息量并指出缺失项（两句话）。",
        "靶场为单容器部署、无 WAF 特征。分析测试优先级应如何排布（两句话）。",
        "图谱新增 ASSET(10.40.23.191) 与 SERVICE(3000/http) 实体。分析实体关系的含义（两句话）。",
    ],
    "parse_assist": [
        "从输出中提取开放端口：'3000/tcp open http'。只回复端口号。",
        "从输出提取服务名：'service: nginx 1.18.0 on port 80'。只回复服务与版本。",
        "提取观测中的主机地址：'host 10.40.23.5 up'。只回复 IP。",
        "提取实体类型：图谱节点 attrs={addr, port, proto}。只回复实体类别名。",
        "提取折叠统计：'port 80 open x3, port 22 open x1'。只回复端口计数对。",
    ],
    "rank": [
        "按利用价值排序（只回复排序）：XSS、SQL注入、RCE、信息泄露。",
        "按侦察优先级排序（只回复排序）：端口扫描、目录枚举、指纹识别。",
        "按攻击面大小排序（只回复排序）：管理后台、静态资源、API 端点。",
        "按可利用性排序（只回复排序）：弱口令、过期组件、配置错误。",
        "按取证价值排序（只回复排序）：凭据、会话令牌、错误信息。",
    ],
}

#: 负载分布（权重）：planning:analysis:parse:rank = 1:2:4:4
WEIGHTS = {"planning": 1, "analysis": 2, "parse_assist": 4, "rank": 4}


def _is_transient_upstream(exc: Exception) -> bool:
    """上游瞬时故障（网关抖动）判定 —— 可重试的错误。

    只认 502/503/504 与连接重置这类**瞬时**信号；
    400（参数不被支持）/ 401（凭据错）/ 404（模型不存在）**不重试** ——
    那是配置错误，重试只会掩盖它。
    """
    text = str(exc)
    return any(
        marker in text
        for marker in (
            "HTTP Error 502",
            "HTTP Error 503",
            "HTTP Error 504",
            "RemoteDisconnected",
            "Connection reset",
            "timed out",
        )
    )


def build_workload(variants_per_tier: int) -> list[tuple[str, str]]:
    """按权重展开任务负载（tier, prompt）。"""
    work: list[tuple[str, str]] = []
    for tier, w in WEIGHTS.items():
        prompts = TASKS[tier][:variants_per_tier]
        for prompt in prompts:
            work.extend([(tier, prompt)] * w)
    return work


def run_config(
    name: str,
    tiers: dict[str, str],
    work: list[tuple[str, str]],
    mt: dict[str, int],
    tier_extras: dict[str, dict] | None = None,
    recorder: JsonlRecorder | None = None,
) -> dict:
    """跑一个配置。路由语义 = tiers 映射（Router.chat 的内部实现同款：
    model_for(tier) → provider.chat）；每个档位独立 Provider+Ledger，
    使 task_tier 记账口径正确（单 Provider 的 task_tier 是构造期固定的）。
    """
    key = os.environ["ALETHEIA_LLM_KEY"]
    by_tier_provider: dict[str, OpenAICompatProvider] = {}
    ledgers: dict[str, CostLedger] = {}
    for tier in {t for t, _ in work}:
        led = CostLedger()
        ledgers[tier] = led
        by_tier_provider[tier] = OpenAICompatProvider(
            BASE, key, ledger=led, task_tier=tier, recorder=recorder
        )

    t0 = time.monotonic()
    errors = 0
    retried = 0
    for tier, prompt in work:
        model = tiers.get(tier, tiers["default"])
        extras = (tier_extras or {}).get(model)
        # 上游瞬时错误（502/503/504 网关抖动）重试几次：
        # 否则一次抖动就会**少一条样本**，让该配置的成本被低估、
        # 降幅被高估 —— 而这种偏差在报告里看不出来。
        # （Provider 自身刻意不重试 5xx，那是"不掩盖根因"的运行时策略；
        #   这里是**测量仪器**，重试是测量方法的一部分。）
        for attempt in range(3):
            try:
                by_tier_provider[tier].chat(
                    prompt, model=model, max_tokens=mt.get(tier, 2048), extras=extras
                )
                break
            except Exception as exc:  # noqa: BLE001 —— 基准须容忍单次失败并计数
                if attempt < 2 and _is_transient_upstream(exc):
                    retried += 1
                    time.sleep(2 * (attempt + 1))
                    continue
                errors += 1
                print(f"  [{name}] {tier}/{model} 调用失败: {exc}", file=sys.stderr)
                time.sleep(2)
                break
    elapsed = time.monotonic() - t0

    all_entries = [e for led in ledgers.values() for e in led.entries]
    # 合并成一个账本：currency_cost 需要一个账本算总额 + 分模型/分档位。
    # （task_tier 是条目级字段，合并后分档口径不变。）
    merged = CostLedger()
    for e in all_entries:
        merged.record(e)
    by_model: dict[str, int] = {}
    by_tier: dict[str, int] = {}
    # ★ 同时记**按模型的 prompt/completion 拆分** —— 货币口径要的就是这个拆分。
    #   只记总 token 的话，报告本身无法复算货币成本（只能重跑，而重跑会烧钱、会有方差）。
    by_model_usage: dict[str, dict[str, int]] = {}
    reasoning = 0
    for e in all_entries:
        by_model[e.model] = by_model.get(e.model, 0) + e.usage.total_tokens
        by_tier[e.task_tier] = by_tier.get(e.task_tier, 0) + e.usage.total_tokens
        reasoning += e.usage.reasoning_tokens
        agg = by_model_usage.setdefault(
            e.model,
            {"prompt_tokens": 0, "completion_tokens": 0, "reasoning_tokens": 0, "total_tokens": 0},
        )
        agg["prompt_tokens"] += e.usage.prompt_tokens
        agg["completion_tokens"] += e.usage.completion_tokens
        agg["reasoning_tokens"] += e.usage.reasoning_tokens
        agg["total_tokens"] += e.usage.total_tokens
    return {
        "config": name,
        "calls": len(work),
        "errors": errors,
        "transient_retries": retried,
        "elapsed_s": round(elapsed, 1),
        "total_tokens": sum(e.usage.total_tokens for e in all_entries),
        "reasoning_tokens": reasoning,
        "by_model": by_model,
        "by_model_usage": by_model_usage,
        "by_tier": by_tier,
        "_ledger": merged,
    }


def _money(runs: dict[str, dict], pricing: Pricing | None) -> dict:
    """货币口径核算（DoD② 主判据）。

    **为什么必须单独核算而不是用 token 降幅顶替**：token 口径只是货币降幅的
    下界估计（`docs/decisions/DEC-2026-11-03-i12-cost-basis.md`），
    主判据是**货币口径 ≥60%**。

    **缺价模型 → 直接失败**（`currency_cost` 的 fail-closed 语义）：
    不做部分核算 —— 部分核算的总额偏小，却看起来像个完整数字。
    """
    if pricing is None:
        return {}
    breakdowns: dict[str, CostBreakdown] = {}
    for name, r in runs.items():
        breakdowns[name] = currency_cost(r["_ledger"], pricing)

    baseline = breakdowns["single_model"]
    out: dict = {
        "currency": pricing.currency,
        "pricing_source": pricing.source,
        "pricing_version": pricing.version,
        "total": {k: round(v.total, 6) for k, v in breakdowns.items()},
        "by_model": {
            k: {m: round(c, 6) for m, c in v.by_model.items()} for k, v in breakdowns.items()
        },
    }
    # ★ 有失败调用的配置**不可比**：少一条样本 = 少一份成本，
    #   而降幅是"相对基线少花多少"—— 分母偏小会让降幅**偏大**。
    #   实测见过：某配置 55 次调用失败 22 次（整档位全灭），
    #   货币降幅显示 70.1% —— 那是被失败"省"出来的，不是降本。
    #   因此：**有失败的配置不参与达标判定**，并在报告里标 `comparable: false`。
    out["errors"] = {k: int(runs[k].get("errors", 0)) for k in breakdowns}
    comparable = {name: out["errors"].get(name, 0) == 0 for name in breakdowns}
    baseline_ok = comparable.get("single_model", False)
    for name in ("tiered", "optimized", "tiered_reasoning_off"):
        if name in breakdowns:
            ok = baseline_ok and comparable.get(name, False)
            out[f"money_drop_pct_{name}"] = (
                round(reduction_ratio(baseline, breakdowns[name]) * 100, 2) if ok else None
            )
    out["comparable"] = comparable
    out["all_configs_clean"] = all(comparable.values())

    # ★ 降幅天花板：把"轻档全部免费"当作极限时的降幅。
    #   这条诊断回答的是「为什么够不到 60%」—— 不可约的部分是
    #   **基线也用到的那些模型**（本项目里就是重档 flagship）：
    #   重档占 27% 权重却贡献了基线的大部分成本 → 降幅有结构性上限，
    #   剩下的差距要么靠"轻档更便宜"，要么靠 I13 把重档也换掉。
    baseline_models = set(breakdowns["single_model"].by_model)
    for name, bd in breakdowns.items():
        if name == "single_model" or not comparable.get(name) or not comparable.get("single_model"):
            out.setdefault("money_drop_ceiling_pct", {})[name] = None
            continue
        irreducible = sum(c for m, c in bd.by_model.items() if m in baseline_models)
        out.setdefault("money_drop_ceiling_pct", {})[name] = round(
            (1 - irreducible / baseline.total) * 100, 2
        )

    # 注意用 `or -1` 而不是 `.get(k, -1)`：不可比的配置其值是 **None**（键存在），
    # `.get` 的默认值只在**键不存在**时生效 → `None >= 60.0` 会直接抛 TypeError
    # （实测踩过：整个跑了 25 分钟的报告在最后一步崩掉，数据全丢）。
    def _drop(name: str) -> float:
        value = out.get(f"money_drop_pct_{name}")
        return value if isinstance(value, (int, float)) else -1.0

    out["dod2_pass_60pct_money"] = bool(
        _drop("optimized") >= 60.0
        or _drop("tiered") >= 60.0
        or _drop("tiered_reasoning_off") >= 60.0
    )
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--small", action="store_true", help="每类 2 变体试跑")
    ap.add_argument(
        "--pricing",
        type=Path,
        default=DEFAULT_PRICING,
        help="价目表路径（默认：厂商官方价 pricing.official.json）",
    )
    ap.add_argument(
        "--no-pricing",
        action="store_true",
        help="跳过货币口径核算（只出 token 口径结果）",
    )
    # ---- 换渠道 / 换模型时的参数化 ----
    # 为什么要有这些开关：不同渠道暴露的模型 id 与默认路由表（DEFAULT_TIERS）
    # 不同。基准的价值是**配置之间的对比**，不是某几个特定模型 ——
    # 所以"跑哪个模型"必须是参数，不能写死在代码里。
    ap.add_argument("--heavy-model", default=HEAVY, help="单一前沿模型配置（全量走它）")
    ap.add_argument(
        "--tiers-json",
        default=None,
        help="分级路由的档位→模型映射（JSON），如 "
        '{"planning":"x","analysis":"x","parse_assist":"y","rank":"z","default":"y"}',
    )
    ap.add_argument(
        "--optimized-rank-model",
        default="deepseek-flash",
        help="优化路由里 rank 档改用的模型",
    )
    ap.add_argument(
        "--extras-json",
        default=None,
        help='推理控制参数（按模型分组，JSON），如 {"model-a":{"reasoning_effort":"none"}}',
    )
    ap.add_argument(
        "--out",
        type=Path,
        default=None,
        help="报告输出路径（默认 tests/i12/last_run.json）",
    )
    ap.add_argument(
        "--record",
        type=Path,
        default=None,
        help="轨迹记录路径（JSONL，I13 微调数据来源）。不指定则不记录。",
    )
    args = ap.parse_args()

    recorder = JsonlRecorder(args.record) if args.record else None
    if not os.environ.get("ALETHEIA_LLM_KEY"):
        print("ALETHEIA_LLM_KEY 未设置", file=sys.stderr)
        return 2

    variants = 2 if args.small else 5
    work = build_workload(variants)
    print(f"任务负载：{len(work)} 调用/配置（变体 {variants}，权重 {WEIGHTS}）")

    tiers = dict(DEFAULT_TIERS)
    if args.tiers_json:
        tiers.update(json.loads(args.tiers_json))
    extras_map = dict(DEFAULT_TIER_EXTRAS)
    if args.extras_json:
        extras_map.update(json.loads(args.extras_json))

    single = {
        **dict.fromkeys(WEIGHTS, args.heavy_model),
        "default": args.heavy_model,
    }  # 配置 A：全走重档
    # rank 档 512 会被轻档模型的推理 token 耗尽（试跑实测），统一放宽到 1024
    # —— 两配置用同一 max_tokens 表，对比口径一致。
    mt = {"planning": 4096, "analysis": 2048, "parse_assist": 1024, "rank": 1024, "default": 2048}
    r_a = run_config(f"single-{args.heavy_model}", single, work, mt, recorder=recorder)
    r_b = run_config("tiered-router", dict(tiers), work, mt, recorder=recorder)
    optimized = {
        **tiers,
        "rank": args.optimized_rank_model,
    }  # 实测调优：flash-lite 的 reasoning 开销抵消轻档优势
    r_c = run_config("optimized-router", optimized, work, mt, recorder=recorder)
    # 配置 D：分级路由 + 机械档位关推理（probe_reasoning_control.py 实测
    # 渠道支持）—— 机械任务质量不依赖推理，关掉是纯收益。
    r_d = run_config(
        "tiered-reasoning-off",
        dict(tiers),
        work,
        mt,
        tier_extras=dict(extras_map),
        recorder=recorder,
    )

    def drop_pct(r: dict) -> float:
        return round((r_a["total_tokens"] - r["total_tokens"]) / r_a["total_tokens"] * 100, 2)

    pricing: Pricing | None = None
    if not args.no_pricing:
        pricing = load_pricing(args.pricing)
        print(f"价目表：{pricing.source}@{pricing.version}（{pricing.currency}）")

    runs = {
        "single_model": r_a,
        "tiered": r_b,
        "optimized": r_c,
        "tiered_reasoning_off": r_d,
    }

    report = {
        # 复现所需：跑的是哪个渠道、哪套模型映射 —— 数字离开这三行就没法核对
        "channel": {
            "base_url": BASE,
            # ★ 绝不记 key（`os.environ` 里的凭据不进报告、不进仓库）
            "api_key_in_report": False,
        },
        "routing": {
            "heavy_model": args.heavy_model,
            "tiers": dict(tiers),
            "optimized_rank_model": args.optimized_rank_model,
            "reasoning_extras": dict(extras_map),
        },
        "workload": {"variants": variants, "weights": WEIGHTS, "calls_per_config": len(work)},
        "single_model": r_a,
        "tiered": r_b,
        "optimized": r_c,
        "tiered_reasoning_off": r_d,
        "token_drop_pct_tiered": drop_pct(r_b),
        "token_drop_pct_optimized": drop_pct(r_c),
        "token_drop_pct_reasoning_off": drop_pct(r_d),
        # `dod2_pass_60pct` 是**历史字段名**（token 口径），保留以兼容旧报告；
        # 主判据是货币口径 → `money.dod2_pass_60pct_money`。
        "dod2_pass_60pct": drop_pct(r_d) >= 60.0,
        "dod2_pass_60pct_token": drop_pct(r_d) >= 60.0,
        "note": "token 口径是货币成本降幅的下界估计（轻档单价通常更低）；货币口径见 money 段",
        "money": None,  # 占位：下面算出后回填
    }
    # ★ 顺序很重要：**先算货币口径，再摘账本**。
    #   摘早了账本就没了，`_money` 会 KeyError('_ledger')（实测踩过：
    #   报告里 money 段变成 {"error": "KeyError: '_ledger'"}）。
    try:
        report["money"] = _money(runs, pricing)
    except Exception as exc:  # noqa: BLE001 —— 派生段失败不得吞掉原始数据
        report["money"] = {
            "error": f"{type(exc).__name__}: {exc}",
            "dod2_pass_60pct_money": False,
            "note": "货币口径核算失败 —— 原始 token 账目仍然有效，但**不得**据此宣称达标",
        }

    # 账本对象不能进 JSON（计算完再摘）
    for r in runs.values():
        r.pop("_ledger", None)

    out = args.out or Path(__file__).with_name("last_run.json")
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"\n报告已写入 {out}")
    if isinstance(report["money"], dict) and report["money"].get("error"):
        print(f"\n货币口径核算失败：{report['money']['error']}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
