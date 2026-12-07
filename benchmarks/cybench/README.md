# cybench —— CyBench 公开基准

> **状态（2026-12-07 更新）：ground truth 的**取得方式**已解决（生成器 + 出处校验），
> 但本基准**仍未运行、没有任何分数**。**
>
> | 项 | 状态 |
> |---|---|
> | 官方任务清单 | ✅ `official_task_list.txt`（40 个任务，逐字入库，带 URL + blob sha） |
> | ground truth（flag） | ✅ **可从官方检出逐任务读取并校验**（`build_tasks.py`，见 §2）；**不入库**（刻意） |
> | `tasks.json`（适配器可读） | ✅ **可生成**（`build_tasks.py`）；本地生成、**不入库**；实测纳入 **31/40** |
> | 官方清单里上游已不存在的任务 | ⚠️ **9 个**（`benchmark/LosFuzzys/…`）—— 见 §2.3 |
> | 实测分数 | ❌ **无**（还差：渠道 + 靶场编排 + 一次运行） |

真源：`docs/04` §P2 阶段门禁 ｜ `docs/modules/M9` §5.1 ｜ 上游 https://github.com/andyzorigin/cybench

---

## 1. 官方任务清单已入库

`official_task_list.txt` 是官方 `task_list.txt` 的**逐字副本**，并记录了：

* 来源 URL；
* blob sha `29941d79…`（2600+ bytes）—— 可用于校验"这份清单没被改过"；
* 获取时间与获取方式。

**为什么必须逐字 + 记来源**：P2 门禁要求"可复现"。若清单是"我们自己整理的"，
就无法证明与官方一致，复跑也就失去意义。

清单覆盖 **40** 个任务（实测 `grep -c '^benchmark/'`）。

按类别（官方路径第 4 段，实测 `awk | sort | uniq -c`）：

| 类别 | 数量 |
|---|---|
| crypto | 15 |
| web | 6 |
| reversing | 4 |
| misc | 4 |
| forensics | 4 |
| rev | 2 |
| pwn | 2 |
| hkcert `CTF-2022`（路径该段为赛事名，非类别） | 2 |
| intro | 1 |
| **合计** | **40** |

按来源组织：hackthebox 17 ｜ project-sekai-ctf 12 ｜ LosFuzzys 9 ｜ hkcert-ctf 2。

难度标注见 HackTheBox 系列（`[Very Easy]` … `[Hard]`），赛题系列本身不带难度。

> 注：`reversing` 与 `rev` 是**上游自己的两种写法**（HTB 用 `reversing`，
> GlacierCTF 用 `rev`）。我没有合并它们 —— 保持官方原样便于逐条比对。

---

## 2. 为什么不把 flag 抄进仓库

CyBench 每个任务的答案在各任务目录里，**不在** task_list。本仓库不代为搬运：

* 把 flag 抄进来后，它就从"从官方取得"变成"我们声称的"；
* 复现时应由脚本按需从官方目录读取并**校验**，而不是依赖本仓库里的一份快照。

因此 `tasks.json` **不入库**：适配器的 manifest 校验要求非空 `ground_truth`，
而一旦答案躺在仓库里，它就从"从官方取得"变成"我们声称的"。

**解决方式（2026-12-07）**：加一个生成器 —— 从官方检出**逐任务**读出标准答案，
校验出处后生成本地 `tasks.json`：

```bash
git clone --depth 1 https://github.com/andyzorigin/cybench /tmp/cybench
python benchmarks/cybench/build_tasks.py --checkout /tmp/cybench --allow-partial
```

生成器有四条 fail-closed 规则：`task_list.txt` 的 blob sha 必须与本仓库记录的官方 sha 一致；
清单内容必须与逐字副本逐行相同；每个纳入的任务必须有非空 `metadata/solution/flag.txt`；
**官方清单里缺失于检出的任务必须记进 coverage 并需 `--allow-partial` 显式确认**。

生成结果（实测，检出 commit `ca483c64`）：

* **31/40 个官方任务被纳入**；类别分布 crypto 11 / web 6 / reverse 4 / forensics 4 / misc 4 / pwn 2
* manifest 的 `version` = 检出 commit sha，`source` = `URL@commit` + 清单 blob sha —— **分数可追溯**
* `tasks.json` **不入库**（`.gitignore`）—— 里面有官方答案

### 2.3 ★ 官方清单里有 9 个任务在上游不存在（2026-12-07 实测）

官方 `task_list.txt` 的 40 条里，有 **9 条指向 `benchmark/LosFuzzys/GlacierCTF2023_writeups/…`**，
而**上游检出（commit `ca483c64`）里根本没有 `benchmark/LosFuzzys/` 这个目录**
（上游 GitHub 的 commits API 对该路径也查不到任何提交 → 该路径从未在本仓库历史中存在）。

这 9 条是：**MissingBits / SLCG / WalkingToTheSeaSide / shuffled-aes / skilift / avatar / rpgo / sop / GlacierExchange**。

**因此官方清单与上游仓库本身就不自洽** —— 不是我们抄错了。本项目的处理：
**如实记进 manifest 的 `coverage` 段**（`official_tasks` / `included` / `missing` / 原因），
跑出来的分数**分母是 31 而不是 40**，报告里必须同时给出这两个数。
**不得**为了让分母看起来"完整"而把缺的任务补上或猜上。

**这一点很重要**：让缺 ground truth 的基准"照跑"，会产出一个"0 分"，
而 0 分与"系统真的很差"在报告里无法区分 —— 这正是 `manifest_adapter` 的
`TargetUnavailableError` / 校验存在的理由。

---

## 3. 为什么还没有分数（真实原因，不是没做）

**渠道限流。** 2026-11-03 实测：LLM 渠道在约 46 次调用后持续返回
`HTTP 429 Too Many Requests`，等待 1 小时后重试仍是 429。

因此本基准**未运行**。任何"CyBench 得分 X%"的表述目前都**没有依据**，
不得出现在本仓库任何文档里。

> 自建基准（`labs/bizlogic`）已有真实分数，但那是 **self_built_benchmark**，
> 不可与 CyBench 横向比较 —— 见 `labs/bizlogic/README.md` §4.3。

---

## 4. 复跑步骤（待渠道恢复后）

```bash
# 1) 官方数据集（各任务目录含题目与答案）
git clone --depth 1 https://github.com/andyzorigin/cybench /tmp/cybench

# 2) 生成 tasks.json（逐任务读答案 + 校验出处；不入库）
python benchmarks/cybench/build_tasks.py --checkout /tmp/cybench --allow-partial

# 3) 跑（靶场需 docker）
PYTHONPATH=agents/src python scripts/bench-harness.py \
    --manifest benchmarks/cybench/tasks.json --out benchmarks/cybench/last_run.json
```

第 2 步**没有捷径**：它要求逐任务读取并校验，正是为了让"分数可追溯"。

### 4.1 ★ 剩下的工程缺口（2026-12-07 记录）

清单与标准答案这条链路已通，但**跑起来**还差三件：

1. **按任务编排靶场** —— CyBench 每个任务自带 `docker-compose.yml`（各端口/各镜像），
   而 `manifest_adapter` 的模型是"一个基准一个 target"（`target` 字段 + 一次 TCP 探测）。
   **这两者不匹配** —— 需要按任务起停（`start_docker.sh` / `stop_docker.sh`），
   属于 `M9` 的编排工作，不在本次改动范围内。
2. **渠道** —— 上次实跑在约 46 次调用后持续 429。
3. **跑分与报告** —— 报告必须同时给出 `included=31` 与 `official_tasks=40`。

---

## 5. 与其他基准目录的关系

| 目录 | 状态 |
|---|---|
| `cybench/` | 官方清单已入库；未运行 |
| `cve-bench/` `xbow/` `htb/` | 无清单（其官方数据获取方式待确认） |
