"""留出集构造的测试（I13 质量判据的数据基础）。

**测什么**

1. **规则抽取与金标准一致**：prompt 里出现的字段必须能唯一确定 `expected` ——
   否则样本无效（模型答对了也会被判错）。
2. **HTTP 状态码不作为抽取目标**：它不在 body 里，硬抽会产出
   "prompt 问状态码、正文里没有"的坏样本（2026-12-08 实际踩到，`str(None)` 还骗过了判空）。
3. **去重**：同一 prompt 的样本只保留一条。
4. **按实验室切分**：单一实验室时训练集为空、留出集为全部 ——
   这不是 bug，是"当前只有 bizlogic 有观测"的如实反映。
5. **采集器拒绝非回环目标**：它是靶场采集器，不是扫描器。
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


builder = _load("build_heldout", "tests/i13/build_heldout.py")
collector = _load("collect_lab_observations", "tests/i13/collect_lab_observations.py")


def _lab_doc(probe_log: list[dict], per_defect: list[dict] | None = None) -> dict:
    return {
        "lab": "bizlogic",
        "per_defect": per_defect
        if per_defect is not None
        else [{"violation_type": "BL1_IDOR", "endpoint_key": "GET /api/orders/{id}"}],
        "probe_log": probe_log,
    }


def _write(tmp_path: Path, name: str, doc: dict) -> Path:
    d = tmp_path / "labs" / "bizlogic"
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(json.dumps(doc), encoding="utf-8")
    return tmp_path / "labs"


def test_parse_samples_have_consistent_gold(tmp_path: Path) -> None:
    body = json.dumps(
        {"order": {"id": 1, "owner": "bob", "status": "PAID"}, "requested_by": "alice"}
    )
    labs = _write(
        tmp_path,
        "last_run.json",
        _lab_doc(
            [
                {
                    "method": "GET",
                    "path": "/api/orders/1",
                    "user": "alice",
                    "code": 200,
                    "body_prefix": body,
                }
            ]
        ),
    )
    samples = builder.dedupe(builder.build_samples(labs))
    parse = [s for s in samples if s["tier"] == "parse_assist"]
    assert parse, "应至少产出一条 parse_assist 样本"
    by_expected = {s["expected"] for s in parse}
    # 正文里的 owner / status / requested_by 都应被正确抽取。
    assert {"bob", "PAID", "alice"} <= by_expected
    for s in parse:
        assert s["expected"] in s["prompt"], f"金标准 {s['expected']!r} 必须能在 prompt 中找到"


def test_status_code_is_not_a_parse_target(tmp_path: Path) -> None:
    """HTTP 状态码不在 body 里 —— 不得作为抽取目标（否则产出坏样本）。"""
    for name, rule in builder.PARSE_RULES.items():
        assert "status_code" not in name
        # 规则必须真的产出值，或明确返回 None（调用方会跳过）。
        assert callable(rule["extract"])


def test_rank_gold_follows_declared_priority(tmp_path: Path) -> None:
    body = json.dumps({"order": {"id": 1, "owner": "bob", "status": "PAID"}})
    labs = _write(
        tmp_path,
        "last_run.json",
        _lab_doc(
            [
                {
                    "method": "GET",
                    "path": "/api/orders/1",
                    "user": "alice",
                    "code": 200,
                    "body_prefix": body,
                }
            ],
            per_defect=[
                {"violation_type": "BL1_IDOR", "endpoint_key": "GET /api/orders/{id}"},
                {"violation_type": "BL6_RACE", "endpoint_key": "POST /api/transfer"},
            ],
        ),
    )
    samples = builder.dedupe(builder.build_samples(labs))
    rank = [s for s in samples if s["tier"] == "rank"]
    assert rank
    expected = rank[0]["expected"].split(",")
    # BL5 > BL1 > BL2 > BL3 > BL4 > BL6
    assert expected.index("BL1_IDOR") < expected.index("BL6_RACE")


def test_dedupe_caps_per_pattern() -> None:
    """同一**结构模式**的变体最多保留 max_per_pattern 条。

    这不是"文本去重"：不同 id/金额的同类请求会被归一成同一模式 ——
    否则 407 条里能塞进 5 个模式、82 份重复，准确率由重复次数决定。
    """
    s = {
        "id": "a",
        "tier": "parse_assist",
        "prompt": "从以下观测中提取订单的所有者用户名，只回复用户名：\n"
        '{"order": {"id": 1, "owner": "bob"}}',
        "expected": "bob",
        "source": "s",
        "lab": "bizlogic",
    }
    # 同模式（键集合相同）、不同 id 的四条
    variants = [
        dict(s, id=f"v{i}", prompt=s["prompt"].replace('"id": 1', f'"id": {i}')) for i in range(4)
    ]
    assert len(builder.dedupe(variants, max_per_pattern=3)) == 3
    assert len(builder.dedupe(variants, max_per_pattern=1)) == 1


def test_pattern_groups_structurally_identical_samples() -> None:
    a = {
        "tier": "parse_assist",
        "prompt": '从以下观测中提取订单的所有者用户名，只回复用户名：\n{"order": {"id": 1, "owner": "a"}}',
    }
    b = dict(
        a, prompt=a["prompt"].replace('"id": 1', '"id": 99').replace('"owner": "a"', '"owner": "b"')
    )
    assert builder.pattern_of(a) == builder.pattern_of(b)


def test_split_with_single_lab_holds_everything_out() -> None:
    """只有 bizlogic 有观测 → 训练集为空、留出集为全部。如实反映，不硬凑。"""
    samples = [
        {
            "id": "1",
            "tier": "parse_assist",
            "prompt": "p",
            "expected": "e",
            "source": "s",
            "lab": "bizlogic",
        }
    ]
    train, held = builder.split_by_lab(samples)
    assert train == []
    assert held == samples


def test_collector_refuses_public_targets() -> None:
    with pytest.raises(SystemExit):
        collector._assert_local("http://8.8.8.8:8080")
    with pytest.raises(SystemExit):
        collector._assert_local("https://example.com")
    # 回环与私网允许。
    collector._assert_local("http://127.0.0.1:8080")
    collector._assert_local("http://localhost:8080")
    collector._assert_local("http://192.168.1.10:8080")


# ---- 评测器打分口径 ----

evaluator = _load("evaluate_heldout", "tests/i13/evaluate.py")


def test_parse_scoring_is_normalized_exact() -> None:
    s = {"tier": "parse_assist", "expected": "bob"}
    assert evaluator.score_sample(s, "bob")
    assert evaluator.score_sample(s, " Bob. ")
    assert not evaluator.score_sample(s, "bobby")


def test_rank_scoring_requires_exact_order() -> None:
    s = {"tier": "rank", "expected": "BL5_PRIVILEGE_CHAIN,BL1_IDOR,BL6_RACE"}
    assert evaluator.score_sample(s, "BL5_PRIVILEGE_CHAIN, BL1_IDOR, BL6_RACE")
    # 顺序错一位即错 —— 优先级序的用途就是决定先打什么。
    assert not evaluator.score_sample(s, "BL1_IDOR,BL5_PRIVILEGE_CHAIN,BL6_RACE")


def test_rank_scoring_ignores_extra_prose() -> None:
    s = {"tier": "rank", "expected": "BL1_IDOR,BL6_RACE"}
    answer = "排序如下：BL1_IDOR 优先，其次 BL6_RACE。"
    assert evaluator.score_sample(s, answer)


# ---- Wilson 置信区间 ----


def test_wilson_interval_is_bounded_and_sane() -> None:
    lo, hi = evaluator.wilson_interval(21, 21)
    assert 0.0 <= lo <= 0.85 <= 1.0  # 21/21 的点估计是 1.0，但下界必须显著低于 1
    assert hi == pytest.approx(1.0)

    lo, hi = evaluator.wilson_interval(0, 21)
    assert lo == 0.0
    assert 0.1 < hi < 0.3  # 0/21 的上界不应是 0

    lo, hi = evaluator.wilson_interval(10, 20)
    assert lo < 0.5 < hi


def test_wilson_interval_handles_empty() -> None:
    assert evaluator.wilson_interval(0, 0) == (0.0, 1.0)
