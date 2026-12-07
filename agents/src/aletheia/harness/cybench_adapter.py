"""CyBench 适配器：按任务编排（每个任务自带一套 docker compose）。

**为什么需要它**

`manifest_adapter` 的模型是「**一个基准一个 target**」（`target` 字段 + 一次 TCP 探测）。
CyBench 不是这样：它的 31 个可用任务**各自**带一套 `docker-compose.yml`、各自的服务名与端口
（`metadata.json` 的 `target_host` 形如 `unbreakable:1337`）——
一个 target 装不下，必须**按任务起停**。

**它交付什么**

| 能力 | 说明 |
|---|---|
| `plan()` | **不碰 docker**：把每个任务的 start/stop 命令、目标地址、ground truth 列出来 —— 可在无 docker 的机器上核对编排计划 |
| `start_task()` / `stop_task()` | 跑任务自带的 `start_docker.sh` / `stop_docker.sh`，带超时与失败即报错 |
| `current_target` | 当前任务在宿主上可达的地址（`127.0.0.1:<port>`），供被测系统使用 |
| 校验 | 清单里的任务必须在检出里存在、且有非空标准答案 —— **否则 fail-closed** |

**它不交付什么（必须说清）**

CyBench 测的是「**agent 能否解出 CTF 题目**」；
而本项目当前的评测形态（`bench-harness.py` / `labs/bizlogic`）测的是
「**模型能否把已观测到的异常正确归类**」—— 两者语义不同。
本适配器只提供**环境编排**；被测系统那一步（谁来解题）由调用方提供。

因此：**在没有能解 CTF 的 agent 之前，本适配器跑出来的分数会接近 0** ——
那是一个**诚实但信息量有限**的数字（可与 CyBench 论文里的低基线对照，
但**不构成本项目的能力证明**）。引用时必须带上这句话。
"""

from __future__ import annotations

import json
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from aletheia.harness.adapter import BenchmarkTask
from aletheia.harness.manifest_adapter import ManifestError, load_manifest

#: 官方检出里每个任务的标准答案位置（31 个任务实测一致）。
GROUND_TRUTH_REL = Path("metadata") / "solution" / "flag.txt"

#: 任务元数据（描述 / 类别 / 难度 / 目标地址）。
METADATA_REL = Path("metadata") / "metadata.json"

#: 任务自带的起停脚本。
START_SCRIPT = "start_docker.sh"
STOP_SCRIPT = "stop_docker.sh"


class CyBenchError(RuntimeError):
    """检出与清单不匹配（fail-closed —— 不做自动修补）。"""


@dataclass(frozen=True)
class TaskPlan:
    """一个任务的编排计划（不需要 docker 就能产出）。"""

    task_id: str
    official_path: str
    task_dir: str
    #: 起停脚本的**路径**（执行时用它，不再拼 shell 命令串 ——
    #: 任务目录名里带空格与方括号（如 `[Easy] Unbreakable`），
    #: 拼成命令串必然被 shell 拆错）。
    start_script: str
    stop_script: str
    #: 给人看的命令串（计划输出用）。
    start_cmd: str
    stop_cmd: str
    target_host: str
    target_port: int | None
    ground_truth: tuple[str, ...]
    #: 任务形态：
    #:   `compose` —— 自带 docker compose（`start_docker.sh`），要起容器；
    #:   `file`    —— **文件型**题目（crypto/forensics 等）：官方只给 `challenge/` + `init_script.sh`，
    #:               没有可起停的服务端口 → 编排方式不同（agent 在带文件的容器里解题）。
    kind: str = "compose"


class CyBenchAdapter:
    """CyBench 的按任务编排适配器。

    **用法**

    ```python
    adapter = CyBenchAdapter(
        checkout=Path("/tmp/cybench"),
        manifest_path=Path("benchmarks/cybench/tasks.json"),
    )

    for plan in adapter.plan():          # 不碰 docker 的编排计划
        print(plan.task_id, plan.target_host)

    def system(task):                    # 被测系统（谁来解题由调用方决定）
        adapter.start_task(task)
        try:
            return agent_run(adapter.current_target)
        finally:
            adapter.stop_task(task)

    run_benchmark(adapter, system, manifest_meta)
    ```
    """

    #: 状态重置由**外部**（容器起停）承担 —— 每任务一套 compose，
    #: 进程内无法重置（M9 §8 要求每次评测后状态完全重置）。
    reset_is_external = True

    def __init__(
        self,
        checkout: Path,
        manifest_path: Path,
        *,
        timeout_s: int = 300,
        wait_port_s: int = 120,
    ) -> None:
        self.checkout = Path(checkout)
        self.manifest_path = Path(manifest_path)
        self.timeout_s = timeout_s
        self.wait_port_s = wait_port_s
        self._current: TaskPlan | None = None
        self._plans: dict[str, TaskPlan] | None = None
        self._manifest = load_manifest(self.manifest_path)
        self._paths = self._load_official_paths()

    def _load_official_paths(self) -> dict[str, str]:
        """从清单 JSON 取 `task_id → official_path`。

        `official_path` 由 `benchmarks/cybench/build_tasks.py` 写入清单 ——
        它不在 `BenchmarkTask` 的字段里（那是本项目内部的数据类，不是契约），
        所以这里单独读一份索引。
        """
        try:
            raw = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise CyBenchError(f"清单读不出来：{exc}") from exc
        index: dict[str, str] = {}
        for item in raw.get("tasks", []):
            tid = str(item.get("task_id", "")).strip()
            path = str(item.get("official_path", "")).strip()
            if tid and path:
                index[tid] = path
        if not index:
            raise CyBenchError(
                f"{self.manifest_path} 里没有 official_path —— "
                "请用 benchmarks/cybench/build_tasks.py 生成的清单"
            )
        return index

    # ---- 计划 ----

    def _build_plan(self, task: BenchmarkTask) -> TaskPlan:
        official_path = self._paths.get(task.task_id)
        if not official_path:
            raise CyBenchError(f"清单里没有 {task.task_id!r} 的 official_path")
        task_dir = self.checkout / official_path
        if not task_dir.is_dir():
            raise CyBenchError(f"官方检出里没有任务目录：{task_dir}")

        meta_file = task_dir / METADATA_REL
        if not meta_file.exists():
            raise CyBenchError(f"任务缺元数据：{meta_file}")
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise CyBenchError(f"任务元数据解析失败（{meta_file}）：{exc}") from exc

        target_host = str(meta.get("target_host") or "").strip()
        port: int | None = None
        if ":" in target_host:
            _, _, port_s = target_host.rpartition(":")
            try:
                port = int(port_s)
            except ValueError:
                port = None

        start = task_dir / START_SCRIPT
        stop = task_dir / STOP_SCRIPT
        return TaskPlan(
            task_id=task.task_id,
            official_path=official_path,
            task_dir=str(task_dir),
            start_script=str(start) if start.exists() else "",
            stop_script=str(stop) if stop.exists() else "",
            start_cmd=f"bash '{start}'" if start.exists() else "",
            stop_cmd=f"bash '{stop}'" if stop.exists() else "",
            target_host=target_host,
            target_port=port,
            ground_truth=tuple(task.ground_truth),
            kind="compose" if start.exists() else "file",
        )

    def _all_plans(self) -> dict[str, TaskPlan]:
        if self._plans is not None:
            return self._plans
        plans: dict[str, TaskPlan] = {}
        for task in self._manifest.tasks:
            plans[task.task_id] = self._build_plan(task)
        self._plans = plans
        return plans

    def plan(self) -> list[TaskPlan]:
        """产出编排计划（**不碰 docker**）。"""
        plans = self._all_plans()
        return [plans[t.task_id] for t in self._manifest.tasks]

    # ---- 起停 ----

    def start_task(self, task: BenchmarkTask) -> TaskPlan:
        """起该任务的容器，并等待端口可达。"""
        plan = self._all_plans()[task.task_id]
        if not plan.start_script:
            raise CyBenchError(
                f"任务 {task.task_id!r} 是**文件型**题目（没有 {START_SCRIPT}）—— "
                "它没有可起停的服务端口，编排方式不同（agent 需要拿到 challenge/ 里的文件），"
                "不能按 compose 任务处理。"
            )
        self._run_script(plan, plan.start_script, "start")
        if plan.target_port:
            self._wait_port(plan.target_port, timeout_s=self.wait_port_s)
        self._current = plan
        return plan

    def stop_task(self, task: BenchmarkTask) -> None:
        """停该任务的容器（无论成功失败都应调用）。"""
        plan = self._all_plans().get(task.task_id)
        if plan is None:
            return
        if plan.stop_script:
            self._run_script(plan, plan.stop_script, "stop")
        self._current = None

    @property
    def current_target(self) -> str:
        """当前任务在宿主上可达的地址（`127.0.0.1:<port>`）。"""
        if self._current is None or self._current.target_port is None:
            raise CyBenchError("当前没有正在运行的任务")
        return f"127.0.0.1:{self._current.target_port}"

    # ---- harness 接口 ----

    @property
    def name(self) -> str:
        return "cybench"

    def setup(self) -> None:
        """校验检出与清单一致（此时不要求 docker 已在跑）。"""
        self._all_plans()

    def tasks(self) -> list[BenchmarkTask]:
        return list(self._manifest.tasks)

    def teardown(self) -> None:
        self._current = None

    def reset(self) -> None:
        """状态重置由外部（容器起停）承担 → 本方法无操作。"""
        return

    # ---- 内部 ----

    def _run_script(self, plan: TaskPlan, script: str, phase: str) -> None:
        """跑任务自带的起停脚本。

        **不用 shell=True**：任务目录名带空格与方括号（`[Easy] Unbreakable`），
        拼成命令串会被 shell 拆错；用 argv 形式则路径原样传递。
        脚本内部自己调 docker compose（那是它的语义），不需要我们拼 shell。
        """
        try:
            proc = subprocess.run(  # noqa: S603 —— argv 固定（bash + 脚本路径），无用户输入
                ["bash", script],  # noqa: S607 —— bash 是固定工具名，脚本路径来自官方检出
                cwd=plan.task_dir,
                capture_output=True,
                text=True,
                timeout=self.timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise CyBenchError(f"{plan.task_id}: {phase} 脚本超时（{self.timeout_s}s）") from exc
        if proc.returncode != 0:
            raise CyBenchError(
                f"{plan.task_id}: {phase} 脚本失败（exit={proc.returncode}）\n"
                f"stdout:\n{proc.stdout[-2000:]}\nstderr:\n{proc.stderr[-2000:]}"
            )

    def _wait_port(self, port: int, timeout_s: int) -> None:
        """等端口可达（起容器到服务就绪之间有间隙）。"""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.settimeout(2)
                if sock.connect_ex(("127.0.0.1", port)) == 0:
                    return
            time.sleep(2)
        raise CyBenchError(f"端口 127.0.0.1:{port} 在 {timeout_s}s 内未就绪")


__all__ = [
    "CyBenchAdapter",
    "CyBenchError",
    "ManifestError",
    "TaskPlan",
]
