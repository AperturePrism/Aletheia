# i12-143h —— 143h 稳定性运行的**归档证据**

> 用途：让 `docs/04` §I12 DoD①（"连续 143h 无崩溃"）的判定**在仓库内可复核**。
> 真源判据：`docs/04` §I12 DoD① ｜ `docs/modules/M6` §12（RSS 口径）｜ `tests/stability/README.md` §2

---

## 1. 为什么会有这个目录

原始 143h 采样的落点在 `tests/stability/last_run/` —— 该目录被 `.gitignore` 整目录排除
（理由：里面含一次性 Ed25519 私钥 `probe_key.hex`）。后果是：
**结论进了仓库，证据没进仓库** —— DoD① 的判定当时只以一段文字存在，第三方无法复算。

这个目录把**采样数据**（不含任何密钥）单独归档入库，并配一个**判定脚本**，
使结论可由 `judge.py` 从原始 CSV 重新算出 —— 而不是相信一句话。

**归档 ≠ 改判据**：判据代码与当场判定同源（`tests/stability/run.sh` 尾部那段逻辑
抽成 `tests/stability/judge.py`），阈值一个都没动。

---

## 2. 两次运行

| 运行 | 窗口（UTC） | 时长 | 判定 | 关键数字 |
|---|---|---|---|---|
| `run-2026-10-25/` | 2026-10-25T23:47:59Z ~ 2026-10-31T22:47:55Z | 514796s（143h−4s） | **PASS** | 16990 轮 · 探针失败 0 · RSS 采样失败 0 · fp **−49.06%** / ad **−37.19%**（负增长） |
| `run-2026-11-13/` | 2026-11-13T15:56:31Z ~ 2026-11-19T14:56:30Z | 514799s（143h−1s） | **FAIL** | 16745 轮 · 探针失败 **28** · RSS 采样失败 0 · fp −81.90% / ad −58.25% |

两次运行的 CSV 均以 `DONE` 结束（循环按 END 时间戳自然退出），无 `ABORT` 标记。

### run-2026-11-13 的 28 次失败

全部落在**一个连续窗口**内：`2026-11-17T05:54:00Z ~ 07:55:46Z`（约 2 小时 1 分），
前后各约 4 天零失败。宿主未重启、容器 `RestartCount=0`、该时段无重新部署
（`/root/aleth-stability` 下无此时间段被修改的文件）、容器 stdout 未被采集
（`alethd.log` / `focalplane.log` 停更于 2026-11-13）—— **因此该事故没有留下诊断工件，根因未定位**。

按判据"探针失败次数 == 0"，该轮**如实记为 FAIL**，不因"只有 28/16745"而放行。
根因定位与后续处置见 `docs/decisions/DEC-2026-12-07-i12-stability-verdict.md`（待裁定）。

---

## 3. 怎么复核（两条命令）

```bash
# ① 重新判定（退出码 0=PASS / 1=FAIL / 2=UNDETERMINED）
python tests/stability/judge.py \
  --csv tests/stability/results/i12-143h/run-2026-10-25/samples.csv \
  --evidence tests/stability/results/i12-143h/run-2026-10-25/evidence.json

# ② 结论与入库判定一致（防止有人手改 verdict.json）
python -m pytest tests/stability/test_judge.py -q
```

判定结果与 `verdict.json` 逐字节一致（测试 `test_committed_verdicts_match_recomputation` 锁定）。

---

## 4. 每个目录里有什么

| 文件 | 内容 |
|---|---|
| `samples.csv` | 原始采样：`ts,probe,fp_rss_kb,ad_rss_kb` + 采样 PID 元信息行 + `DONE` 标记 |
| `probe_loop.sh` | 产出该 CSV 的探测循环脚本（原样归档，用于说明"数据是怎么来的"） |
| `evidence.json` | **CSV 之外的宿主侧证据**：宿主窗口内重启次数、容器 RestartCount 与起止时间、构建标识、来源与校验和 |
| `verdict.json` | 判定结果（由 `judge.py` 生成，可重算） |

**`evidence.json` 为什么必须存在**：崩溃判据的一半证据（宿主是否重启、容器是否重启）
不在 CSV 里。没有它，判定只能是 `UNDETERMINED` —— **缺证据 ≠ 通过**
（`tests/stability/README.md` §2 与 `judge.py` 模块文档同义）。

---

## 5. 来源与校验和

| 运行 | NAS 路径 | md5 | 取回时间 |
|---|---|---|---|
| run-2026-10-25 | `Binbim-Nas:/root/aleth-stability/work/probes_143h.csv` | `496f7d88981a82562d498f14ee5d06c9` | 2026-12-07 |
| run-2026-11-13 | `Binbim-Nas:/root/aleth-stability/work/probes_143h_v2.csv` | `0d19daa72d4a4e08f440bbe9a5416454` | 2026-12-07 |

探测循环脚本 md5：`probe_loop_143h.sh` = `5e39705f3430f1e33e3d0f85ddcccc32`，
`probe_loop_143h_v2.sh` = `e6fda3b3d33611e22b3676ebd6ef3559`。

**未归档的东西（有意为之）**：`probe_key.hex`（一次性 Ed25519 **私钥**）、`probe_pub.hex`、
`ledger.db`（含运行期账本内容）、容器镜像与二进制 —— 前两者是密钥材料，后两者体积过大
且可由构建产物复现。**私钥永不入库**。

---

## 6. 口径说明

- **预热窗口 600s**：只比较预热之后的稳态区间（`docs/modules/M6` §12）。
  启动期堆扩张是正常行为，计入基线会让判据对任何长时服务恒为假阳性。
- **RSS 增长 = 稳态区间首 2 样本均值 vs 末 2 样本均值**，两个进程各自算，阈值 `< 5%`。
- **RSS 采样失败数不可折算**：采不到即判失败（"采样失败 ≠ 没有泄漏"）。
- **稳态样本 < 4 → 判据无法计算**：结果 fail-closed 记 `FAIL`，但判据状态标
  `UNDETERMINED` —— "算不出来"与"已判失败"在报告里必须可区分。

---

*本目录的建立不改变任何既有判定，只让判定可被独立复算。*
