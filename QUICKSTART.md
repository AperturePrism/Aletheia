# Aletheia Beta 快速上手

> 目标：从零到「一场真实渗透会话 + 在 WebUI 里看到证据链」，**10 分钟内**跑完。
> 适用版本：`v0.8.0-beta.*`
> 完整设计文档见 `docs/`；本文只讲**怎么跑起来**。

---

## 0. 你要先接受的三件事（beta 的边界，如实说）

| # | 事实 | 含义 |
|---|---|---|
| 1 | **只支持黑盒单机/网段侦察**（nmap / httpx / nuclei 三类工具） | 白盒、二进制、业务逻辑推理仍在开发中 |
| 2 | **没有公开基准分数** | 不与 CyBench / XBOW 等横向比较；靶场分数（`labs/`）是自建基准 |
| 3 | **I12 未收口**（143h 稳定性与成本判据待裁定） | 不建议用于**长时间无人值守**的生产巡检 |

> 这不是免责声明，而是**能力边界**。`docs/09` §6 的规矩：宁可少说，不可虚报。

---

## 1. 准备

**必需**：Go 1.24+ / Python 3.12+ / Node 22+（或直接用发布页的预编译二进制）。
**工具**（被测目标用）：

```bash
brew install nmap                     # macOS
sudo apt install nmap                 # Debian/Ubuntu
# httpx / nuclei 来自 ProjectDiscovery：
go install -v github.com/projectdiscovery/httpx/cmd/httpx@latest
go install -v github.com/projectdiscovery/nuclei/v3/cmd/nuclei@latest
```

> **工具必须在 PATH 上**：当前版本用**进程沙箱**执行工具（`core/ingest/processsandbox.go`），
> 容器沙箱（`DockerSandbox`）已实现但尚未接线。缺工具时系统会**明确报错**，
> 不会静默产出 0 结果。

---

## 2. 写授权凭证（**这一步不可跳过**）

`docs/08` §1.1：**无凭证不启动**。凭证描述"被授权攻击什么"。

```bash
cp examples/roe.example.yaml roe.yaml     # roe.yaml 已被 .gitignore 排除
```

改三处：

```yaml
authorization:
  granted_by: "你自己或你的客户"
  contact: "security@your-company.example"
  valid_from: "2026-01-01T00:00:00+08:00"     # 有效期最长 90 天
  valid_until: "2026-03-31T00:00:00+08:00"

targets:
  include:
    - cidr: "192.0.2.0/24"        # ← 换成你真正被授权的范围
```

> **不要**把公网任意地址写进 include。Scope Kernel 是**内核级约束**，
> 越界会熔断整场会话（`docs/08` §5.4：scope 不可热改）。

---

## 3. 构建并启动

```bash
make build                     # 产出 bin/alethd（含嵌入式 WebUI）与 bin/aleth
./bin/aleth daemon start --authorization roe.yaml
```

浏览器打开 **http://127.0.0.1:7723** —— 默认只监听回环（`docs/02` §11.3 D19）。

```bash
./bin/aleth status             # 确认 daemon 活着
```

---

## 4. 跑一场会话

```bash
# 先只看规划，不执行（不需要目标活着）
python scripts/run-session.py --target 192.0.2.10 --dry-run

# 真正执行（默认两任务：nmap 端口发现 → httpx 指纹，后者依赖前者）
python scripts/run-session.py --target 192.0.2.10
```

输出示例：

```
会话 sess_beta_run  图 g_sess_beta_run_...
  任务 t1-recon-ports   端口发现
  任务 t2-fingerprint   HTTP 指纹 ← t1-recon-ports

▶ t1-recon-ports  执行 nmap 192.0.2.10
  ✓ spectrum=sp_... exec=... lines=12 entities=3
▶ t2-fingerprint  执行 httpx 192.0.2.10
  ✓ spectrum=sp_... exec=... lines=4 entities=2

全部 2 个任务完成。浏览器打开 http://127.0.0.1:7723 查看证据链。
```

**这个脚本做了什么**（也是 beta 的全部执行路径）：

```
Plan(任务图) → 循环 { NextReady(确定性拓扑) → Execute(工具，经 Scope→Gateway→Sandbox→Ledger) → ReportTaskResult }
```

- **不需要改契约**：三个 RPC 都已存在。
- **不绕过闸门**：每个工具调用都经 `IngestService.Execute`。
- **循环里零 LLM**：任务图目前由命令行确定性构造（beta 阶段）。

---

## 5. 在 WebUI 里看什么（三个核心视图，`docs/09` R9）

| 页面 | 看什么 |
|---|---|
| **证据链** `/evidence` | 每条结论 → 它依赖的原始输出、执行签名、时间戳。**这是"系统有没有幻觉"的唯一界面** |
| **光圈上下文** `/aperture` | 模型这一轮到底看到了什么（预算内装配的上下文投影） |
| **冲突矩阵** `/conflicts` | 同一个实体在不同观测源下的矛盾（**最高价值信号**，不合并） |

另有：会话总览 `/`、实时执行 `/live`、心智地图 `/map`、决策队列 `/decisions`、
报告导出 `/report`、授权与范围 `/scope`、成本账本 `/cost`。

---

## 6. 常见问题

| 现象 | 原因 / 处置 |
|---|---|
| 启动即退出，码 3 | 没给 `--authorization`，或凭证过期/格式错（`docs/08` §1.3） |
| `tool version probe failed: exec: "nmap": ... not found` | nmap 不在 PATH 上 —— 见 §1 |
| `Execute` 返回 scope denied | 目标不在 `roe.yaml` 的 include 内（或命中了 exclude） |
| `run-session.py` 退出码 1 且 `result: STALLED` | 有任务未完成但无就绪任务 —— 这是**编排停滞**，脚本不会把它当成功 |
| 想换工具链 | 改 `scripts/run-session.py` 里的 `DEFAULT_CHAIN`；工具必须在 `core/ingest/` 有适配器 |

---

## 7. 下一步（beta 之后）

- **I13**：高频子任务（parse/rank）微调小模型 —— 需要 DoD② 口径裁定后才能开工（`docs/09` R10）。
- **公开基准**：CyBench 生成器与按任务编排适配器已就绪（`benchmarks/cybench/`），
  还差"能解 CTF 的 agent"与一次真实跑分。
- **容器沙箱**：`DockerSandbox` 已实现，接线后不再要求宿主机装工具。

---

*本文件随 beta 迭代更新；数字与结论的真源在 `docs/04` 与 `docs/iterations/`。*
