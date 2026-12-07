#!/usr/bin/env python3
"""跑一场完整渗透会话 —— beta 的**入口**。

# 这个脚本补的是什么

在此之前，`ExecutionLoop`（`agents/src/aletheia/execution/loop.py`）
**只在测试里被调用**：系统能「执行单个工具调用」（`IngestService.Execute`）、
能「规划任务图」（`OrchestratorService.Plan`）、能在 WebUI 里看结果，
但**没有任何用户可用的入口把这三件事串起来** —— 也就是说，
没有任何办法"开始一场渗透"。beta 的第一块拼图就是它。

# 它怎么串

```
Plan(任务图) → 循环 { NextReady → Execute(工具) → ReportTaskResult }
```

三件事都走**已经存在的 gRPC**，因此：

* **不需要改契约**（`docs/05` 冻结的那份一个字段没动）；
* **不绕过任何闸门** —— 每个工具调用都经 `IngestService.Execute`，
  它内部按 Scope → Gateway → Sandbox → Ledger 的顺序执行；
* **循环里零 LLM 调用**：任务图由命令行确定性构造（beta 阶段如此；
  LLM 规划器接进来时替换的是"图的来源"，不是循环本身 ——
  `docs/09` R5 / P-2 的要求）。

# 用法

```bash
# 1) 起 daemon（浏览器打开 http://127.0.0.1:7723 看 WebUI）
aleth daemon start --authorization roe.yaml

# 2) 跑一场会话（默认两任务：nmap → httpx，后者依赖前者）
python scripts/run-session.py --target 192.0.2.10

# 3) 只看规划、不执行（验证接线，不需要目标活着）
python scripts/run-session.py --target 192.0.2.10 --dry-run
```

# 退出码

| 码 | 含义 |
|---|---|
| 0 | 全部任务 DONE |
| 1 | 有任务 FAILED，或**停滞**（无就绪任务但仍有未完成任务） |
| 2 | 输入/连接问题（daemon 没起、参数错） |

**停滞必须显式失败**：`NextReady` 返回空集且还有任务未完成，是编排层的
典型静默故障（`execution/loop.py` 模块文档同源）。把它当成功，
就是 `docs/10` §0 最反对的那种"看起来跑完了"。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_SRC = _REPO / "agents" / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import grpc  # noqa: E402

from aletheia.gen.aleth.v1 import aletheia_pb2 as pb  # noqa: E402
from aletheia.gen.aleth.v1 import aletheia_pb2_grpc as pbg  # noqa: E402

#: 默认任务链：(task_id, 标题, 工具, 依赖)。
#:
#: `nmap → httpx` 是一个**有真实依赖关系**的最小链：先发现端口，
#: 再对发现的 HTTP 服务做指纹。它同时证明拓扑排序在工作（httpx 只在
#: nmap 完成后才就绪），而不是把任务无脑并发出去。
DEFAULT_CHAIN: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    ("t1-recon-ports", "端口发现", "nmap", ()),
    ("t2-fingerprint", "HTTP 指纹", "httpx", ("t1-recon-ports",)),
)

#: 每个工具的目标参数名（必须匹配适配器 Schema，`core/ingest/<tool>`）。
TARGET_PARAM = {"nmap": "target", "httpx": "target", "nuclei": "target"}


def build_graph(session_id: str, target: str) -> pb.TaskGraph:
    """确定性构造任务图（beta：不经过 LLM）。"""
    tasks = [
        pb.Task(
            task_id=task_id,
            title=title,
            objective=f"对 {target} 执行 {tool}",
            required_role=pb.RECON,
            depends_on=list(deps),
            budget_tokens=2048,
        )
        for task_id, title, tool, deps in DEFAULT_CHAIN
    ]
    return pb.TaskGraph(session_id=session_id, tasks=tasks)


def tool_for(task_id: str) -> str:
    for tid, _title, tool, _deps in DEFAULT_CHAIN:
        if tid == task_id:
            return tool
    raise KeyError(f"任务 {task_id!r} 不在默认任务链里 —— 规划与执行映射不一致")


def _print(obj: object) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="跑一场完整渗透会话（Plan → NextReady → Execute → ReportTaskResult）",
    )
    ap.add_argument("--alethd", default="127.0.0.1:7724", help="daemon gRPC 地址")
    ap.add_argument(
        "--session-id", default="sess_beta_run", help="会话 ID（同 ID 重跑会覆盖该会话的任务图）"
    )
    ap.add_argument("--target", required=True, help="目标（必须落在 roe.yaml 的 include 范围内）")
    ap.add_argument(
        "--http-target",
        default=None,
        help="httpx 用的目标 URL（默认与 --target 相同）。"
        "裸 IP 没有端口时 httpx 通常拿不到响应 —— 指定 http://host:port 可产出真实指纹。",
    )
    ap.add_argument("--dry-run", action="store_true", help="只规划并打印，不执行任何工具")
    ap.add_argument("--max-rounds", type=int, default=20, help="循环轮数上限（防御性）")
    args = ap.parse_args(argv)

    with grpc.insecure_channel(args.alethd) as channel:
        orch = pbg.OrchestratorServiceStub(channel)
        ingest = pbg.IngestServiceStub(channel)

        # ---- 1. 规划 ----
        try:
            graph = orch.Plan(
                pb.PlanRequest(
                    session_id=args.session_id,
                    proposed_graph=build_graph(args.session_id, args.target),
                    budget_tokens=8192,
                ),
                timeout=30,
            )
        except grpc.RpcError as exc:
            print(f"Plan 失败（daemon 是否已起？{args.alethd}）：{exc.details()}", file=sys.stderr)
            return 2

        print(f"会话 {graph.session_id}  图 {graph.graph_id}")
        for task in graph.tasks:
            deps = f" ← {','.join(task.depends_on)}" if task.depends_on else ""
            print(f"  任务 {task.task_id:16s} {task.title}{deps}")

        if args.dry_run:
            print("\n[dry-run] 只规划，不执行。")
            return 0

        # ---- 2. 循环 ----
        done: dict[str, str] = {}
        failed: dict[str, str] = {}
        evidence_by_task: dict[str, list[str]] = {}
        blocked: dict[str, str] = {}
        rounds = 0

        while rounds < args.max_rounds:
            rounds += 1
            try:
                ready = orch.NextReady(
                    pb.NextReadyRequest(
                        session_id=args.session_id,
                        graph_id=graph.graph_id,
                        available_slots=1,
                    ),
                    timeout=30,
                )
            except grpc.RpcError as exc:
                print(f"NextReady 失败：{exc.details()}", file=sys.stderr)
                return 2

            if not ready.ready_task_ids:
                blocked = dict(ready.blocked_reasons)
                break

            for task_id in ready.ready_task_ids:
                tool = tool_for(task_id)
                param = TARGET_PARAM[tool]
                # httpx 需要 URL（裸 IP 没有端口时通常拿不到响应）；
                # 其它工具用主机目标。两者都必须通过 Scope 校验。
                tool_target = args.target
                if tool == "httpx" and args.http_target:
                    tool_target = args.http_target
                print(f"\n▶ {task_id}  执行 {tool} {tool_target}")
                try:
                    spectrum = ingest.Execute(
                        pb.ToolRequest(
                            tool_name=tool,
                            params={param: tool_target},
                            session_id=args.session_id,
                            task_id=task_id,
                        ),
                        timeout=180,
                    )
                except grpc.RpcError as exc:
                    # 工具失败**不当作成功**：写回 FAILED 并保留原因。
                    detail = exc.details() if hasattr(exc, "details") else str(exc)
                    print(f"  ✗ 失败：{detail}")
                    failed[task_id] = detail
                    orch.ReportTaskResult(
                        pb.ReportTaskResultRequest(
                            session_id=args.session_id,
                            task_id=task_id,
                            status=pb.FAILED,
                            failures=[pb.FailureRecord(failure_type="tool_error", detail=detail)],
                        ),
                        timeout=30,
                    )
                    continue

                ev_ids = [spectrum.exec_id] if spectrum.exec_id else []
                if spectrum.spectrum_id:
                    ev_ids.append(spectrum.spectrum_id)
                evidence_by_task[task_id] = ev_ids
                done[task_id] = spectrum.exec_id
                print(
                    f"  ✓ spectrum={spectrum.spectrum_id} exec={spectrum.exec_id} "
                    f"lines={len(spectrum.lines)} entities={len(spectrum.entities)}"
                )
                orch.ReportTaskResult(
                    pb.ReportTaskResultRequest(
                        session_id=args.session_id,
                        task_id=task_id,
                        status=pb.DONE,
                        produced_evidence=ev_ids,
                    ),
                    timeout=30,
                )

        # ---- 3. 判定：完成 / 停滞 / 失败 ----
        total = len(graph.tasks)
        if failed:
            _print({"result": "FAILED", "done": done, "failed": failed})
            print(f"\n{len(done)}/{total} 完成，{len(failed)} 失败。", file=sys.stderr)
            return 1

        if len(done) < total:
            # 无就绪但未完成 = 停滞（编排层最典型的静默故障）
            _print({"result": "STALLED", "done": done, "blocked_reasons": blocked})
            print(f"\n停滞：{len(done)}/{total} 完成且无就绪任务。", file=sys.stderr)
            return 1

        _print({"result": "DONE", "evidence_by_task": evidence_by_task})
        print(f"\n全部 {total} 个任务完成。浏览器打开 http://127.0.0.1:7723 查看证据链。")
        return 0


if __name__ == "__main__":
    sys.exit(main())
