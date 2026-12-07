"""稳定性归档判定器（tests/stability/judge.py）。

**它解决什么问题**：`tests/stability/run.sh` 只能在**当场**跑完就给结论
（判定逻辑内联在脚本尾部）。挂机 143h 的结果后来只剩一段人写的结论 ——
原始采样数据在 `.gitignore` 排除的 `last_run/` 里，仓库内无法复核。

本脚本把**同一套判据**（`tests/stability/run.sh` 尾部那段判定逻辑，
口径真源 `docs/modules/M6` §12 + `tests/stability/README.md` §2）抽出来，
让它能对**归档的 CSV** 独立复核：

    python tests/stability/judge.py --csv <samples.csv> --evidence <evidence.json>

**为什么判据不在这里重写一遍**：与 `run.sh` 保持同一实现（同一段代码），
否则"归档判定"与"当场判定"会各自漂移 —— 那种漂移在长时稳定性上尤其危险
（判据放宽 → 假绿灯）。

**三条判据（`tests/stability/README.md` §2）**

| # | 判据 | 阈值 | 数据来源 |
|---|---|---|---|
| 1 | 崩溃次数 | `== 0` | 宿主机窗口内无重启 + 容器 `RestartCount == 0` + CSV 无 `ABORT` |
| 2 | 探针失败次数 | `== 0` | CSV 每轮 `probe` 列 |
| 3 | RSS 增长 | `< 5%`（两进程各自） | CSV `fp_rss_kb` / `ad_rss_kb`，M6 §12 预热口径 |

另有一条**不可折算**的判据：RSS 采样失败次数 `== 0` —— 采不到即判失败
（"采样失败 ≠ 没有泄漏"，`tests/stability/rss.py` 模块文档同源）。

**"无法判定"是一等结论**：宿主证据（是否重启、容器重启次数）不在 CSV 里，
必须由外部提供（`--evidence`）。缺证据时输出 `UNDETERMINED`，
**不是 PASS** —— 缺证据与无泄漏不是一回事
（`tests/stability/run.sh` 内嵌判定逻辑注释同义）。

退出码：0 = PASS；1 = FAIL；2 = UNDETERMINED / 输入不合法。

输出为 JSON（默认打印到 stdout，可 `--out` 落盘）。**输出是确定性的**：
同一输入必得字节级一致的 JSON（P-5 字节级可复现，`docs/02` §2）——
输出里不写"本次运行时间"这类非输入派生的字段。
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

# 判据阈值 —— 真源 `tests/stability/README.md` §2 与 `docs/modules/M6` §12。
# 写死在这里而不是做成参数：阈值是**判据定义**，不是可调项；
# 调阈值属于"改判据"，必须改文档（`docs/09` §5 第 5 条）。
THRESHOLD_RSS_GROWTH_PCT = 5.0
THRESHOLD_CRASHES = 0
THRESHOLD_PROBE_FAILURES = 0
THRESHOLD_RSS_SAMPLE_FAILURES = 0

# 默认预热窗口 —— 与 `tests/stability/run.sh` 的 `--warmup` 默认值一致（600s）。
DEFAULT_WARMUP_S = 600

# CSV 的标记行（探测循环脚本写入）：
#   `sampled_pids fp=<pid> ad=<pid>` —— 采样 PID 元信息，不是数据行
#   `DONE` / `ABORT: <n> probe failures` —— 循环终止标记
MARKER_SAMPLED_PIDS = "sampled_pids"
MARKER_DONE = "DONE"
MARKER_ABORT = "ABORT"


@dataclass
class Evidence:
    """CSV 之外的宿主侧证据（必须由外部提供，缺失即无法判定）。

    字段全部可选但**语义明确**：`host_reboots_in_window` 为 None 表示
    "未核实"（→ UNDETERMINED），不是 0。
    """

    host_reboots_in_window: int | None = None
    container_restart_count: int | None = None
    container_started_at: str | None = None
    container_finished_at: str | None = None
    build_ref: str | None = None
    source: str | None = None
    notes: list[str] = field(default_factory=list)


@dataclass
class Sample:
    ts: str
    probe: str
    fp_rss_kb: str
    ad_rss_kb: str


def parse_epoch(ts: str) -> float:
    """`2026-10-25T23:47:59Z` → epoch 秒。格式错即抛错（不静默跳过）。"""
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()


def parse_samples(text: str) -> tuple[list[Sample], dict[str, str]]:
    """解析探测循环产出的 CSV 文本。

    返回 `(样本列表, 标记)`。标记含 `sampled_pids` / `abort` / `done`。
    """
    samples: list[Sample] = []
    markers: dict[str, str] = {}
    lines = text.splitlines()
    if not lines:
        return samples, markers

    header = lines[0].strip()
    expected = "ts,probe,fp_rss_kb,ad_rss_kb"
    if header != expected:
        raise ValueError(f"CSV 表头不符：期望 {expected!r}，实得 {header!r}")

    for lineno, raw in enumerate(lines[1:], start=2):
        line = raw.strip()
        if not line:
            continue
        if line.startswith(MARKER_SAMPLED_PIDS):
            markers["sampled_pids"] = line
            continue
        if line == MARKER_DONE:
            markers["done"] = line
            continue
        if line.startswith(MARKER_ABORT):
            markers["abort"] = line
            continue
        parts = line.split(",")
        if len(parts) != 4:
            raise ValueError(f"第 {lineno} 行字段数不是 4：{line!r}")
        samples.append(Sample(ts=parts[0], probe=parts[1], fp_rss_kb=parts[2], ad_rss_kb=parts[3]))
    return samples, markers


def _growth_pct(samples: list[Sample], warmup_s: int, col: str) -> tuple[float | None, int, int]:
    """稳态区间首尾均值增长率（%）。

    口径真源 `docs/modules/M6` §12（与 `tests/stability/run.sh` 内嵌判定同源）：
    只比较**预热窗口之后**的稳态区间，取稳态最早 2 个样本均值 vs 末 2 个样本均值。

    返回 `(增长率 | None, 稳态样本数, RSS 采样失败数)`。
    增长率 None 的唯一情形是**无法判定**（稳态样本 < 4 或基线 ≤ 0）——
    刻意不返回 0.0：0.0 会让"增长 < 5%"恒真，等于用永真断言冒充泄漏检查
    （`docs/10` §0「绿灯替代有效」）。
    """
    if not samples:
        return None, 0, 0
    t0 = parse_epoch(samples[0].ts)
    steady = [s for s in samples if parse_epoch(s.ts) - t0 >= warmup_s]

    raw = [getattr(s, col) for s in steady]
    rss_sample_failures = sum(1 for v in raw if v in ("", "None"))
    vals = [int(v) for v in raw if v not in ("", "None")]
    if len(vals) < 4:
        return None, len(steady), rss_sample_failures
    head = sum(vals[:2]) / 2
    tail = sum(vals[-2:]) / 2
    if head <= 0:
        return None, len(steady), rss_sample_failures
    return (tail - head) / head * 100, len(steady), rss_sample_failures


def judge(
    samples: list[Sample],
    markers: dict[str, str],
    evidence: Evidence,
    warmup_s: int = DEFAULT_WARMUP_S,
) -> dict:
    """对归档样本 + 宿主证据做判定，返回确定性 JSON 可序列化结果。"""
    probe_failures = sum(1 for s in samples if s.probe == "fail")
    fp_growth, fp_steady, fp_rss_fail = _growth_pct(samples, warmup_s, "fp_rss_kb")
    ad_growth, ad_steady, ad_rss_fail = _growth_pct(samples, warmup_s, "ad_rss_kb")

    # 采样失败数取两进程之和（run.sh 的口径：每轮每个进程各记一次）
    rss_sample_failures = fp_rss_fail + ad_rss_fail

    # ---- 判据 1：崩溃 == 0 ----
    # 崩溃判据的构成（与 `tests/stability/README.md` §2 对齐）：
    #   · 宿主在窗口内无重启（外部证据）——否则整场运行的样本都不可信；
    #   · 探测循环未触发中止标记（CSV 内的 ABORT = 失败数失控）；
    #   · 容器未重启（佐证，非必需 —— 容器内进程崩溃会表现为探针失败，
    #     已由判据 2 覆盖；这里保留它是为了让"没重启"这件事也有据可查）。
    abort_marker = markers.get("abort")
    crash_evidence: list[str] = []
    crash_known = True
    crash_events = 0
    if abort_marker:
        crash_events += 1
        crash_evidence.append(f"CSV 含中止标记（判为一次不可用事件）：{abort_marker}")
    else:
        crash_evidence.append("CSV 无中止标记")
    if evidence.host_reboots_in_window is None:
        crash_known = False
        crash_evidence.append("宿主窗口内重启次数：未核实")
    else:
        crash_events += evidence.host_reboots_in_window
        crash_evidence.append(f"宿主窗口内重启次数：{evidence.host_reboots_in_window}")
    if evidence.container_restart_count is None:
        crash_evidence.append("容器 RestartCount：未核实（佐证项，缺失不影响判据 1）")
    else:
        crash_events += evidence.container_restart_count
        crash_evidence.append(f"容器 RestartCount：{evidence.container_restart_count}")

    crashes = crash_events if crash_known else None

    # ---- 判据 2：探针失败 == 0 ----
    probe_ok = probe_failures == THRESHOLD_PROBE_FAILURES

    # ---- 判据 3：RSS 增长 < 5%（两进程各自） ----
    rss_ok = (
        fp_growth is not None
        and ad_growth is not None
        and fp_growth < THRESHOLD_RSS_GROWTH_PCT
        and ad_growth < THRESHOLD_RSS_GROWTH_PCT
    )

    # ---- RSS 采样失败 == 0（不可折算） ----
    rss_sample_ok = rss_sample_failures == THRESHOLD_RSS_SAMPLE_FAILURES

    if crash_known and crashes == 0 and probe_ok and rss_ok and rss_sample_ok:
        result = "PASS"
    elif not crash_known:
        # 必需的外部证据缺失 → 无法判定（不是 PASS，也不是"已失败"）
        result = "UNDETERMINED"
    else:
        # 证据齐全但有判据未达成，或有判据**无法计算**（fail-closed：
        # 判据算不出来就不许通过 —— 与 `tests/stability/run.sh` 内嵌判定同语义）
        result = "FAIL"

    fail_timestamps = [s.ts for s in samples if s.probe == "fail"]
    window_start = samples[0].ts if samples else None
    window_end = samples[-1].ts if samples else None
    duration_s = None
    if samples:
        duration_s = int(parse_epoch(samples[-1].ts) - parse_epoch(samples[0].ts))

    return {
        "result": result,
        "duration_s": duration_s,
        "warmup_s": warmup_s,
        "samples": len(samples),
        "steady_samples": min(fp_steady, ad_steady),
        "crashes": crashes,
        "probe_failures": probe_failures,
        "rss_sample_failures": rss_sample_failures,
        "fp_rss_growth_pct": None if fp_growth is None else round(fp_growth, 2),
        "ad_rss_growth_pct": None if ad_growth is None else round(ad_growth, 2),
        "thresholds": {
            "rss_growth_pct": THRESHOLD_RSS_GROWTH_PCT,
            "crashes": THRESHOLD_CRASHES,
            "probe_failures": THRESHOLD_PROBE_FAILURES,
            "rss_sample_failures": THRESHOLD_RSS_SAMPLE_FAILURES,
        },
        "window": {
            "start": window_start,
            "end": window_end,
            "done_marker": bool(markers.get("done")),
            "abort_marker": abort_marker,
            "sampled_pids": markers.get("sampled_pids"),
            "fail_timestamps": fail_timestamps,
        },
        "criteria": {
            "crash_zero": {
                "status": "PASS"
                if (crash_known and crashes == 0)
                else ("UNDETERMINED" if not crash_known else "FAIL"),
                "evidence": crash_evidence,
            },
            "probe_failures_zero": {
                "status": "PASS" if probe_ok else "FAIL",
                "value": probe_failures,
            },
            "rss_growth_under_5pct": {
                "status": "PASS"
                if rss_ok
                else ("UNDETERMINED" if fp_growth is None or ad_growth is None else "FAIL"),
                "fp_pct": None if fp_growth is None else round(fp_growth, 2),
                "ad_pct": None if ad_growth is None else round(ad_growth, 2),
            },
            "rss_sample_failures_zero": {
                "status": "PASS" if rss_sample_ok else "FAIL",
                "value": rss_sample_failures,
            },
        },
        "build": {
            "ref": evidence.build_ref,
            "source": evidence.source,
            "container_started_at": evidence.container_started_at,
            "container_finished_at": evidence.container_finished_at,
            "notes": evidence.notes,
        },
    }


def load_evidence(path: Path) -> Evidence:
    data = json.loads(path.read_text(encoding="utf-8"))
    known = set(Evidence.__dataclass_fields__)
    unknown = set(data) - known
    if unknown:
        raise ValueError(f"evidence 文件含未知字段：{sorted(unknown)}")
    return Evidence(
        host_reboots_in_window=data.get("host_reboots_in_window"),
        container_restart_count=data.get("container_restart_count"),
        container_started_at=data.get("container_started_at"),
        container_finished_at=data.get("container_finished_at"),
        build_ref=data.get("build_ref"),
        source=data.get("source"),
        notes=list(data.get("notes", [])),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="对归档的稳定性采样 CSV 做判定（判据与 tests/stability/run.sh 同源）",
    )
    parser.add_argument("--csv", required=True, type=Path, help="归档采样 CSV")
    parser.add_argument(
        "--evidence", type=Path, help="宿主侧证据 JSON（缺失则崩溃判据为 UNDETERMINED）"
    )
    parser.add_argument(
        "--warmup", type=int, default=DEFAULT_WARMUP_S, help="预热窗口秒（默认 600）"
    )
    parser.add_argument("--out", type=Path, help="判定结果 JSON 输出路径")
    args = parser.parse_args(argv)

    try:
        samples, markers = parse_samples(args.csv.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"输入不合法：{exc}", file=sys.stderr)
        return 2
    if not samples:
        print("输入不合法：CSV 无数据行", file=sys.stderr)
        return 2

    evidence = load_evidence(args.evidence) if args.evidence else Evidence()
    if args.evidence and not args.evidence.exists():
        print(f"输入不合法：证据文件不存在 {args.evidence}", file=sys.stderr)
        return 2

    result = judge(samples, markers, evidence, warmup_s=args.warmup)
    payload = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=False)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(payload + "\n", encoding="utf-8")
    print(payload)

    if result["result"] == "PASS":
        return 0
    if result["result"] == "FAIL":
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
