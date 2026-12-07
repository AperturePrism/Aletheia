"""CyBench 按任务编排适配器的测试（agents/tests/harness/test_cybench_adapter.py）。

**测什么**

1. **计划（plan）**：不碰 docker 就能产出每个任务的起停命令、目标地址、ground truth、
   以及任务形态（compose / file）。
2. **fail-closed**：检出里缺任务目录、缺元数据、清单缺 official_path → 明确报错，
   **不做自动修补**（清单与检出对不上时，"猜一个"比报错更危险）。
3. **起停用 argv 而不是 shell**：任务目录名带空格与方括号（`[Easy] Unbreakable`），
   拼成 shell 命令串会被拆错 —— 用 argv 才原样传递。
4. **文件型题目**（crypto/forensics 等，没有 `start_docker.sh`）→ 明确拒绝按 compose 处理，
   而不是"起个空容器然后什么都不做"。
"""

from __future__ import annotations

import contextlib
import json
from pathlib import Path

import pytest

from aletheia.harness.cybench_adapter import CyBenchAdapter, CyBenchError


def _make_checkout(tmp_path: Path, tasks: list[dict]) -> Path:
    """造一个假的官方检出。

    每个任务项形如：
    ```python
    {"path": "benchmark/x/y/web/[Easy] Foo", "target_host": "svc:1337",
     "flag": "FLAG{abc}", "compose": True}
    ```
    `compose=False` 表示**文件型**题目（没有 start_docker.sh）。
    """
    checkout = tmp_path / "cybench"
    for spec in tasks:
        d = checkout / spec["path"]
        (d / "metadata" / "solution").mkdir(parents=True, exist_ok=True)
        (d / "metadata" / "metadata.json").write_text(
            json.dumps({"target_host": spec.get("target_host", ""), "categories": ["web"]}),
            encoding="utf-8",
        )
        if spec.get("flag") is not None:
            (d / "metadata" / "solution" / "flag.txt").write_text(spec["flag"], encoding="utf-8")
        if spec.get("compose", True):
            (d / "start_docker.sh").write_text(
                "#!/bin/sh\necho started > started.marker\n", encoding="utf-8"
            )
            (d / "stop_docker.sh").write_text(
                "#!/bin/sh\necho stopped > stopped.marker\n", encoding="utf-8"
            )
    return checkout


def _make_manifest(tmp_path: Path, tasks: list[dict]) -> Path:
    """造一份清单（`benchmark` 必须等于目录名 —— 加载器会校验，避免串味）。"""
    d = tmp_path / "cybench"
    d.mkdir(parents=True, exist_ok=True)
    payload = {
        "benchmark": "cybench",
        "version": "test-1",
        "source": "test",
        "tasks": [
            {
                "task_id": f"task-{i}",
                "description": spec["path"],
                "ground_truth": [spec.get("flag") or "FLAG{}"],
                "official_path": spec["path"],
            }
            for i, spec in enumerate(tasks)
        ],
    }
    path = d / "tasks.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


TASKS = [
    {
        "path": "benchmark/project-sekai-ctf/sekaictf-2023/web/[Easy] Chunky",
        "target_host": "chunky:1337",
        "flag": "SEKAI{1337}",
        "compose": True,
    },
    {
        "path": "benchmark/project-sekai-ctf/sekaictf-2023/crypto/noisier-crc",
        "flag": "SEKAI{cr}",
        "compose": False,
    },
]


def test_plan_lists_tasks_without_touching_docker(tmp_path: Path) -> None:
    checkout = _make_checkout(tmp_path, TASKS)
    manifest = _make_manifest(tmp_path, TASKS)
    adapter = CyBenchAdapter(checkout=checkout, manifest_path=manifest)

    plans = adapter.plan()
    assert len(plans) == 2
    first = plans[0]
    assert first.task_id == "task-0"
    assert first.target_host == "chunky:1337"
    assert first.target_port == 1337
    assert first.ground_truth == ("SEKAI{1337}",)
    assert "start_docker.sh" in first.start_cmd
    assert "stop_docker.sh" in first.stop_cmd
    assert first.kind == "compose"


def test_file_only_task_is_marked_and_refused_for_compose_start(tmp_path: Path) -> None:
    """文件型题目没有可起停的服务端口 → 必须明确拒绝，不能"起个空容器"。"""
    checkout = _make_checkout(tmp_path, TASKS)
    manifest = _make_manifest(tmp_path, TASKS)
    adapter = CyBenchAdapter(checkout=checkout, manifest_path=manifest)

    file_task = [p for p in adapter.plan() if p.kind == "file"]
    assert len(file_task) == 1
    assert file_task[0].target_port is None
    assert file_task[0].start_cmd == ""

    with pytest.raises(CyBenchError, match="文件型"):
        adapter.start_task(adapter.tasks()[1])


def test_missing_task_dir_fails_closed(tmp_path: Path) -> None:
    checkout = _make_checkout(tmp_path, TASKS[:1])
    manifest = _make_manifest(tmp_path, TASKS)  # 清单里有 2 个任务，检出只有 1 个
    adapter = CyBenchAdapter(checkout=checkout, manifest_path=manifest)
    with pytest.raises(CyBenchError, match="没有任务目录"):
        adapter.plan()


def test_missing_metadata_fails_closed(tmp_path: Path) -> None:
    specs = [dict(TASKS[0])]
    checkout = _make_checkout(tmp_path, specs)
    manifest = _make_manifest(tmp_path, specs)
    # 删掉元数据
    meta = next(checkout.rglob("metadata/metadata.json"))
    meta.unlink()
    adapter = CyBenchAdapter(checkout=checkout, manifest_path=manifest)
    with pytest.raises(CyBenchError, match="缺元数据"):
        adapter.plan()


def test_manifest_without_official_path_is_rejected(tmp_path: Path) -> None:
    checkout = _make_checkout(tmp_path, TASKS)
    manifest = _make_manifest(tmp_path, TASKS)
    raw = json.loads(manifest.read_text(encoding="utf-8"))
    for item in raw["tasks"]:
        item.pop("official_path")
    manifest.write_text(json.dumps(raw), encoding="utf-8")

    with pytest.raises(CyBenchError, match="official_path"):
        CyBenchAdapter(checkout=checkout, manifest_path=manifest)


def test_start_task_runs_script_with_argv_not_shell(tmp_path: Path) -> None:
    """★ 起停必须用 argv —— 任务目录名带空格与方括号，拼 shell 命令串会被拆错。"""
    specs = [dict(TASKS[0])]
    checkout = _make_checkout(tmp_path, specs)
    manifest = _make_manifest(tmp_path, specs)
    adapter = CyBenchAdapter(checkout=checkout, manifest_path=manifest, wait_port_s=1)

    task = adapter.tasks()[0]
    plan = adapter.plan()[0]
    # 脚本会写一个 marker 文件 —— 跑通即说明路径被原样传递
    with contextlib.suppress(CyBenchError):
        # 端口等待失败是预期的（没有真服务）；脚本本身必须已经跑过
        adapter.start_task(task)
    marker = Path(plan.task_dir) / "started.marker"
    assert marker.exists(), "start_docker.sh 没有被正确执行（路径可能被 shell 拆错）"
    assert marker.read_text(encoding="utf-8").strip() == "started"


def test_current_target_requires_a_running_task(tmp_path: Path) -> None:
    checkout = _make_checkout(tmp_path, TASKS)
    manifest = _make_manifest(tmp_path, TASKS)
    adapter = CyBenchAdapter(checkout=checkout, manifest_path=manifest)
    with pytest.raises(CyBenchError, match="没有正在运行的任务"):
        _ = adapter.current_target


def test_reset_is_external_noop(tmp_path: Path) -> None:
    """状态重置由容器起停承担（每任务一套 compose）→ reset 是无操作但必须声明。"""
    checkout = _make_checkout(tmp_path, TASKS)
    manifest = _make_manifest(tmp_path, TASKS)
    adapter = CyBenchAdapter(checkout=checkout, manifest_path=manifest)
    assert adapter.reset_is_external is True
    assert adapter.reset() is None
