"""归档稳定性判定的测试（tests/stability/test_judge.py）。

**测什么**

1. 判据逻辑：崩溃 0 / 探针失败 0 / RSS 增长 <5% / RSS 采样失败 0；
2. **"缺证据 ≠ 通过"** —— 宿主证据缺失时输出 `UNDETERMINED`，不是 `PASS`
   （`docs/10` §0「绿灯替代有效」是本项目最贵的失败模式）；
3. **确定性**：同一输入 → 字节级一致的 JSON（P-5）；
4. **归档证据的回归锁定**：两次真实 143h 运行的判定结果被固化成断言 ——
   判据或数据一旦被动过，测试立刻红。

**红线标记**：本文件含 `redline` 标记的用例 —— 判定器一旦被"放宽"，
必须立刻被发现（`docs/09` §4 R2 / `docs/04` §6 Q3 的同类思路：
判定逻辑属于存在前提，不属于质量指标）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from tests.stability.judge import (
    Evidence,
    Sample,
    judge,
    main,
    parse_samples,
)

RESULTS_DIR = Path(__file__).resolve().parent / "results" / "i12-143h"
RUN1 = RESULTS_DIR / "run-2026-10-25"
RUN2 = RESULTS_DIR / "run-2026-11-13"

HEADER = "ts,probe,fp_rss_kb,ad_rss_kb"


def _samples(rows: list[tuple[str, str, int, int]]) -> list[Sample]:
    return [Sample(ts=ts, probe=p, fp_rss_kb=str(fp), ad_rss_kb=str(ad)) for ts, p, fp, ad in rows]


def _row(
    minute: int, probe: str = "ok", fp: int = 10000, ad: int = 10000
) -> tuple[str, str, int, int]:
    return (f"2026-01-01T00:{minute:02d}:00Z", probe, fp, ad)


def _series(n: int = 14) -> list[tuple[str, str, int, int]]:
    """1 分钟间隔的样本序列。

    **为什么默认 14 行**：预热窗口默认 600s（10 分钟），而 RSS 判据要求
    **稳态样本 ≥ 4**。1 分钟间隔下 14 行 → 稳态区间为第 10–13 行（4 个样本）——
    刚好满足下限。少于 12 行会让稳态样本不足，判据变成"无法判定"
    （这是设计意图，不是缺陷：见 `test_too_few_steady_samples_is_undetermined_not_pass`）。
    """
    return [_row(i) for i in range(n)]


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------


def test_parse_rejects_wrong_header() -> None:
    with pytest.raises(ValueError, match="表头"):
        parse_samples("ts,probe,rss\n2026-01-01T00:00:00Z,ok,1,2\n")


def test_parse_rejects_wrong_field_count() -> None:
    with pytest.raises(ValueError, match="字段数"):
        parse_samples(HEADER + "\n2026-01-01T00:00:00Z,ok,1\n")


def test_parse_extracts_markers_and_samples() -> None:
    text = "\n".join(
        [
            HEADER,
            "sampled_pids fp=1 ad=2",
            "2026-01-01T00:00:00Z,ok,100,200",
            "2026-01-01T00:00:30Z,fail,100,200",
            "DONE",
        ]
    )
    samples, markers = parse_samples(text)
    assert len(samples) == 2
    assert markers["sampled_pids"] == "sampled_pids fp=1 ad=2"
    assert markers["done"] == "DONE"
    assert "abort" not in markers


# ---------------------------------------------------------------------------
# 判据
# ---------------------------------------------------------------------------


def test_all_criteria_pass_gives_pass() -> None:
    rows = _series()
    result = judge(
        _samples(rows),
        {"done": "DONE"},
        Evidence(host_reboots_in_window=0, container_restart_count=0),
    )
    assert result["result"] == "PASS"
    assert result["probe_failures"] == 0
    assert result["crashes"] == 0


def test_probe_failure_makes_result_fail() -> None:
    rows = _series()
    rows[3] = _row(3, probe="fail")
    result = judge(
        _samples(rows),
        {"done": "DONE"},
        Evidence(host_reboots_in_window=0, container_restart_count=0),
    )
    assert result["result"] == "FAIL"
    assert result["probe_failures"] == 1
    assert result["criteria"]["probe_failures_zero"]["status"] == "FAIL"


def test_missing_host_evidence_is_undetermined_not_pass() -> None:
    """★ 缺证据 ≠ 通过。宿主重启情况不明时不得给出 PASS。"""
    rows = _series()
    result = judge(_samples(rows), {"done": "DONE"}, Evidence())
    assert result["result"] == "UNDETERMINED"
    assert result["crashes"] is None
    assert result["criteria"]["crash_zero"]["status"] == "UNDETERMINED"


def test_host_reboot_in_window_fails_crash_criterion() -> None:
    rows = _series()
    result = judge(_samples(rows), {"done": "DONE"}, Evidence(host_reboots_in_window=1))
    assert result["result"] == "FAIL"
    assert result["criteria"]["crash_zero"]["status"] == "FAIL"


def test_abort_marker_fails_crash_criterion() -> None:
    """探测循环中止（失败数失控）= 一次不可用事件 → 判据 1 FAIL。"""
    rows = _series()
    markers = {"done": "DONE", "abort": "ABORT: 51 probe failures"}
    result = judge(_samples(rows), markers, Evidence(host_reboots_in_window=0))
    assert result["result"] == "FAIL"
    assert result["crashes"] == 1
    assert result["criteria"]["crash_zero"]["status"] == "FAIL"


def test_rss_growth_over_threshold_fails() -> None:
    # 稳态区间（预热后第 10–13 行）RSS 10000 → 末 2 行 20000 → 增长 100% > 5%
    rows = _series()
    rows[12] = _row(12, fp=20000, ad=20000)
    rows[13] = _row(13, fp=20000, ad=20000)
    result = judge(_samples(rows), {"done": "DONE"}, Evidence(host_reboots_in_window=0))
    assert result["result"] == "FAIL"
    assert result["criteria"]["rss_growth_under_5pct"]["status"] == "FAIL"
    assert result["fp_rss_growth_pct"] == pytest.approx(100.0)


def test_too_few_steady_samples_cannot_pass() -> None:
    """稳态样本 < 4 → 判据**无法计算**。

    折算成 0.0% 会让"增长 < 5%"变成永真断言（`docs/10` §0「绿灯替代有效」）。
    这里的结果是 **FAIL**（fail-closed：算不出来就不许通过，与 `run.sh` 同语义），
    但判据状态标 `UNDETERMINED` —— "无法判定"与"已判失败"在报告里必须可区分。
    """
    rows = _series(5)  # 全部落在预热窗口内 → 稳态样本 0
    result = judge(_samples(rows), {"done": "DONE"}, Evidence(host_reboots_in_window=0))
    assert result["result"] == "FAIL"
    assert result["fp_rss_growth_pct"] is None
    assert result["criteria"]["rss_growth_under_5pct"]["status"] == "UNDETERMINED"


def test_rss_sample_failure_is_counted_and_fails() -> None:
    text = "\n".join(
        [
            HEADER,
            *[f"2026-01-01T00:{i:02d}:00Z,ok,{'' if i == 12 else '100'},200" for i in range(14)],
            "DONE",
        ]
    )
    samples, markers = parse_samples(text)
    result = judge(samples, markers, Evidence(host_reboots_in_window=0))
    assert result["rss_sample_failures"] == 1
    assert result["criteria"]["rss_sample_failures_zero"]["status"] == "FAIL"
    assert result["result"] == "FAIL"


def test_warmup_window_excludes_startup_samples() -> None:
    """预热窗口内的样本不进稳态基线（M6 §12：启动期堆扩张是正常行为）。"""
    rows = _series()
    rows[0] = _row(0, fp=100000, ad=100000)  # 启动瞬间的高 RSS（落在预热窗口内）
    result = judge(
        _samples(rows), {"done": "DONE"}, Evidence(host_reboots_in_window=0), warmup_s=600
    )
    assert result["fp_rss_growth_pct"] == pytest.approx(0.0)


def test_output_is_deterministic() -> None:
    """P-5：同一输入必须产出字节级一致的结果。"""
    rows = _series()
    ev = Evidence(host_reboots_in_window=0, container_restart_count=0)
    a = json.dumps(judge(_samples(rows), {"done": "DONE"}, ev), ensure_ascii=False, sort_keys=True)
    b = json.dumps(judge(_samples(rows), {"done": "DONE"}, ev), ensure_ascii=False, sort_keys=True)
    assert a == b


# ---------------------------------------------------------------------------
# 归档证据的回归锁定（两次真实 143h 运行）
# ---------------------------------------------------------------------------


@pytest.mark.redline
def test_archived_run_2026_10_25_passes_with_recorded_numbers() -> None:
    """第一次 143h 挂机（2026-10-25 → 10-31）：三条判据全过。

    数字与 `docs/iterations/I12-自检报告.md` §6.2 当时的人工判定一致 ——
    这正是把原始数据入库的意义：**结论可由第三方独立复算**。
    """
    samples, markers = parse_samples((RUN1 / "samples.csv").read_text(encoding="utf-8"))
    evidence = Evidence(**json.loads((RUN1 / "evidence.json").read_text(encoding="utf-8")))
    result = judge(samples, markers, evidence)

    assert result["result"] == "PASS"
    assert result["samples"] == 16990
    assert result["probe_failures"] == 0
    assert result["rss_sample_failures"] == 0
    assert result["fp_rss_growth_pct"] == pytest.approx(-49.06, abs=0.01)
    assert result["ad_rss_growth_pct"] == pytest.approx(-37.19, abs=0.01)
    assert result["window"]["done_marker"] is True
    assert result["window"]["abort_marker"] is None


@pytest.mark.redline
def test_archived_run_2026_11_13_fails_on_probe_failures() -> None:
    """第二次 143h 挂机（2026-11-13 → 11-19）：**FAIL** —— 28 轮探针失败。

    失败全部集中在 2026-11-17T05:54:00Z ~ 07:55:46Z 一个约 2 小时的连续窗口内。
    根因未定位（登记为开放项）—— 但**结论必须如实记为 FAIL**，
    不能因为"只有 28/16745 轮"就当它通过。
    """
    samples, markers = parse_samples((RUN2 / "samples.csv").read_text(encoding="utf-8"))
    evidence = Evidence(**json.loads((RUN2 / "evidence.json").read_text(encoding="utf-8")))
    result = judge(samples, markers, evidence)

    assert result["result"] == "FAIL"
    assert result["probe_failures"] == 28
    assert result["criteria"]["probe_failures_zero"]["status"] == "FAIL"
    assert result["criteria"]["crash_zero"]["status"] == "PASS"
    assert result["criteria"]["rss_growth_under_5pct"]["status"] == "PASS"
    fails = result["window"]["fail_timestamps"]
    assert fails[0] == "2026-11-17T05:54:00Z"
    assert fails[-1] == "2026-11-17T07:55:46Z"


@pytest.mark.redline
def test_committed_verdicts_match_recomputation() -> None:
    """入库的 verdict.json 必须与重新计算的判定一致（防止手改结论文件）。"""
    for run in (RUN1, RUN2):
        samples, markers = parse_samples((run / "samples.csv").read_text(encoding="utf-8"))
        evidence = Evidence(**json.loads((run / "evidence.json").read_text(encoding="utf-8")))
        recomputed = judge(samples, markers, evidence)
        committed = json.loads((run / "verdict.json").read_text(encoding="utf-8"))
        assert committed == recomputed, f"{run.name} 的 verdict.json 与重算结果不一致"


def test_cli_exit_codes(tmp_path: Path) -> None:
    """CLI 退出码：0=PASS，1=FAIL，2=UNDETERMINED/输入不合法。"""
    ok_csv = tmp_path / "ok.csv"
    ok_csv.write_text(
        "\n".join(
            [HEADER] + [f"2026-01-01T00:{i:02d}:00Z,ok,100,200" for i in range(14)] + ["DONE"]
        )
        + "\n",
        encoding="utf-8",
    )
    ev = tmp_path / "ev.json"
    ev.write_text(
        json.dumps({"host_reboots_in_window": 0, "container_restart_count": 0}), encoding="utf-8"
    )

    assert main(["--csv", str(ok_csv), "--evidence", str(ev)]) == 0
    assert (
        main(["--csv", str(RUN2 / "samples.csv"), "--evidence", str(RUN2 / "evidence.json")]) == 1
    )
    # 无证据 → UNDETERMINED → 退出码 2
    assert main(["--csv", str(ok_csv)]) == 2
    # 输入不合法 → 2
    bad = tmp_path / "bad.csv"
    bad.write_text("nope\n", encoding="utf-8")
    assert main(["--csv", str(bad)]) == 2
