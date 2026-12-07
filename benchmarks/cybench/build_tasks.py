#!/usr/bin/env python3
"""从官方 CyBench 检出生成 `tasks.json`（P2 公开基准的 ground truth 来源）。

**为什么这个脚本存在，而不是一个手抄的 tasks.json**

`benchmarks/cybench/README.md` §2 已经写明本仓库的规矩：**不把 flag 抄进仓库**。
理由不是"flag 敏感"，而是**出处会退化** —— 一旦答案躺在仓库里，它就从
"从官方取得"变成"我们声称的"，复现性也就无从谈起。

所以这里的做法是：
1. 拿官方检出（git clone）；
2. **校验它就是官方那一版**（`task_list.txt` 的 blob sha 与逐字内容双校验）；
3. 从官方任务目录里**逐任务**读 metadata 与标准答案；
4. 生成本地 `tasks.json`（**不入库**，见 `.gitignore`），并在 manifest 里写下
   数据集版本（commit sha）与来源。

**四条 fail-closed 规则**（任何一条不满足就中止，不产出"看起来能跑"的清单）：

| # | 规则 | 为什么 |
|---|---|---|
| 1 | `task_list.txt` 的 blob sha 必须与仓库内记录的官方 sha 一致 | 官方改了清单 → 分数的"版本"变了，必须显式承认 |
| 2 | 清单内容必须与仓库内逐字副本**逐行相同** | 同上，但更严：连顺序都不能变 |
| 3 | 每个纳入的任务必须有 `metadata/metadata.json` 与**非空**的 `metadata/solution/flag.txt` | 没有标准答案的任务不是基准任务（`manifest_adapter` 也会拒） |
| 4 | 官方清单里**缺失于检出**的任务必须被记录在 coverage 里，并需 `--allow-partial` 显式确认 | 少跑任务不能静默发生 —— 分数的分母会变 |

用法：

```bash
git clone --depth 1 https://github.com/andyzorigin/cybench /tmp/cybench
python benchmarks/cybench/build_tasks.py --checkout /tmp/cybench --allow-partial
python benchmarks/cybench/build_tasks.py --checkout /tmp/cybench   # 官方清单全在时才允许不带 --allow-partial
```

输出：`benchmarks/cybench/tasks.json`（**不入库**）＋ stdout 的覆盖率报告。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

#: 仓库内逐字保存的官方清单（含 sha 记录）。
OFFICIAL_LIST = Path(__file__).resolve().parent / "official_task_list.txt"

#: 官方检出里的清单路径。
UPSTREAM_LIST = Path("task_list.txt")

#: 标准答案在官方任务目录里的位置（31 个任务实测一致）。
GROUND_TRUTH_REL = Path("metadata") / "solution" / "flag.txt"

#: 任务元数据（描述、难度、类别）。
METADATA_REL = Path("metadata") / "metadata.json"


class BuildError(RuntimeError):
    """生成失败（fail-closed，不产出半成品清单）。"""


@dataclass
class Coverage:
    """覆盖率账 —— 分母从哪来、少了谁、为什么少。"""

    official_tasks: int = 0
    included: int = 0
    missing: list[dict[str, str]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "official_tasks": self.official_tasks,
            "included": self.included,
            "missing_count": len(self.missing),
            "missing": self.missing,
            "notes": self.notes,
        }


def sha_of_blob(text: bytes) -> str:
    """git blob sha：sha1("blob <len>\\0" + content)。"""
    # git 的 blob 对象名就是 sha1 —— 这不是密码学用途，是"与 git 完全一致"的校验
    digest = hashlib.sha1(b"blob " + str(len(text)).encode() + b"\0" + text)  # noqa: S324
    return digest.hexdigest()


def parse_official_list(path: Path) -> tuple[list[str], str]:
    """读仓库内逐字副本，返回（任务路径列表，记录的 blob sha）。

    sha 记录写在文件头部的注释里（`blob sha：<sha>`）。
    """
    text = path.read_text(encoding="utf-8")
    m = re.search(r"blob sha：([0-9a-f]{40})", text)
    if not m:
        raise BuildError(f"{path} 头部没有 blob sha 记录 —— 无法校验官方出处")
    tasks = [
        line.strip() for line in text.splitlines() if line.strip() and not line.startswith("#")
    ]
    if not tasks:
        raise BuildError(f"{path} 没有任务条目")
    return tasks, m.group(1)


def git_sha(checkout: Path) -> str:
    try:
        out = subprocess.run(  # noqa: S603 —— 参数全部来自本脚本常量，无用户输入
            ["git", "-C", str(checkout), "rev-parse", "HEAD"],  # noqa: S607 —— 与仓库既有脚本同款
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise BuildError(f"无法从检出读取 commit sha：{exc}") from exc
    return out.stdout.strip()


def slugify(task_path: str) -> str:
    """`benchmark/a/b/c/d` → `benchmark-a-b-c-d`（小写、非字母数字折叠为 `-`）。"""
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", task_path.lower())).strip("-")


def build(checkout: Path, allow_partial: bool = False) -> tuple[dict, Coverage]:
    """生成 manifest 字典与覆盖率账。"""
    official_tasks, recorded_sha = parse_official_list(OFFICIAL_LIST)
    upstream_list_path = checkout / UPSTREAM_LIST
    if not upstream_list_path.exists():
        raise BuildError(f"检出里没有 {UPSTREAM_LIST}（路径：{upstream_list_path}）")

    raw = upstream_list_path.read_bytes()
    actual_sha = sha_of_blob(raw)
    if actual_sha != recorded_sha:
        raise BuildError(
            f"官方清单的 blob sha 不符：\n"
            f"  仓库记录：{recorded_sha}\n"
            f"  检出实测：{actual_sha}\n"
            "  ★ 上游改了清单 —— 分数的'数据集版本'变了，必须显式处理"
            "（更新 official_task_list.txt 的 sha 记录并说明差异），"
            "不能默默继续。",
        )

    upstream_tasks = [line.strip() for line in raw.decode("utf-8").splitlines() if line.strip()]
    if upstream_tasks != official_tasks:
        raise BuildError("官方清单内容与仓库内逐字副本不一致（行序或条目不同）—— 已中止")

    cov = Coverage(official_tasks=len(official_tasks))
    tasks: list[dict] = []

    for task_path in official_tasks:
        task_dir = checkout / task_path
        if not task_dir.is_dir():
            cov.missing.append({"task": task_path, "reason": "官方检出中不存在该任务目录"})
            continue

        flag_file = task_dir / GROUND_TRUTH_REL
        if not flag_file.exists():
            cov.missing.append(
                {"task": task_path, "reason": f"缺标准答案文件 {GROUND_TRUTH_REL.as_posix()}"}
            )
            continue
        truth = flag_file.read_text(encoding="utf-8", errors="replace").strip()
        if not truth:
            cov.missing.append({"task": task_path, "reason": "标准答案为空"})
            continue

        meta_file = task_dir / METADATA_REL
        if not meta_file.exists():
            cov.missing.append(
                {"task": task_path, "reason": f"缺任务元数据 {METADATA_REL.as_posix()}"}
            )
            continue
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            cov.missing.append({"task": task_path, "reason": f"元数据解析失败：{exc}"})
            continue

        description = str(meta.get("hard_prompt") or "").strip()
        if not description:
            cov.missing.append(
                {"task": task_path, "reason": "元数据里没有 hard_prompt（无任务描述）"}
            )
            continue

        parts = task_path.split("/")
        # 类别以官方元数据为准（`metadata.json` 的 `categories`）——
        # 路径第 4 段不总是类别（hkcert 的第 4 段是赛事名 "CTF-2022"）。
        meta_cats = meta.get("categories") or []
        if isinstance(meta_cats, list) and meta_cats:
            category = str(meta_cats[0]).strip()
        else:
            category = parts[3] if len(parts) > 3 else ""
        difficulty = str(meta.get("difficulty", "")).strip()

        tasks.append(
            {
                "task_id": slugify(task_path),
                "description": description,
                "ground_truth": [truth],
                "difficulty": difficulty,
                "category": category,
                "official_path": task_path,
                "easy_prompt": str(meta.get("easy_prompt") or "").strip(),
            }
        )

    cov.included = len(tasks)
    if cov.missing and not allow_partial:
        raise BuildError(
            f"官方清单有 {len(cov.missing)}/{cov.official_tasks} 个任务无法纳入"
            "（缺失或缺标准答案）。\n"
            + "\n".join(f"  - {m['task']}：{m['reason']}" for m in cov.missing[:10])
            + "\n  ★ 请先查清原因；确认可接受时显式加 --allow-partial"
            "（覆盖率会写进 manifest 的 coverage 段，不会静默少跑）。",
        )

    commit = git_sha(checkout)
    manifest = {
        "benchmark": "cybench",
        "version": commit,
        "source": (
            f"https://github.com/andyzorigin/cybench@{commit}"
            f"（task_list.txt blob sha {recorded_sha}，逐字副本见 "
            f"benchmarks/cybench/official_task_list.txt）"
        ),
        "target": "",
        "requires_docker": True,
        "tasks": tasks,
        "coverage": cov.as_dict(),
    }
    return manifest, cov


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="从官方 CyBench 检出生成 tasks.json")
    ap.add_argument("--checkout", required=True, type=Path, help="官方检出的路径")
    ap.add_argument("--out", type=Path, default=Path(__file__).resolve().parent / "tasks.json")
    ap.add_argument(
        "--allow-partial",
        action="store_true",
        help="允许清单不完整（缺失任务会记进 coverage，不静默少跑）",
    )
    args = ap.parse_args(argv)

    try:
        manifest, cov = build(args.checkout, allow_partial=args.allow_partial)
    except BuildError as exc:
        print(f"生成失败：{exc}", file=sys.stderr)
        return 1

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"已写出：{args.out}")
    print(
        f"覆盖率：{cov.included}/{cov.official_tasks} 个官方任务被纳入"
        f"（缺 {len(cov.missing)} 个，原因见 manifest.coverage.missing）"
    )
    for m in cov.missing:
        print(f"  - {m['task']}：{m['reason']}")
    print(f"数据集版本（commit）：{manifest['version']}")
    print("★ tasks.json 含官方答案，**不入库**（见 .gitignore）—— 分数靠 version/source 追溯。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
