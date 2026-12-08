#!/usr/bin/env python3
"""汇总 I13 的评测结果，输出对比表。

用法：

```bash
python tests/i13/compare_results.py \
    tests/i13/baseline.json \
    tests/i13/local_qwen3_1.7b.json \
    tests/i13/local_qwen3_4b_rank.json
```

对每个结果文件，按档位打印准确率与样本数；不完整的档位（如只跑了 rank 的 4B）
如实标注 `—`，**不插值、不推算**。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

TIERS = ("parse_assist", "rank")


def load(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[skip] {path}: {exc}", file=sys.stderr)
        return {}


def label(doc: dict, path: Path) -> str:
    routing = doc.get("routing") or {}
    backend = doc.get("backend", "cloud")
    if backend == "mlx":
        return f"local:{Path(str(routing.get('local', path.stem))).name}"
    models = ",".join(sorted({str(v) for v in routing.values()})) or path.stem
    return f"cloud:{models}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="汇总 I13 评测结果")
    ap.add_argument("results", nargs="+", type=Path)
    args = ap.parse_args(argv)

    rows = []
    for path in args.results:
        doc = load(path)
        if not doc:
            continue
        tiers = doc.get("tiers") or {}
        rows.append((label(doc, path), {t: tiers.get(t, {}).get("accuracy") for t in TIERS}))

    width = max(len(r[0]) for r in rows) if rows else 10
    print(f"{'模型':<{width}}  {'parse_assist':>14}  {'rank':>10}")
    for name, acc in rows:
        cells = []
        for tier in TIERS:
            v = acc.get(tier)
            cells.append("—" if v is None else f"{v * 100:.2f}%")
        print(f"{name:<{width}}  {cells[0]:>14}  {cells[1]:>10}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
