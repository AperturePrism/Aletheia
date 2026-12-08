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

from aletheia.execution import (  # noqa: E402
    AgentPool,
    ExecutionLoop,
    GrpcIngestPort,
    GrpcOrchestratorPort,
    PlanBoundRunner,
    PlannerLLM,
)
from aletheia.gen.aleth.v1 import aletheia_pb2 as pb  # noqa: E402
from aletheia.gen.aleth.v1 import aletheia_pb2_grpc as pbg  # noqa: E402
from aletheia.providers.provider import (  # noqa: E402
    DEFAULT_TIERS,
    OpenAICompatProvider,
    Router,
)
from aletheia.providers.recorder import JsonlRecorder  # noqa: E402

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


def render_context(bundle: object) -> str:
    """把 `ContextBundle` 渲染成 Agent 可读的文本（作为 DATA 块注入）。

    只渲染**结构化摘要**：实体类型与属性、证据条目。不渲染原始工具输出 ——
    原始字节在 L0 的内容寻址存储里，按需拉取（05 §7.1 第 1 步的语义）。
    """
    lines: list[str] = []
    entities = getattr(bundle, "entities", [])
    if entities:
        lines.append(f"KNOWN ENTITIES ({len(entities)}):")
        for e in entities[:40]:
            # proto 字段是 `kind`（EntityKind 枚举）+ `attributes`（map）。
            # 首次实现误用了 `type`/`attrs`，渲染成一片 `?()` —— Agent 因此
            # 认为"上下文里没有任何观测"并 SKIPPED（2026-12-08 实测）。
            try:
                kind = pb.EntityKind.Name(e.kind)
            except (ValueError, AttributeError):
                kind = str(getattr(e, "kind", "?"))
            attrs = dict(getattr(e, "attributes", {}) or {})
            kv = ", ".join(f"{k}={v}" for k, v in sorted(attrs.items())[:8])
            lines.append(f"- {kind}({kv})")
    evidence = getattr(bundle, "evidence", [])
    if evidence:
        lines.append(f"EVIDENCE ({len(evidence)}):")
        for ev in evidence[:20]:
            tool = getattr(ev, "tool", None)
            tool_name = getattr(tool, "tool_name", "?") if tool is not None else "?"
            lines.append(f"- {getattr(ev, 'evidence_id', '?')} via {tool_name}")
    return "\n".join(lines)


def run_agent_mode(args: argparse.Namespace) -> int:
    """LLM 规划 + Agent 执行（`--agent`）。

    **与确定性模式的分工**（`docs/09` P-2 / R5）：
    · LLM 只产出「有哪些任务、依赖关系」（`PlannerLLM`）；
    · 序列求解仍由 Go 侧确定性拓扑（`NextReady`，零 LLM）；
    · 每个任务的工具调用由 Agent 在**角色白名单**内选择参数，
      但 argv 仍由参数化 Schema 确定性渲染（`IngestService.Execute` 内部）。
    """
    import os

    base = os.environ.get("ALETHEIA_LLM_BASE")
    key = os.environ.get("ALETHEIA_LLM_KEY")
    if not base or not key:
        print(
            "agent 模式需要 ALETHEIA_LLM_BASE 与 ALETHEIA_LLM_KEY（见 QUICKSTART 的渠道配置）",
            file=sys.stderr,
        )
        return 2

    tiers = dict(DEFAULT_TIERS)
    if args.tiers_json:
        tiers.update(json.loads(args.tiers_json))

    recorder = JsonlRecorder(args.record) if args.record else None
    provider = OpenAICompatProvider(base, key, recorder=recorder)
    router = Router(provider=provider, tiers=tiers)

    objective = args.objective or f"对 {args.target} 做侦察与 Web 指纹识别"

    with grpc.insecure_channel(args.alethd) as channel:
        orch_stub = pbg.OrchestratorServiceStub(channel)
        ingest_stub = pbg.IngestServiceStub(channel)
        aperture_stub = pbg.ApertureServiceStub(channel)
        orchestrator = GrpcOrchestratorPort(orch_stub)
        ingest = GrpcIngestPort(ingest_stub)

        def assemble_context(task_id: str) -> str:
            """按任务装配上下文（05 §7.1 第 1 步）。

            失败时返回空串而不是中断：装配失败意味着"这一轮看不到东西"，
            Agent 会如实 SKIPPED —— 比让整场会话崩掉更符合"缺证据不猜"。
            """
            try:
                bundle = aperture_stub.Assemble(
                    pb.AssembleRequest(
                        session_id=args.session_id,
                        task_id=task_id,
                        focus_hint=args.target,
                        budget_tokens=2048,
                    ),
                    timeout=30,
                )
            except grpc.RpcError as exc:
                print(f"  [warn] Assemble 失败（{task_id}）：{exc.details()}", file=sys.stderr)
                return ""
            return render_context(bundle)

        # 取工具参数名（只读 RPC；params 由 Schema 确定性渲染，见 docs/09 R5）。
        adapters = ingest_stub.ListAdapters(pb.ListAdaptersRequest(), timeout=30).adapters
        tool_schemas = {
            a.tool_name: {
                "param_names": list(a.param_names),
                "required_params": list(a.required_params),
            }
            for a in adapters
        }

        planner = PlannerLLM(router=router)
        if args.dry_run:
            draft = planner.propose(
                objective, scope_summary=args.target, session_budget=args.budget
            )
            print(f"[dry-run] 规划出 {len(draft.tasks)} 个任务：")
            for t in draft.tasks:
                deps = f" ← {','.join(t.depends_on)}" if t.depends_on else ""
                print(f"  {t.task_id:24s} [{t.role}] {t.title}{deps}")
            print(f"  rationale: {draft.rationale[:200]}")
            return 0

        pool = AgentPool(
            router=router,
            ingest=ingest,
            session_id=args.session_id,
            tool_schemas=tool_schemas,
        )
        loop = ExecutionLoop(
            planner=planner,
            orchestrator=orchestrator,
            # PlanBoundRunner 必须拿到**规划后**的草案才能按 task_id 找角色 ——
            # 草案由循环内部产生，所以用工厂而不是提前构造。
            runner_factory=lambda draft: PlanBoundRunner(
                plan=draft, pool=pool, context_provider=assemble_context
            ),
        )
        report = loop.run(
            session_id=args.session_id,
            objective=objective,
            scope_summary=args.target,
            session_budget=args.budget,
        )

    _print(
        {
            "result": "DONE" if report.stop_reason == "all tasks completed" else report.stop_reason,
            "session_id": report.session_id,
            "graph_id": report.graph_id,
            "rounds": report.rounds,
            "completed": report.completed,
            "outcomes": [
                {
                    "task_id": o.task_id,
                    "status": o.status,
                    "evidence": list(o.produced_evidence),
                    "failures": [list(f) for f in o.failures],
                }
                for o in report.outcomes
            ],
        }
    )
    return 0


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

    # ---- LLM Agent 模式（I13：真实会话轨迹采集的唯一来源）----
    ap.add_argument(
        "--agent",
        action="store_true",
        help="用 LLM 规划任务图、由 Agent 按角色白名单选工具（默认是确定性双任务链）",
    )
    ap.add_argument("--objective", default="", help="agent 模式的目标描述（自然语言）")
    ap.add_argument("--budget", type=int, default=50_000, help="会话 token 预算（规划校验用）")
    ap.add_argument(
        "--tiers-json",
        default=None,
        help="档位→模型映射（JSON）；渠道模型名不同时用它覆盖 DEFAULT_TIERS",
    )
    ap.add_argument(
        "--record",
        type=Path,
        default=None,
        help="轨迹记录路径（JSONL，I13 微调数据来源）。仅在 agent 模式生效。",
    )
    args = ap.parse_args(argv)

    if args.agent:
        return run_agent_mode(args)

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
