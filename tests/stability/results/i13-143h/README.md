# i13-143h —— I13 DoD①：用当前 HEAD 重跑的 143h 稳定性运行

> 依据：`docs/decisions/DEC-2026-12-07-i12-stability-verdict.md`（选项 A）——
> 「用当前 HEAD 重跑 143h」定为 **I13 的第一个交付物**。
> 判据：与 I12 同源（`tests/stability/judge.py`；口径真源 `docs/modules/M6` §12）。

---

## 运行登记（起跑时写入，完成前不得改）

| 项 | 值 |
|---|---|
| **状态** | 🟡 进行中（**2026-12-08T05:38:01Z 重启**，见下方"重启记录"） |
| **起跑（UTC）** | `2026-12-08T05:38:01Z`（容器内首次探针 `05:38:11Z`） |
| **计划结束（UTC）** | `2026-12-14T04:38:01Z`（143h = 514800s） |
| **代码版本** | `main` @ `f773b9a`（含 2026-12-08 的 ingest→Prism 接线、适配器参数修复） |
| **alethd** | `GOOS=linux GOARCH=amd64 CGO_ENABLED=0 go build ./cmd/alethd`（30,975,836 字节，静态链接） |
| **focalplane** | `agents/src/aletheia/focalplane/server.py`（同一源码树） |
| **探针** | `tests/stability/probe.py`（同一源码树） |
| **宿主** | NAS `Binbim-Nas`（10.40.23.191），docker `--network host` |
| **镜像** | `aleth-stability:v3`（基于 `python:3.12-slim`；加装 `procps` 与 `protobuf`） |
| **数据位置** | NAS `/root/aleth-stability/work/`：`probes_143h_v3.csv` · `alethd.log` · `focalplane.log` · `probe.log` |
| **账本** | `/work/ledger-143h-v4.db`（重启后新建，不复用旧账本） |
| **事故现场** | `/work/incident/`（连续 3 轮探针失败或崩溃时自动落盘） |

---

## 重启记录（2026-12-08）

| 段 | 起止（UTC） | 代码版本 | 处置 |
|---|---|---|---|
| 第 0 段 | `2026-12-08T00:29:33Z` → `05:3x` | `4c6fb5e` | **作废**（约 2h，采样存档 `probes_143h_v3_restart0.csv`）。原因：当日上午的 I13 集成改了 Go 侧 `core/ingest`（新增 Prism 写入）与两个适配器参数 —— 旧二进制不再代表当前 HEAD，"用当前 HEAD 重跑"这句 claim 会失真。 |
| 正式段 | `2026-12-08T05:38:01Z` 起 | `f773b9a` | 本轮判定依据 |

> 把作废段也留在 NAS 上（`probes_143h_v3_restart0.csv`），是为了让"为什么重启"
> 有据可查 —— 不以"删掉重来"掩盖一次代码变更。

---

## 与 I12 两次运行的关键差异（都是 2026-12-07 补的采集能力）

| 能力 | I12 v1/v2 | 本轮（v3） |
|---|---|---|
| 服务日志缓冲 | 块缓冲 → 崩溃时丢日志 | `python -u` + 逐行 UTC 时间戳 |
| 事故现场 | **无**（v2 根因至今未定位） | 连续 3 轮失败即中止 + `INCIDENT.md` + 四份原始日志副本 |
| 探针失败判定 | v2 脚本用管道 → 退出码取 stamp（**假 ok 风险**） | 先落临时文件，用探针自己的退出码 |
| 账本 | 复用旧库 | 本轮新建 |
| 采样 PID | `pgrep` 在 slim 镜像不存在（v2 曾 `fp=33 ad=73` 侥幸可用） | 镜像加装 `procps`；二进制名为 `alethd` 以匹配 `pgrep -x` |

> **冒烟先行**：正式起跑前用 100s 冒烟验证过 —— `fp=7 ad=18`、探针 `PROBE_OK`、
> 两进程 RSS 均被记录。冒烟期间发现的三个部署缺陷（缺 `protobuf`、缺 `procps`、
> 循环脚本覆盖 `PYTHONPATH`）均已修复后才起跑。

---

## 完成后的判定步骤（接手者照此复算）

```bash
# 1) 取回采样与宿主证据
scp -r nas:/root/aleth-stability/work/probes_143h_v3.csv tests/stability/results/i13-143h/samples.csv
#    同时记录：宿主窗口内是否重启（last -x reboot）、容器 RestartCount

# 2) 写 evidence.json（字段见 tests/stability/judge.py 的 Evidence）

# 3) 复算
python tests/stability/judge.py \
  --csv tests/stability/results/i13-143h/samples.csv \
  --evidence tests/stability/results/i13-143h/evidence.json \
  --out tests/stability/results/i13-143h/verdict.json
```

判定结果**必须**由 `judge.py` 生成，不接受手写结论；`verdict.json` 与重算一致由
`tests/stability/test_judge.py::test_committed_verdicts_match_recomputation` 锁定。

---

*本文件在起跑时写入。运行结束后追加「结果」一节，不改动上面的登记值。*
