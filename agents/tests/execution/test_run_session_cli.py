"""会话入口脚本的测试（`scripts/run-session.py`）。

**为什么值得测**：这个脚本是 beta 的**唯一入口**。它有两个容易错、
且错了会很难发现的地方：

1. **任务图与工具映射必须一致** —— `Plan` 用 `DEFAULT_CHAIN` 建图，
   `Execute` 用 `tool_for(task_id)` 查工具。两处对不上时，表现是
   「有任务就绪但脚本不知道该跑什么」，而那会被误读成编排故障。
2. **停滞必须显式失败** —— `NextReady` 返回空集且还有任务未完成，
   是编排层的静默故障。把它当成功，就是「看起来跑完了」。

本文件只测**纯逻辑**（建图、映射、常量一致性）；真实 gRPC 往返由
`--dry-run` 与手工端到端验证覆盖。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]  # agents/tests/execution/x.py → 仓库根
_SCRIPT = _REPO / "scripts" / "run-session.py"


def _load():
    spec = importlib.util.spec_from_file_location("run_session_script", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclass/枚举解析需要
    spec.loader.exec_module(mod)
    return mod


gen = _load()


def test_chain_ids_are_unique() -> None:
    ids = [tid for tid, _t, _tool, _deps in gen.DEFAULT_CHAIN]
    assert len(ids) == len(set(ids)), f"任务 ID 重复：{ids}"


def test_dependencies_reference_existing_tasks() -> None:
    ids = {tid for tid, _t, _tool, _deps in gen.DEFAULT_CHAIN}
    for tid, _title, _tool, deps in gen.DEFAULT_CHAIN:
        for dep in deps:
            assert dep in ids, f"{tid} 依赖了不存在的任务 {dep}"


def test_no_cycles() -> None:
    """拓扑必须可解（否则 NextReady 永远返回空 = 停滞）。"""
    deps = {tid: set(d) for tid, _t, _tool, d in gen.DEFAULT_CHAIN}
    remaining = dict(deps)
    resolved: set[str] = set()
    while remaining:
        ready = [t for t, d in remaining.items() if d <= resolved]
        assert ready, f"存在循环依赖：{remaining}"
        for t in ready:
            resolved.add(t)
            remaining.pop(t)


def test_tool_for_matches_every_chain_task() -> None:
    for tid, _title, tool, _deps in gen.DEFAULT_CHAIN:
        assert gen.tool_for(tid) == tool


def test_tool_for_rejects_unknown_task() -> None:
    with pytest.raises(KeyError):
        gen.tool_for("t-does-not-exist")


def test_every_tool_has_a_target_param() -> None:
    """每个用到的工具都必须声明目标参数名 —— 否则 Execute 会缺必填参数。"""
    for _tid, _title, tool, _deps in gen.DEFAULT_CHAIN:
        assert tool in gen.TARGET_PARAM, f"{tool} 缺 TARGET_PARAM 映射"


def test_build_graph_links_dependencies() -> None:
    graph = gen.build_graph("sess-test", "192.0.2.10")
    assert graph.session_id == "sess-test"
    by_id = {t.task_id: t for t in graph.tasks}
    assert len(by_id) == len(gen.DEFAULT_CHAIN)
    for tid, _title, _tool, deps in gen.DEFAULT_CHAIN:
        assert list(by_id[tid].depends_on) == list(deps)
    # 每个任务都应带目标说明（可审计）
    assert all("192.0.2.10" in t.objective for t in graph.tasks)
