"""稳定性 harness 的**采集能力**护栏（tests/test_stability_harness.py）。

**为什么这些断言值得存在**

143h v2 那次事故（2026-11-17 05:54~07:55Z，28 轮探针失败）的根因**至今未定位** ——
不是因为难查，而是因为**当时没有留下任何可查的东西**：

* 服务日志停更于启动日（Python stdout 重定向到文件时是块缓冲，进程一死缓冲区里的日志全丢）；
* 日志没有时间戳，和采样序列对不上时间轴；
* 探针失败后 harness 继续跑了 100 多小时，没有任何"出事了"的记录。

护栏锁住三条**具体**的修复（都是可静态检查的）：

1. 服务以 `-u`（无缓冲）启动 → 日志逐行落盘；
2. 探针调用**不得**写成管道（`| stamp`）—— 管道的退出码取最后一条命令，
   探针失败会被当成成功，`probe_failures` 永远是 0，判据 2 形同虚设；
3. 事故现场必须落盘（`incident/INCIDENT.md`）+ 连续失败达阈值即中止。

这些不是"风格检查"：每一条都对应一个**已经发生过的**失效模式。
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
RUN_SH = REPO_ROOT / "tests" / "stability" / "run.sh"


def _text() -> str:
    return RUN_SH.read_text(encoding="utf-8")


def test_run_script_exists() -> None:
    assert RUN_SH.exists(), "tests/stability/run.sh 不存在"


def test_services_run_unbuffered() -> None:
    """★ 服务必须以 `-u` 启动 —— 否则块缓冲让日志在进程崩溃时全丢。"""
    text = _text()
    assert re.search(
        r'"\$\$PY" -u -m aletheia\.focalplane\.server|"\$PY" -u -m aletheia\.focalplane\.server',
        text,
    ), "focalplane 必须用 `python -u` 启动（无缓冲）—— 否则崩溃时日志丢失"


def test_probe_call_is_not_a_pipeline() -> None:
    """★ 探针调用不得写成管道 —— 管道的退出码取最后一条命令，失败会被当成成功。"""
    text = _text()
    # 找出 probe.py 调用所在的那一行块，检查其后没有接 "|"
    match = re.search(r'"\$PY" tests/stability/probe\.py(?:.|\n)*?--seq "\$SEQ"(.*?)\n', text)
    assert match, "找不到 probe.py 调用"
    tail = match.group(1)
    assert "|" not in tail, f"probe.py 调用被接成了管道（退出码会取 stamp 的）：{tail.strip()!r}"


def test_probe_failures_are_counted_from_the_probe_exit_code() -> None:
    """探针失败必须由探针自己的退出码决定，而不是管道/重定向的副作用。"""
    text = _text()
    assert "PROBE_FAIL=$((PROBE_FAIL + 1))" in text
    assert "CONSEC_FAIL=$((CONSEC_FAIL + 1))" in text
    assert "CONSEC_FAIL=0" in text


def test_incident_snapshot_is_written() -> None:
    """事故现场必须落盘 —— 没有工件的事故等于没跑过。"""
    text = _text()
    assert "snapshot_incident" in text
    assert "incident" in text
    assert "INCIDENT.md" in text
    # 崩溃与连续失败两条路径都要调用
    assert text.count("snapshot_incident ") >= 3  # 定义 + 崩溃两处 + 连续失败一处


def test_failure_threshold_is_configurable_and_has_a_default() -> None:
    text = _text()
    assert "--fail-abort" in text
    assert re.search(r"FAIL_ABORT=\$\{FAIL_ABORT:-\d+\}", text), "FAIL_ABORT 缺默认值"


def test_service_logs_are_timestamped() -> None:
    """服务日志逐行加 UTC 时间戳 —— 否则日志与采样序列对不上时间轴。"""
    text = _text()
    assert "stamp()" in text
    assert re.search(r"stamp > \"\$RUN_DIR/focalplane\.log\"", text)
    assert re.search(r"stamp > \"\$RUN_DIR/alethd\.log\"", text)
