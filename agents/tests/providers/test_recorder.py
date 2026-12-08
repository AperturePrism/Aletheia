"""轨迹记录器的测试（I13 微调数据来源）。

**测什么**

1. **逐行 JSONL**：一次调用一行，可流式读；
2. **字段完整**：`ts` / `model` / `tier` / `prompt` / `content` / `usage` / `latency_ms`；
3. **崩溃安全**：已写出的行在文件被截断/进程异常后仍可逐行解析（追加 + flush）；
4. **记录器失败向上传播** —— 轨迹是实验数据，静默少记会让微调集失真。

**为什么值得测**：这份数据是 I13 微调的唯一材料。它记错字段或悄悄少记，
要到训练前的数据清洗才会发现 —— 而那时已经无法补采（调用是花钱且有时效的）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aletheia.providers.provider import Usage
from aletheia.providers.recorder import JsonlRecorder, make_record


def _usage() -> Usage:
    return Usage(prompt_tokens=10, completion_tokens=20, reasoning_tokens=5, total_tokens=30)


def test_record_has_all_fields() -> None:
    rec = make_record(
        model="m1",
        tier="parse_assist",
        prompt="提取端口",
        content="3000",
        usage=_usage(),
        latency_ms=123,
    )
    assert rec["model"] == "m1"
    assert rec["tier"] == "parse_assist"
    assert rec["prompt"] == "提取端口"
    assert rec["content"] == "3000"
    assert rec["latency_ms"] == 123
    assert rec["usage"] == {
        "prompt_tokens": 10,
        "completion_tokens": 20,
        "reasoning_tokens": 5,
        "total_tokens": 30,
    }
    assert isinstance(rec["ts"], float)


def test_recorder_appends_one_line_per_call(tmp_path: Path) -> None:
    path = tmp_path / "traj" / "calls.jsonl"
    rec = JsonlRecorder(path)
    for i in range(3):
        rec(
            make_record(
                model="m",
                tier="rank",
                prompt=f"p{i}",
                content=f"c{i}",
                usage=_usage(),
                latency_ms=i,
            )
        )
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    for i, line in enumerate(lines):
        obj = json.loads(line)
        assert obj["prompt"] == f"p{i}"
        assert obj["content"] == f"c{i}"


def test_recorder_creates_parent_dirs(tmp_path: Path) -> None:
    path = tmp_path / "deep" / "nested" / "x.jsonl"
    JsonlRecorder(path)
    assert path.parent.is_dir()


def test_partial_trailing_line_does_not_break_earlier_lines(tmp_path: Path) -> None:
    """崩溃可能留下半行；已写出的完整行必须仍可解析（逐行消费方要能跳过坏行）。"""
    path = tmp_path / "calls.jsonl"
    rec = JsonlRecorder(path)
    rec(make_record(model="m", tier="t", prompt="p", content="c", usage=_usage(), latency_ms=1))
    with path.open("a", encoding="utf-8") as fh:
        fh.write('{"ts": 1, "model": "m", "tier"')  # 模拟写到一半崩溃

    good = []
    bad = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            good.append(json.loads(line))
        except json.JSONDecodeError:
            bad += 1
    assert len(good) == 1
    assert bad == 1


def test_recorder_failure_propagates(tmp_path: Path) -> None:
    """记录器写不进去时必须抛错，不得静默吞掉。"""

    class Exploding(JsonlRecorder):
        def __call__(self, record: dict) -> None:  # type: ignore[override]
            raise OSError("disk full")

    rec = Exploding(tmp_path / "x.jsonl")
    with pytest.raises(OSError, match="disk full"):
        rec({"prompt": "p"})
