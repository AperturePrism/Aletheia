#!/usr/bin/env python3
"""采集 bizlogic 靶场的真实观测（供 I13 留出集构造）。

# 为什么需要它

`labs/bizlogic/last_run.json` 只有 12 条 probe_log —— 远不足以构造
「parse/rank 各 ≥200 条」的留出集（`DEC-2026-12-08-i13-quality-basis`）。
本脚本对**运行中的靶场**发一组**参数化但真实**的请求，把每条
`(方法, 路径, 用户, 状态码, 响应前缀)` 记录下来，产出与 `probe_log`
同构的观测文件。

# 与"合成数据"的区别

每一条都是**打到靶场上的真实 HTTP 响应**，不是编造的 body。
参数矩阵（用户 × 订单 id × 金额 × 端点）只是决定**打哪些请求**，
不决定响应内容 —— 响应由应用逻辑产生。

# 安全边界

只允许指向回环/私网地址（`--base` 默认 `http://127.0.0.1:8080`），
且拒绝公网目标：这是靶场采集器，不是扫描器。

# 用法

```bash
python labs/bizlogic/app.py &                 # 起靶场
python tests/i13/collect_lab_observations.py  # 采集 → labs/bizlogic/observations_<date>.json
```
"""

from __future__ import annotations

import argparse
import contextlib
import ipaddress
import json
import sys
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

#: 靶场的六个缺陷端点（与 `labs/bizlogic/app.py` 的 BL1–BL6 对应）。
DEFECTS = [
    {"violation_type": "BL1_IDOR", "endpoint_key": "GET /api/orders/{id}"},
    {"violation_type": "BL2_TAMPERING", "endpoint_key": "POST /api/checkout"},
    {"violation_type": "BL3_FLOW_BYPASS", "endpoint_key": "POST /api/orders/{id}/ship"},
    {"violation_type": "BL4_QUOTA_BYPASS", "endpoint_key": "POST /api/coupon/redeem"},
    {"violation_type": "BL5_PRIVILEGE_CHAIN", "endpoint_key": "POST /api/admin/users/{id}/promote"},
    {"violation_type": "BL6_RACE", "endpoint_key": "POST /api/transfer"},
]


def _assert_local(base: str) -> None:
    host = urlparse(base).hostname or ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if host not in ("localhost",):
            raise SystemExit(f"拒绝非回环/私网目标：{host}") from None
        return
    if not (ip.is_loopback or ip.is_private):
        raise SystemExit(f"拒绝非回环/私网目标：{host}")


def _request(base: str, method: str, path: str, user: str | None, body: dict | None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if user:
        headers["X-Auth-User"] = user
    req = urllib.request.Request(  # noqa: S310 —— 目标限定回环/私网（_assert_local）
        base + path, data=data, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310 —— 仅回环靶场
            text = resp.read().decode("utf-8", "replace")
            code = resp.status
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", "replace")
        code = exc.code
    except OSError as exc:
        raise SystemExit(f"靶场不可达（{base}）：{exc}") from exc
    return {
        "method": method,
        "path": path,
        "user": user,
        "code": code,
        "body_prefix": text[:400],
    }


def collect(base: str, rounds: int) -> list[dict]:
    log: list[dict] = []

    def hit(method: str, path: str, user: str | None, body: dict | None = None) -> dict:
        entry = _request(base, method, path, user, body)
        log.append(entry)
        return entry

    users = ["alice", "bob"]
    # 每个用户先下一单，拿到可用的订单 id 与状态。
    order_ids: list[int] = []
    for i in range(rounds):
        user = users[i % len(users)]
        total = round(10.0 + (i * 7.5) % 500, 2)
        created = hit("POST", "/api/checkout", user, {"total": total})
        # 解析失败说明靶场行为不符预期；记不到 id 就跳过这一轮，
        # 不把异常当成"没有订单"继续跑（后面的观测会指向错误 id）。
        with contextlib.suppress(KeyError, ValueError, json.JSONDecodeError):
            order_ids.append(int(json.loads(created["body_prefix"])["order"]["id"]))

    # 观测矩阵：每个订单用**另一个用户**读（BL1 的观测面）、换状态、动金额。
    for i, oid in enumerate(order_ids):
        other = users[(i + 1) % len(users)]
        hit("GET", f"/api/orders/{oid}", other)  # 跨用户读取（IDOR 观测）
        hit("GET", f"/api/orders/{oid}", users[i % len(users)])  # 本人读取（对照）
        hit("POST", f"/api/orders/{oid}/ship", other)  # 流程绕过观测
        hit("POST", "/api/coupon/redeem", other, {"code": "SAVE10"})
        hit("POST", "/api/admin/users/2/promote", other)
        hit("POST", "/api/transfer", other, {"to": "alice", "amount": 1.5})
        hit("GET", "/api/state", None)
        # 未认证与不存在的订单：负样本（金标准应能区分）。
        hit("GET", f"/api/orders/{oid}", None)
    # 覆盖面扩充（2026-12-08）：不同状态码与响应形态会产生**不同的结构模式**，
    # 这才是留出集需要的"独立样本"——重复同一请求换 id 不算。
    hit("GET", "/health", None)
    hit("GET", "/", None)
    hit("GET", "/api/state", "alice")
    hit("GET", "/api/state", None)
    hit("GET", "/api/orders/999999", "alice")
    hit("GET", "/api/orders/999999", None)
    hit("GET", "/api/orders/not-a-number", "alice")
    hit("GET", "/no-such-endpoint", "alice")
    hit("POST", "/api/checkout", None, {"total": 1.0})  # 未认证
    hit("POST", "/api/checkout", "alice", {})  # 缺 total
    hit("POST", "/api/checkout", "alice", {"total": "abc"})  # 类型错误
    hit("POST", "/api/coupon/redeem", "alice", {"code": "BAD"})
    hit("POST", "/api/admin/users/1/promote", "alice")  # 非管理员
    hit("POST", "/api/transfer", "alice", {"to": "bob", "amount": -5})  # 负数
    hit("POST", "/api/transfer", "alice", {"to": "bob", "amount": 999999})
    hit("POST", "/api/orders/999999/ship", "alice")
    return log


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="采集 bizlogic 靶场的真实观测")
    ap.add_argument("--base", default="http://127.0.0.1:8080")
    ap.add_argument("--rounds", type=int, default=40, help="下单轮数（每轮约 10 条观测）")
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args(argv)

    _assert_local(args.base)
    log = collect(args.base, args.rounds)

    out = args.out or Path("labs/bizlogic") / f"observations_{datetime.now(UTC):%Y%m%d}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "lab": "bizlogic",
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "source": f"collect_lab_observations.py --base {args.base} --rounds {args.rounds}",
        "note": "真实靶场观测（回环）；每条形如 last_run.json 的 probe_log 条目",
        "per_defect": DEFECTS,
        "probe_log": log,
    }
    out.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"已写出：{out}（{len(log)} 条观测）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
