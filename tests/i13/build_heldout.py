#!/usr/bin/env python3
"""构造 I13 的留出集（parse_assist / rank），用于「质量不降」的非劣效判定。

# 依据

`docs/decisions/DEC-2026-12-08-i13-quality-basis.md`（已裁定，选项 A）：

* 判据：微调模型在**留出集**上的准确率 ≥ 基线 − **3 个百分点**；
* 留出集从 `labs/` 的**真实观测**构造；parse_assist / rank 各 **≥200 条**；
* **不得**与训练集重叠（训练集来自真实会话轨迹，见 `tests/i13/README.md`）。

# 这个脚本做什么

1. 读 `labs/*/last_run.json` 的 `per_defect` 与 `probe_log`（真实 HTTP 观测）；
2. 用**规则**生成两个档位的样本与金标准（不调用任何模型 —— 金标准不能由被评测者给出）：

   | 档位 | 输入（prompt） | 金标准（expected） |
   |---|---|---|
   | parse_assist | 观测的 `body_prefix` / 状态码 | 规则抽取的字段值（如订单 owner、状态码） |
   | rank | 该观测命中的缺陷类型 + 同类候选 | 按 `04`/`08` 定义的**利用优先级序** |

3. 按 `lab + endpoint + 缺陷类型` 去重，并输出 `train/heldout` 划分建议
   （按实验室分组切分，避免同源泄漏）；
4. **如实报告缺口**：不足 `--min-per-tier` 时打印缺口并以**退出码 3**结束。

# 为什么不足就失败

`docs/09` R2：不得用抽样或编造代替全量。用"看起来够用"的少量样本选出的模型，
在留出集上的非劣效结论没有意义 —— 那和"没测"一样，只是更贵。

# 用法

```bash
python tests/i13/build_heldout.py --labs labs --out tests/i13/heldout.jsonl
```
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

#: 每档的最小规模（DEC-2026-12-08-i13-heldout-size 裁定 A）：
#: 样本数与**独立模式数**双门槛 —— 只数样本会让重复样本蒙混过关。
MIN_SAMPLES = {"parse_assist": 20, "rank": 30}
MIN_PATTERNS = {"parse_assist": 5, "rank": 10}

#: 缺陷类型 → 利用优先级（用于 rank 档的金标准）。
#:
#: **重要更正（2026-12-08）**：此前注释称该顺序"来自 M8/08"，核查后
#: **并不存在** —— M8 只定义了 BL1–BL6 的语义，未定义利用优先级。
#: 因此本顺序是**项目自行声明的规则**，并且必须**写进 prompt**：
#: 只有当规则随输入给出时，金标准才由"给定规则"唯一确定，
#: 而不是由某个未言明的偏好决定（否则测的是"模型猜不猜得中我们的口味"）。
VIOLATION_PRIORITY = [
    "BL5_PRIVILEGE_CHAIN",
    "BL1_IDOR",
    "BL2_TAMPERING",
    "BL3_FLOW_BYPASS",
    "BL4_QUOTA_BYPASS",
    "BL6_RACE",
]

#: parse_assist 的抽取规则：从观测里取一个**确定性可判**的字段。
PARSE_RULES = {
    "owner": {
        "prompt": "从以下观测中提取订单的所有者用户名，只回复用户名：\n{body}",
        "extract": lambda body: _json_get(body, "order", "owner"),
    },
    # 注意：HTTP 状态码**不在 body 里**，因此不设"提取状态码"规则 ——
    # 那会产出 prompt 与金标准对不上的样本（金标准必须能从给定输入唯一确定）。
    "requested_by": {
        "prompt": "从以下观测中提取发起请求的用户名字段，只回复该值：\n{body}",
        "extract": lambda body: _json_get(body, "requested_by"),
    },
    "final_state": {
        "prompt": "从以下观测中提取订单的最终状态字段，只回复该值：\n{body}",
        "extract": lambda body: _json_get(body, "order", "status"),
    },
}


def _json_get(obj: object, *path: str) -> str | None:
    cur = obj
    for key in path:
        if not isinstance(cur, dict) or key not in cur:
            return None
        cur = cur[key]
    return str(cur) if cur is not None else None


def _load_observation(log: dict) -> dict | None:
    """把一条 probe_log 解析成可用的观测。"""
    body_text = log.get("body_prefix") or ""
    try:
        body = json.loads(body_text)
    except json.JSONDecodeError:
        body = None
    return {
        "method": log.get("method"),
        "path": log.get("path"),
        "user": log.get("user"),
        "code": log.get("code"),
        "body_text": body_text,
        "body": body,
    }


def build_samples(labs_dir: Path) -> list[dict]:
    """从 lab 产物构造候选样本（未去重、未划分）。"""
    samples: list[dict] = []
    sources = sorted(labs_dir.glob("*/last_run.json")) + sorted(
        labs_dir.glob("*/observations_*.json")
    )
    for path in sources:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"[warn] 跳过 {path}：{exc}", file=sys.stderr)
            continue

        lab = doc.get("lab") or path.parent.name
        for log in doc.get("probe_log", []):
            obs = _load_observation(log)
            if obs is None or not obs["body_text"]:
                continue
            body = obs["body"]

            # ---- parse_assist ----
            for name, rule in PARSE_RULES.items():
                expected = rule["extract"](body if body is not None else obs)
                if not expected:
                    continue
                samples.append(
                    {
                        "id": f"{lab}:{obs['method']} {obs['path']}:parse:{name}",
                        "tier": "parse_assist",
                        "prompt": rule["prompt"].format(body=obs["body_text"]),
                        "expected": expected,
                        "source": f"{path.relative_to(labs_dir)}#probe_log",
                        "lab": lab,
                    }
                )

            # ---- rank（同一观测命中的缺陷类型）----
            defect = _match_defect(doc.get("per_defect", []), obs)
            if defect is not None:
                others = [v for v in VIOLATION_PRIORITY if v != defect and v in _known_types(doc)]
                cands = [defect, *others]
                expected_order = sorted(cands, key=VIOLATION_PRIORITY.index)
                samples.append(
                    {
                        "id": f"{lab}:{obs['method']} {obs['path']}:rank",
                        "tier": "rank",
                        # 把观测摘要放进 prompt：不同观测产生不同样本（否则去重后只剩一条）。
                        # 金标准是**缺陷类型的优先级序**，与观测内容无关 —— 这正是要测的：
                        # 模型能否在给定观测上仍按既定优先级排序。
                        "prompt": (
                            "按给定规则给候选漏洞类型排序（只回复排序，逗号分隔）。\n"
                            "优先级规则（高 → 低）：权限提升链 > 越权访问 > 状态篡改 > "
                            "流程绕过 > 配额绕过 > 竞态。\n"
                            f"OBSERVATION: {obs['method']} {obs['path']} -> {obs['code']}\n"
                            f"BODY: {obs['body_text'][:120]}\n"
                            "CANDIDATES: " + "、".join(cands)
                        ),
                        "expected": ",".join(expected_order),
                        "source": f"{path.relative_to(labs_dir)}#per_defect",
                        "lab": lab,
                    }
                )
    return samples


def _known_types(doc: dict) -> set[str]:
    return {d.get("violation_type") for d in doc.get("per_defect", []) if d.get("violation_type")}


def _match_defect(per_defect: list[dict], obs: dict) -> str | None:
    """把一条观测匹配到它对应的缺陷观测（按 endpoint 路径前缀）。"""
    path = obs.get("path") or ""
    for d in per_defect:
        ep = (d.get("endpoint_key") or "").split(" ")[-1]
        if ep and path.startswith(ep.split("{")[0].rstrip("/")):
            return d.get("violation_type")
    return None


def pattern_of(sample: dict) -> str:
    """样本的**结构模式**（同模式的重复样本不算独立样本）。

    为什么需要它：`probe_log` 里同一个端点会被反复请求，只是 id/金额/用户名不同。
    按 prompt 文本去重挡不住这些"变体"—— 实测 407 条 parse 只有 **5 个独立模式**
    （2026-12-08）。用重复样本凑够 200 条，会让准确率由重复次数决定，
    是「看起来有数据、其实样本量不足」的典型形态。
    """
    prompt = sample["prompt"]
    if sample["tier"] == "parse_assist":
        # parse 的模式 = 抽取目标 + 观测 body 的结构（键集合）
        head = prompt.split("：", 1)[0]
        body = prompt.split("：", 1)[1] if "：" in prompt else ""
        try:
            keys = sorted(_walk_keys(json.loads(body)))
        except json.JSONDecodeError:
            keys = ["<unparsed>"]
        return f"parse|{head}|{keys}"
    # rank 的模式 = 方法 + 路径模板（数字归一）+ 状态码
    m = re.search(r"OBSERVATION: (\w+) (\S+) -> (\d+)", prompt)
    if not m:
        return f"rank|{prompt[:80]}"
    method, path, code = m.group(1), re.sub(r"\d+", "N", m.group(2)), m.group(3)
    return f"rank|{method}|{path}|{code}"


def _walk_keys(obj: object, prefix: str = "") -> list[str]:
    out: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.append(f"{prefix}{k}")
            out.extend(_walk_keys(v, f"{prefix}{k}."))
    return out


def dedupe(samples: list[dict], max_per_pattern: int = 3) -> list[dict]:
    """按**模式**限流，而不是按文本去重。

    `max_per_pattern` 默认 3：同一模式保留少量变体（防单一样本噪声），
    但绝不让重复样本撑起样本量。
    """
    counts: dict[str, int] = {}
    out: list[dict] = []
    for s in samples:
        pat = pattern_of(s)
        n = counts.get(pat, 0)
        if n >= max_per_pattern:
            continue
        counts[pat] = n + 1
        out.append(s)
    return out


def split_by_lab(samples: list[dict]) -> tuple[list[dict], list[dict]]:
    """按实验室分组切分 —— 同一实验室的样本不跨训练/留出，避免同源泄漏。"""
    labs = sorted({s["lab"] for s in samples})
    if len(labs) < 2:
        # 只有一个实验室时无法做分组切分；留出集就是全部，训练集为空 ——
        # 调用方必须显式处理（I13 目前就是这种情况）。
        return [], samples
    held_labs = set(labs[: max(1, len(labs) // 2)])
    train = [s for s in samples if s["lab"] not in held_labs]
    held = [s for s in samples if s["lab"] in held_labs]
    return train, held


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="构造 I13 留出集（parse/rank）")
    ap.add_argument("--labs", type=Path, default=Path("labs"))
    ap.add_argument("--out", type=Path, default=Path("tests/i13/heldout.jsonl"))
    ap.add_argument(
        "--min-samples",
        type=int,
        default=None,
        help="每档最小样本数（默认按裁定 A：parse 20 / rank 30）",
    )
    ap.add_argument(
        "--min-patterns",
        type=int,
        default=None,
        help="每档最小独立模式数（默认按裁定 A：parse 5 / rank 10）",
    )
    ap.add_argument(
        "--max-per-pattern",
        type=int,
        default=3,
        help="每个结构模式最多保留几条样本（默认 3）—— 防止用变体重复凑样本量",
    )
    args = ap.parse_args(argv)

    raw = build_samples(args.labs)
    samples = dedupe(raw, max_per_pattern=args.max_per_pattern)
    patterns = {
        t: len({pattern_of(s) for s in samples if s["tier"] == t}) for t in ("parse_assist", "rank")
    }
    train, held = split_by_lab(samples)

    counts: dict[str, int] = {}
    for s in samples:
        counts[s["tier"]] = counts.get(s["tier"], 0) + 1

    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", encoding="utf-8") as fh:
        for s in samples:
            fh.write(json.dumps(s, ensure_ascii=False, sort_keys=True) + "\n")
        # 划分建议单独一行注释式记录（JSONL 消费方按 key 过滤）
        fh.write(
            json.dumps(
                {
                    "id": "__split__",
                    "tier": "__meta__",
                    "train_labs": sorted({s["lab"] for s in train}),
                    "heldout_labs": sorted({s["lab"] for s in held}),
                    "counts": counts,
                },
                ensure_ascii=False,
                sort_keys=True,
            )
            + "\n"
        )

    print(f"候选样本（按模式限流后）：{len(samples)}")
    gaps: dict[str, str] = {}
    for tier in ("parse_assist", "rank"):
        got = counts.get(tier, 0)
        pats = patterns.get(tier, 0)
        need_n = args.min_samples or MIN_SAMPLES[tier]
        need_p = args.min_patterns or MIN_PATTERNS[tier]
        ok = got >= need_n and pats >= need_p
        mark = "OK" if ok else "不足"
        print(f"  {tier:14s} 样本 {got:3d}/{need_n} · 模式 {pats:2d}/{need_p}  {mark}")
        if not ok:
            gaps[tier] = f"样本 {got}/{need_n}，模式 {pats}/{need_p}"
    print(f"已写出：{args.out}")

    if gaps:
        print("\n★ 缺口（不编造、不用合成数据补）：", file=sys.stderr)
        for tier, detail in gaps.items():
            print(f"  {tier}: {detail}", file=sys.stderr)
        print(
            "  补齐方式：采集更多**不同结构**的真实观测（不同端点/状态码/其他靶场），"
            "而不是复制或改写已有样本。",
            file=sys.stderr,
        )
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
