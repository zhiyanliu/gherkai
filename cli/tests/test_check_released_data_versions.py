"""`.github/scripts/check_released_data_versions.py` 的行为护栏：发布链在构建之前的两步检查（ADR 0037 决策 7「加号的纪律」护栏的
「簿记」一项）与它在两条工作流里的位置。

脚本只用标准库与 git。纯函数直接 import 来测；判定连同 git 的读法在临时 git 仓库里造 tag 的正反例、以子进程执行脚本，核退出码与
说明（gate 靠的就是非零退出）：annotated 与轻量 tag 都有，另核浅克隆拒绝检查。真实 GitHub Actions 的 checkout 取回哪些 tag 不在
这里：工作流一侧只核调用方的 checkout 是 `fetch-depth: 0`、检查排在构建之前。
"""
from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / ".github/scripts/check_released_data_versions.py"
WORKFLOWS = REPO / ".github/workflows"


def _mod():
    spec = importlib.util.spec_from_file_location("check_released_data_versions", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclass 在定义时按模块名查 sys.modules
    spec.loader.exec_module(mod)
    return mod


M = _mod()
GUARDED = M.GUARDED_DIR
BASE = f"{GUARDED}/run_record_format_version/3"


# ---- 纯函数 ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("tag, version", [
    ("v1.5.0", (1, 5, 0)), ("v0.0.1", (0, 0, 1)), ("v1.10.20", (1, 10, 20)),
    ("v1.4.0rc1", None), ("v1.4", None), ("1.4.0", None), ("v1.4.0-rc.1", None), ("v1.4.0.1", None),
    ("V1.4.0", None), ("release/v1.4.0", None), ("nightly", None), ("v１.4.0", None),
])
def test_release_version_accepts_only_the_vxyz_form(tag, version):
    assert M.release_version(tag) == version


def test_first_step_lists_the_other_release_tags_not_lower_than_this_one():
    tags = ["v1.4.9", "v1.5.0", "v1.10.0", "v1.9.0", "v2.0.0rc1", "nightly"]
    assert M.not_lower_than("v1.10.0", tags) == [], "按数字比较：1.10.0 大于 1.9.0"
    assert M.not_lower_than("v1.11.0", tags + ["v1.11.0"]) == [], "本次 tag 自身不算"
    assert M.not_lower_than("v1.5.0", tags) == ["v1.9.0", "v1.10.0"], "按版本号升序列出，本次自身不在其中"
    assert M.not_lower_than("v1.9.9", ["v99.0.0rc1", "v2.0.0-beta", "latest"]) == [], "不是 vX.Y.Z 形态的 tag 不参与比较"
    assert M.not_lower_than("v1.5.0", ["v1.05.0"]) == ["v1.05.0"], "版本号相同、名字不同的 tag 也挡住：版本号必须严格大于"


def test_second_step_compares_with_the_nearest_lower_release_by_version():
    tags = ["v1.9.0", "v1.10.0", "v1.4.9", "v1.12.0", "v1.11.0rc1", "nightly"]
    assert M.previous_release("v1.11.0", tags) == "v1.10.0", "按版本号取最近的前一个，不是按名字的字典序"
    assert M.previous_release("v1.12.0", tags) == "v1.10.0", "预发行形态的 tag 不算前一个"
    assert M.previous_release("v1.4.9", tags) is None
    assert M.previous_release("v1.0.0", []) is None


def test_file_problems_reports_missing_and_changed_files_but_not_added_ones():
    released = {"a": "1", "b": "2", "c": "3"}
    assert M.file_problems(released, {"a": "1", "b": "2", "c": "3", "d": "4"}) == ([], []), "只新增文件放行"
    assert M.file_problems(released, {"a": "1", "c": "9"}) == (["b"], ["c"])
    assert M.file_problems({}, {"a": "1"}) == ([], [])


# ---- 临时 git 仓库 --------------------------------------------------------------------------------------------------
@pytest.fixture
def repo(tmp_path, monkeypatch):
    """空的临时仓库；在 git hook 里执行测试时不沿用外层仓库的 GIT_DIR 等变量。"""
    for var in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE"):
        monkeypatch.delenv(var, raising=False)
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    return root


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
         "-c", "tag.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd, check=True, capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout


def _commit(root: Path, files: dict[str, str | None]) -> None:
    """按 files 写入（值为 None 的删去）之后提交一次；没有任何文件时也留一个提交。"""
    for rel, text in files.items():
        path = root / rel
        if text is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "--allow-empty", "-m", "c")


def _tag(root: Path, name: str, *, annotated: bool) -> None:
    if annotated:
        _git(root, "tag", "-a", name, "-m", name)
    else:
        _git(root, "tag", name)


def _check(root: Path, tag: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(SCRIPT), "--tag", tag], cwd=root, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL)


def _errors(r: subprocess.CompletedProcess[str]) -> list[str]:
    return [ln.removeprefix("::error::") for ln in r.stderr.splitlines() if ln.startswith("::error::")]


RELEASED = {f"{BASE}/baseline.json": '{"k": 1}\n', f"{BASE}/samples.json": "[]\n"}


def _released_v150(root: Path, *, annotated: bool = True) -> None:
    _commit(root, {"README.md": "x\n"})
    _tag(root, "v1.4.9", annotated=True)
    _commit(root, RELEASED)
    _tag(root, "v1.5.0", annotated=annotated)


@pytest.mark.parametrize("annotated", [True, False], ids=["annotated", "lightweight"])
def test_only_tag_in_the_repo_passes(repo, annotated):
    _commit(repo, RELEASED)
    _tag(repo, "v1.5.0", annotated=annotated)
    r = _check(repo, "v1.5.0")
    assert r.returncode == 0, r.stderr
    assert "没有别的正式发行 tag" in r.stdout and "没有要对照的数据版本文件" in r.stdout


def test_previous_tag_without_the_directory_has_nothing_to_compare(repo):
    _commit(repo, {"README.md": "x\n"})
    _tag(repo, "v1.4.9", annotated=True)
    _commit(repo, RELEASED)
    _tag(repo, "v1.5.0", annotated=True)
    r = _check(repo, "v1.5.0")
    assert r.returncode == 0, r.stderr
    assert "v1.4.9 里没有数据版本文件" in r.stdout


@pytest.mark.parametrize("prev_annotated, cur_annotated", [(True, False), (False, True)])
def test_unchanged_released_files_and_added_registrations_pass(repo, prev_annotated, cur_annotated):
    _released_v150(repo, annotated=prev_annotated)
    _commit(repo, {f"{BASE}/registrations/new-key.json": "{}\n", "core/gherkai_core/x.py": "y = 1\n"})
    _tag(repo, "v1.5.1", annotated=cur_annotated)
    r = _check(repo, "v1.5.1")
    assert r.returncode == 0, r.stderr
    assert "v1.5.0 里的 2 个数据版本文件在本次都在、内容相同" in r.stdout


@pytest.mark.parametrize("annotated", [True, False], ids=["annotated", "lightweight"])
def test_changed_released_file_blocks_the_release(repo, annotated):
    _released_v150(repo)
    _commit(repo, {f"{BASE}/samples.json": "[1]\n"})
    _tag(repo, "v1.5.1", annotated=annotated)
    r = _check(repo, "v1.5.1")
    assert r.returncode == 1
    errors = _errors(r)
    assert errors[0] == f"{BASE}/samples.json 在 tag v1.5.1 所在的提交里与已发行的 v1.5.0 里内容不同"
    assert len(errors) == 2, "没有改动的那个文件不报"
    _assert_explains_released_files(errors[-1], "v1.5.1", "v1.5.0")


def _assert_explains_released_files(line: str, tag: str, previous: str) -> None:
    """第二步不通过时的说明：为什么不发行，以及没有包含上一个发行与已经包含两种情形各怎么办。"""
    assert line.startswith(f"tag {tag} 所在的提交不能发行：")
    assert "之后的版本靠它们判断同一个数据版本之下的改动是否安全" in line
    assert f"这个提交还没有包含 {previous} 时" in line and f"先把 {previous} 合并进来" in line
    assert "发布时改在包含它的提交上打 tag" in line
    assert f"git checkout {previous} -- <文件>" in line
    assert "要做的改动放进新增的文件，或提高相应的数据版本" in line
    assert "删去" not in line, "缺文件可能只是还没有合入上一个发行，说明不断定文件被删去"


def test_branch_that_does_not_contain_the_latest_release_blocks_with_merge_advice(repo):
    """日常 CI 的演练：分支起点早于最新一次发行，那次发行新增的文件在本提交里没有，同样不通过，说明先给合并那次发行。"""
    _released_v150(repo)
    _git(repo, "branch", "feature", "v1.5.0")
    _commit(repo, {f"{BASE}/registrations/new-key.json": "{}\n"})
    _tag(repo, "v1.5.1", annotated=True)
    _git(repo, "checkout", "-q", "feature")
    _commit(repo, {"README.md": "feature\n"})
    _tag(repo, "v99.0.0", annotated=True)
    r = _check(repo, "v99.0.0")
    assert r.returncode == 1
    errors = _errors(r)
    assert errors[0] == (f"已发行的 v1.5.1 里有 {BASE}/registrations/new-key.json，"
                         "tag v99.0.0 所在的提交里没有这个文件")
    assert len(errors) == 2
    _assert_explains_released_files(errors[-1], "v99.0.0", "v1.5.1")


def test_missing_released_file_blocks_the_release(repo):
    _released_v150(repo)
    _commit(repo, {f"{BASE}/baseline.json": None})
    _tag(repo, "v1.5.1", annotated=True)
    r = _check(repo, "v1.5.1")
    assert r.returncode == 1
    assert _errors(r)[0] == f"已发行的 v1.5.0 里有 {BASE}/baseline.json，tag v1.5.1 所在的提交里没有这个文件"


def test_missing_directory_blocks_the_release_naming_every_file(repo):
    _released_v150(repo)
    _git(repo, "rm", "-r", "-q", GUARDED)
    _commit(repo, {})
    _tag(repo, "v1.5.1", annotated=True)
    r = _check(repo, "v1.5.1")
    assert r.returncode == 1
    missing = [e for e in _errors(r) if e.startswith("已发行的 v1.5.0 里有 ")]
    assert len(missing) == 2 and all(p in "\n".join(missing) for p in RELEASED)


def test_only_the_guarded_tree_is_compared(repo):
    """受守的是数据版本目录整树：同名前缀的兄弟目录与目录外的文件可以改。"""
    outside = {f"{GUARDED}_notes/a.json": "1\n", "core/tests/fixtures/official_worker_events.json": "[]\n"}
    _commit(repo, {**RELEASED, **outside})
    _tag(repo, "v1.5.0", annotated=True)
    _commit(repo, {f"{GUARDED}_notes/a.json": "2\n", "core/tests/fixtures/official_worker_events.json": "[1]\n"})
    _tag(repo, "v1.5.1", annotated=True)
    assert _check(repo, "v1.5.1").returncode == 0


def test_changed_file_in_the_tagged_commit_blocks_even_if_the_working_tree_matches(repo):
    """受守的是 tag 所在提交里的文件，不读工作区。"""
    _released_v150(repo)
    _commit(repo, {f"{BASE}/samples.json": "[1]\n"})
    _tag(repo, "v1.5.1", annotated=True)
    (repo / BASE / "samples.json").write_text(RELEASED[f"{BASE}/samples.json"], encoding="utf-8")  # 工作区改回、未提交
    assert _check(repo, "v1.5.1").returncode == 1


def test_uncommitted_change_in_the_working_tree_does_not_block(repo):
    _released_v150(repo)
    _commit(repo, {"README.md": "y\n"})
    _tag(repo, "v1.5.1", annotated=True)
    (repo / BASE / "samples.json").write_text("dirty\n", encoding="utf-8")  # 工作区改坏、未提交
    (repo / BASE / "baseline.json").unlink()
    assert _check(repo, "v1.5.1").returncode == 0


def test_second_step_uses_the_nearest_lower_version_not_the_latest_tag(repo):
    """对照对象按版本号取：最后打下的 tag 不一定是版本号最近的那一个。"""
    _commit(repo, {f"{BASE}/baseline.json": "A\n"})
    _tag(repo, "v1.10.0", annotated=True)
    _commit(repo, {f"{BASE}/baseline.json": "B\n"})
    _tag(repo, "v1.9.0", annotated=True)  # 版本号较小、后打下
    _git(repo, "checkout", "-q", "v1.10.0")
    _commit(repo, {"README.md": "x\n"})
    _tag(repo, "v1.11.0", annotated=True)
    assert _check(repo, "v1.11.0").returncode == 0, "应对照 v1.10.0（内容相同），而不是 v1.9.0"


def test_tag_not_above_every_release_tag_is_refused(repo):
    _released_v150(repo)
    _commit(repo, {"README.md": "y\n"})
    _tag(repo, "v1.6.0", annotated=True)
    _git(repo, "checkout", "-q", "v1.5.0")
    _tag(repo, "v1.5.1", annotated=False)
    r = _check(repo, "v1.5.1")
    assert r.returncode == 1
    [error] = _errors(r)
    assert error.startswith("tag v1.5.1 不能发行：仓库里已有版本号不小于它的正式发行 tag v1.6.0。")
    assert "发行只按版本号递增，不给较旧的版本补发" in error
    assert "换一个大于 v1.6.0 的版本号" in error
    assert "打了却没有发出任何产物的 tag 先从远端与本地删去" in error
    assert "只单独重新运行失败的那个 job，不重新运行整个发布" in error
    _tag(repo, "v1.4.0", annotated=False)
    r = _check(repo, "v1.4.0")
    assert r.returncode == 1
    assert "仓库里已有 4 个版本号不小于它的正式发行 tag，其中最大的是 v1.6.0。" in _errors(r)[0]


def test_both_steps_are_reported_together(repo):
    _released_v150(repo)
    _commit(repo, {f"{BASE}/samples.json": "[1]\n"})
    _tag(repo, "v1.5.1", annotated=True)
    _git(repo, "tag", "v1.6.0", "v1.5.0")
    r = _check(repo, "v1.5.1")
    assert r.returncode == 1
    errors = _errors(r)
    assert errors[0].startswith("tag v1.5.1 不能发行：") and errors[-1].startswith("tag v1.5.1 所在的提交不能发行：")


def test_non_release_tags_take_part_in_neither_step(repo):
    _released_v150(repo)
    _commit(repo, {f"{BASE}/samples.json": "changed\n"})
    for name in ("v1.5.1rc1", "v9.9.9-test", "nightly", "release/v9.0.0"):
        _tag(repo, name, annotated=False)
    _git(repo, "checkout", "-q", "v1.5.0")
    _commit(repo, {"README.md": "y\n"})
    _tag(repo, "v1.5.1", annotated=True)
    r = _check(repo, "v1.5.1")
    assert r.returncode == 0, r.stderr
    assert "v1.5.0 里的 2 个数据版本文件" in r.stdout, "对照的是 v1.5.0，不是改过文件的预发行 tag"


# ---- 无法检查 -------------------------------------------------------------------------------------------------------
def test_shallow_clone_is_refused(repo, tmp_path):
    """浅克隆只带着取回的提交上的 tag：这里看得到的只有 v1.5.1，两步都会没有可比对象，所以不检查。"""
    _released_v150(repo)
    _commit(repo, {f"{BASE}/samples.json": "[1]\n"})
    _tag(repo, "v1.5.1", annotated=True)
    clone = tmp_path / "shallow"
    _git(tmp_path, "clone", "-q", "--depth", "1", repo.as_uri(), str(clone))
    assert _git(clone, "tag", "--list").split() == ["v1.5.1"], "前提：浅克隆看不到更早的 tag"
    r = _check(clone, "v1.5.1")
    assert r.returncode == 2
    assert "浅克隆" in r.stderr and "fetch-depth: 0" in r.stderr
    assert _check(repo, "v1.5.1").returncode == 1, "同一组 tag 在完整的仓库里不能发行"


def test_unknown_tag_malformed_tag_and_non_repository_cannot_be_checked(repo, tmp_path):
    _released_v150(repo)
    r = _check(repo, "v1.5.1")
    assert r.returncode == 2 and "仓库里没有 tag v1.5.1" in r.stderr
    _tag(repo, "v1.5.1rc1", annotated=False)
    r = _check(repo, "v1.5.1rc1")
    assert r.returncode == 2 and "不是 vX.Y.Z 形态" in r.stderr
    outside = tmp_path / "plain"
    outside.mkdir()
    r = _check(outside, "v1.5.0")
    assert r.returncode == 2 and r.stderr.startswith("::error::执行 git ")


# ---- 两条工作流 -----------------------------------------------------------------------------------------------------
def _jobs(workflow: str) -> dict:
    return yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))["jobs"]


def _calls_check(step: dict) -> bool:
    return SCRIPT.name in step.get("run", "")


def _index(steps: list[dict], pred, what: str) -> int:
    found = [i for i, s in enumerate(steps) if pred(s)]
    assert len(found) == 1, f"应恰有一步{what}，实际 {len(found)} 步"
    return found[0]


def test_check_runs_in_the_release_build_job_and_the_ci_gate_rehearsal_with_full_history():
    """调用方恰是这两个 job；两处的 checkout 都取回全部 tag（浅克隆时脚本拒绝检查，这里在配置上先挡住）、执行之前装了 uv。"""
    users: dict[str, list[str]] = {}
    for workflow in ("ci.yml", "release.yml"):
        for job_id, job in _jobs(workflow).items():
            steps = job.get("steps", [])
            if not any(_calls_check(s) for s in steps):
                continue
            users.setdefault(workflow, []).append(job_id)
            checkout = steps[_index(steps, lambda s: str(s.get("uses", "")).startswith("actions/checkout@"), "checkout")]
            assert checkout.get("with", {}).get("fetch-depth") == 0, f"{workflow} 的 {job_id} 要整仓 checkout，否则看不全 tag"
            uv = _index(steps, lambda s: str(s.get("uses", "")).startswith("astral-sh/setup-uv@"), "装 uv")
            assert uv < _index(steps, _calls_check, "执行检查")
    assert users == {"ci.yml": ["build-smoke"], "release.yml": ["build"]}


def _assert_failure_stops_the_job(job: dict, step: dict, where: str) -> None:
    """检查失败即停：执行检查的那一步无条件执行、失败不放行，所在的 job 也不把失败当成功。"""
    assert "if" not in step, f"{where}：执行检查的那一步不带条件，每次都执行"
    assert "continue-on-error" not in step, f"{where}：执行检查的那一步失败时 job 要停下"
    assert "continue-on-error" not in job, f"{where}：所在的 job 失败时不放行下游"


def test_release_build_job_checks_this_tag_after_the_shape_check_and_before_building():
    job = _jobs("release.yml")["build"]
    steps = job["steps"]
    shape = _index(steps, lambda s: s.get("id") == "tag", "tag 形态检查")
    check = _index(steps, _calls_check, "执行检查")
    build = _index(steps, lambda s: s.get("run", "").lstrip().startswith("uv build"), "uv build")
    assert shape < check < build
    assert steps[check]["run"].strip() == (
        f'uv run --no-project python .github/scripts/{SCRIPT.name} --tag "${{GITHUB_REF_NAME}}"')
    _assert_failure_stops_the_job(job, steps[check], "release.yml 的 build")


def test_ci_gate_rehearsal_checks_the_local_tag_after_tagging_and_before_building():
    job = _jobs("ci.yml")["build-smoke"]
    steps = job["steps"]
    step = steps[_index(steps, _calls_check, "执行检查")]
    lines = [ln.strip() for ln in step["run"].splitlines()]
    tag = _index([{"run": ln} for ln in lines], lambda s: " tag -a v99.0.0 " in s["run"], "打本地 tag")
    check = _index([{"run": ln} for ln in lines], _calls_check, "执行检查")
    build = _index([{"run": ln} for ln in lines], lambda s: s["run"].startswith("uv build"), "uv build")
    untag = _index([{"run": ln} for ln in lines], lambda s: s["run"] == "git tag -d v99.0.0", "删本地 tag")
    assert tag < check < build < untag
    assert lines[check] == f"uv run --no-project python .github/scripts/{SCRIPT.name} --tag v99.0.0"
    assert lines[0] == "set -euo pipefail", "检查失败时这一步要停下"
    assert not [ln for ln in lines if re.match(r"set\s+\+\w*e", ln) or "+o errexit" in ln], \
        "演练里不关掉失败即停"
    _assert_failure_stops_the_job(job, step, "ci.yml 的 build-smoke")
