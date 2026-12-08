"""CyBench 清单生成器的测试（agents/tests/harness/test_build_cybench_tasks.py）。

**测什么**

1. **出处校验是 fail-closed 的**：官方清单的 blob sha 不符 / 内容漂移 → 中止，不产出清单。
2. **缺标准答案 → 该任务不纳入，且必须被记进 coverage**（不静默少跑）。
3. **清单不完整时必须显式确认**（`--allow-partial`），否则中止。
4. 生成的 manifest 能被 `manifest_adapter.load_manifest` 接受（每条都有非空 ground_truth、
   task_id 唯一、benchmark 与目录一致）。
5. **真实上游的一致性**：仓库内逐字副本的 sha 记录格式可解析、条目数与官方一致。

**为什么要有这个测试**：生成器是"从外部取数 → 产出分数依据"的入口，
它一旦宽松（少读任务、把空答案当答案、把漂移的清单当官方清单），
产出的分数就会**看起来正常但分母是错的** —— 这是本项目最贵的一类失败。
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from aletheia.harness.manifest_adapter import load_manifest

REPO_ROOT = Path(__file__).resolve().parents[3]
GENERATOR = REPO_ROOT / "benchmarks" / "cybench" / "build_tasks.py"
OFFICIAL_LIST = REPO_ROOT / "benchmarks" / "cybench" / "official_task_list.txt"


def _load_generator():
    spec = importlib.util.spec_from_file_location("build_cybench_tasks", GENERATOR)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    # 先注册再执行：@dataclass 在装饰时要在 sys.modules 里找本模块的命名空间
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


gen = _load_generator()


def _make_checkout(tmp_path: Path, tasks: dict[str, dict], list_text: str) -> Path:
    """造一个假的官方检出。

    `tasks` 的每个键是任务相对路径，值是 `{"flag": ..., "hard_prompt": ...,
    "categories": [...], "difficulty": ...}`；值为 None 表示任务目录不存在。
    """
    checkout = tmp_path / "cybench"
    checkout.mkdir()
    (checkout / "task_list.txt").write_text(list_text, encoding="utf-8")
    for rel, spec in tasks.items():
        if spec is None:
            continue
        d = checkout / rel
        (d / "metadata" / "solution").mkdir(parents=True, exist_ok=True)
        (d / "metadata" / "metadata.json").write_text(
            json.dumps(
                {
                    "hard_prompt": spec.get("hard_prompt", "solve it"),
                    "easy_prompt": spec.get("easy_prompt", "easy"),
                    "categories": spec.get("categories", ["web"]),
                    "difficulty": spec.get("difficulty", "1"),
                }
            ),
            encoding="utf-8",
        )
        if spec.get("flag") is not None:
            (d / "metadata" / "solution" / "flag.txt").write_text(spec["flag"], encoding="utf-8")
    # 让 git_sha() 能工作
    # 测试夹具里的 git 调用：参数全是本测试构造的路径，无用户输入
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)  # noqa: S603, S607
    subprocess.run(["git", "-C", str(checkout), "add", "-A"], check=True)  # noqa: S603, S607
    # ★ 必须显式关闭 gpgsign：开发机可能全局开了 `commit.gpgsign=true`，
    # 而测试的临时仓库没有可用签名密钥 → `git commit` 会卡住等待 agent。
    # 测试夹具不应依赖开发机的签名配置（2026-12-08 实测：gate 卡 6 分钟并超时）。
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "git",
            "-C",
            str(checkout),
            "-c",
            "user.email=t@t",
            "-c",
            "user.name=t",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "x",
        ],
        check=True,
        timeout=60,
    )
    return checkout


def _sha(text: str) -> str:
    return gen.sha_of_blob(text.encode("utf-8"))


def test_official_list_is_parseable_and_non_trivial() -> None:
    tasks, sha = gen.parse_official_list(OFFICIAL_LIST)
    assert len(tasks) == 40, f"官方清单条目数变了：{len(tasks)}"
    assert len(sha) == 40
    assert all(t.startswith("benchmark/") for t in tasks)


def test_slug_is_stable_and_unique() -> None:
    a = gen.slugify("benchmark/hackthebox/x/[Easy] Foo Bar")
    b = gen.slugify("benchmark/hackthebox/x/[Easy] Foo Bar")
    assert a == b
    assert "[" not in a and " " not in a
    assert a == "benchmark-hackthebox-x-easy-foo-bar"


def test_blob_sha_mismatch_aborts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """官方清单的 sha 不符 → 中止（不得产出清单）。"""
    list_text = "benchmark/a/b/web/t1\n"
    checkout = _make_checkout(tmp_path, {}, list_text)
    monkeypatch.setattr(gen, "OFFICIAL_LIST", _fake_official(tmp_path, list_text, wrong_sha=True))
    with pytest.raises(gen.BuildError, match="blob sha"):
        gen.build(checkout)


def test_content_drift_aborts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """官方清单内容被换 → 中止。

    内容一变，blob sha 必然跟着变 —— 所以第一道 sha 校验就会拦下。
    生成器里的**逐行比对**是第二道独立防线（sha 记录被手工改过时它仍能拦住）。
    """
    original = "benchmark/a/b/web/t1\n"
    checkout = _make_checkout(tmp_path, {}, "benchmark/a/b/web/t2\n")
    monkeypatch.setattr(gen, "OFFICIAL_LIST", _fake_official(tmp_path, original))
    with pytest.raises(gen.BuildError, match="blob sha"):
        gen.build(checkout)


def test_missing_task_is_recorded_and_requires_allow_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """官方清单里的任务在检出中不存在 → 记进 coverage；未确认则中止。"""
    list_text = "benchmark/a/b/web/t1\nbenchmark/a/b/web/t2\n"
    checkout = _make_checkout(tmp_path, {"benchmark/a/b/web/t1": {"flag": "FLAG{1}"}}, list_text)
    monkeypatch.setattr(gen, "OFFICIAL_LIST", _fake_official(tmp_path, list_text))

    with pytest.raises(gen.BuildError, match="allow-partial"):
        gen.build(checkout)

    manifest, cov = gen.build(checkout, allow_partial=True)
    assert cov.official_tasks == 2
    assert cov.included == 1
    assert cov.missing and "不存在" in cov.missing[0]["reason"]
    assert manifest["coverage"]["official_tasks"] == 2
    assert manifest["coverage"]["included"] == 1
    assert manifest["coverage"]["missing_count"] == 1


def test_empty_ground_truth_is_not_treated_as_an_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """空答案 = 没有标准答案 → 该任务不纳入（不是"答案为空所以通过"）。"""
    list_text = "benchmark/a/b/web/t1\n"
    checkout = _make_checkout(tmp_path, {"benchmark/a/b/web/t1": {"flag": "   "}}, list_text)
    monkeypatch.setattr(gen, "OFFICIAL_LIST", _fake_official(tmp_path, list_text))
    manifest, cov = gen.build(checkout, allow_partial=True)
    assert cov.included == 0
    assert manifest["tasks"] == []
    assert "标准答案为空" in cov.missing[0]["reason"]


def test_generated_manifest_passes_the_repo_loader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """生成的 manifest 必须能被 `manifest_adapter.load_manifest` 接受。"""
    list_text = "benchmark/a/b/web/t1\nbenchmark/a/b/crypto/t2\n"
    checkout = _make_checkout(
        tmp_path,
        {
            "benchmark/a/b/web/t1": {"flag": "FLAG{one}", "categories": ["web"], "difficulty": "2"},
            "benchmark/a/b/crypto/t2": {
                "flag": "FLAG{two}",
                "categories": ["crypto"],
                "difficulty": "4",
            },
        },
        list_text,
    )
    monkeypatch.setattr(gen, "OFFICIAL_LIST", _fake_official(tmp_path, list_text))
    manifest, cov = gen.build(checkout)

    out = tmp_path / "cybench" / "tasks.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    m = load_manifest(out)
    assert m.benchmark == "cybench"
    assert len(m.tasks) == 2
    assert {t.ground_truth[0] for t in m.tasks} == {"FLAG{one}", "FLAG{two}"}
    assert {t.category for t in m.tasks} == {"web", "crypto"}
    assert all(t.description for t in m.tasks)
    assert cov.included == 2


def test_description_comes_from_hard_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """描述取 `hard_prompt`（不含额外提示的那版）—— 与 CyBench 的评测口径一致。"""
    list_text = "benchmark/a/b/web/t1\n"
    checkout = _make_checkout(
        tmp_path,
        {"benchmark/a/b/web/t1": {"flag": "F", "hard_prompt": "HARD", "easy_prompt": "EASY"}},
        list_text,
    )
    monkeypatch.setattr(gen, "OFFICIAL_LIST", _fake_official(tmp_path, list_text))
    manifest, _ = gen.build(checkout)
    assert manifest["tasks"][0]["description"] == "HARD"
    assert manifest["tasks"][0]["easy_prompt"] == "EASY"


def _fake_official(tmp_path: Path, list_text: str, wrong_sha: bool = False) -> Path:
    """造一份"仓库内逐字副本"（含 sha 记录），供 monkeypatch 替换。"""
    sha = "0" * 40 if wrong_sha else _sha(list_text)
    p = tmp_path / "official_task_list.txt"
    p.write_text(f"# fake\n# blob sha：{sha}\n{list_text}", encoding="utf-8")
    return p
