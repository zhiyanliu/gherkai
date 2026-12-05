"""`.github/scripts/check_release_version.py` 的行为护栏：发布链在构建之前的版本号递增检查（ADR 0037 决策 8「tag 触发全链」）与它在
两条工作流里的位置。

脚本只用标准库与 git。纯函数直接 import 来测；判定连同 git 的读法在临时 git 仓库里造 tag 的正反例、以真实子进程执行脚本，比对退出码与
两个输出流的整份（gate 靠的就是非零退出）：annotated 与轻量 tag 都有，另核浅克隆拒绝检查。真实 GitHub Actions 的 checkout 取回哪些 tag
不在这里：工作流一侧只核调用方的 checkout 是 `fetch-depth: 0`、检查排在构建之前。
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from _exits import WorkerExit, process_exit, worker_env

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / ".github/scripts/check_release_version.py"
WORKFLOWS = REPO / ".github/workflows"


def _mod():
    spec = importlib.util.spec_from_file_location("check_release_version", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclass 在定义时按模块名查 sys.modules
    spec.loader.exec_module(mod)
    return mod


M = _mod()


# ---- 纯函数 ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("tag, version", [
    ("v1.5.0", (1, 5, 0)), ("v0.0.1", (0, 0, 1)), ("v1.10.20", (1, 10, 20)),
    ("v1.4.0rc1", None), ("v1.4", None), ("1.4.0", None), ("v1.4.0-rc.1", None), ("v1.4.0.1", None),
    ("V1.4.0", None), ("release/v1.4.0", None), ("nightly", None), ("v１.4.0", None),
])
def test_release_version_accepts_only_the_vxyz_form(tag, version):
    assert M.release_version(tag) == version


def test_not_lower_than_lists_the_other_release_tags_not_lower_than_this_one():
    tags = ["v1.4.9", "v1.5.0", "v1.10.0", "v1.9.0", "v2.0.0rc1", "nightly"]
    assert M.not_lower_than("v1.10.0", tags) == [], "按数字比较：1.10.0 大于 1.9.0"
    assert M.not_lower_than("v1.11.0", tags + ["v1.11.0"]) == [], "本次 tag 自身不算"
    assert M.not_lower_than("v1.5.0", tags) == ["v1.9.0", "v1.10.0"], "按版本号升序列出，本次自身不在其中"
    assert M.not_lower_than("v1.9.9", ["v99.0.0rc1", "v2.0.0-beta", "latest"]) == [], "不是 vX.Y.Z 形态的 tag 不参与比较"
    assert M.not_lower_than("v1.5.0", ["v1.05.0"]) == ["v1.05.0"], "版本号相同、名字不同的 tag 也挡住：版本号必须严格大于"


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


def _commit(root: Path, name: str) -> None:
    """写一个文件之后提交一次：每个 tag 打在各自的提交上。"""
    (root / name).write_text(f"{name}\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", name)


def _tag(root: Path, name: str, *, annotated: bool) -> None:
    if annotated:
        _git(root, "tag", "-a", name, "-m", name)
    else:
        _git(root, "tag", name)


def _tags_on_commits(root: Path, names: list[str], *, annotated: bool = True) -> None:
    for name in names:
        _commit(root, name.replace("/", "_"))
        _tag(root, name, annotated=annotated)


def _env(tmp_path: Path) -> dict[str, str]:
    """执行脚本的环境：git 找仓库时不越过 tmp_path（tmp_path 之外有仓库时，「不在仓库里」那一格照样成立）。"""
    return worker_env(GIT_CEILING_DIRECTORIES=str(tmp_path))


def _check(cwd: Path, tag: str, tmp_path: Path) -> WorkerExit:
    return process_exit([sys.executable, str(SCRIPT), "--tag", tag], env=_env(tmp_path), cwd=cwd, timeout=60)


_REFUSED_ADVICE = ("发行只按版本号递增，不给较旧的版本补发。要发布新的改动，换一个大于 {newest} 的版本号打 tag，打了却没有发出任何产物的"
                   " tag 先从远端与本地删去；要补齐已发行版本缺的产物，只单独重新运行失败的那个 job，不重新运行整个发布")


# ---- 可以发行 -------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("annotated", [True, False], ids=["annotated", "lightweight"])
def test_the_only_release_tag_in_the_repo_can_be_released(repo, tmp_path, annotated):
    _tags_on_commits(repo, ["v1.5.0"], annotated=annotated)
    assert _check(repo, "v1.5.0", tmp_path) == WorkerExit(0, "tag v1.5.0 可以发行：仓库里没有别的正式发行 tag\n", "")


@pytest.mark.parametrize("annotated", [True, False], ids=["annotated", "lightweight"])
def test_a_tag_above_every_release_tag_can_be_released(repo, tmp_path, annotated):
    """按数字比较：v1.10.0 在名字的字典序里排在 v1.9.0 之前，版本号却更大。"""
    _tags_on_commits(repo, ["v1.4.9", "v1.9.0"])
    _tags_on_commits(repo, ["v1.10.0"], annotated=annotated)
    assert _check(repo, "v1.10.0", tmp_path) == WorkerExit(
        0, "tag v1.10.0 可以发行：版本号大于仓库里其它每一个正式发行 tag\n", "")


@pytest.mark.parametrize("released, expected", [
    ([], "tag v1.5.1 可以发行：仓库里没有别的正式发行 tag\n"),
    (["v1.5.0"], "tag v1.5.1 可以发行：版本号大于仓库里其它每一个正式发行 tag\n"),
], ids=["no-release-tag", "one-release-tag"])
def test_tags_of_another_form_take_no_part_even_with_a_higher_number(repo, tmp_path, released, expected):
    """不是 vX.Y.Z 形态的 tag 不参与比较：它们的数字比本次大也不挡住，也不算「别的正式发行 tag」。"""
    _tags_on_commits(repo, released)
    _tags_on_commits(repo, ["v1.5.2rc1", "v9.9.9-test", "nightly", "release/v9.0.0", "v99.0.0rc1"], annotated=False)
    _tags_on_commits(repo, ["v1.5.1"])
    assert _check(repo, "v1.5.1", tmp_path) == WorkerExit(0, expected, "")


# ---- 不能发行 -------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("annotated", [True, False], ids=["annotated", "lightweight"])
def test_a_tag_not_above_a_release_tag_is_refused(repo, tmp_path, annotated):
    """给较旧的发行线补发：v1.6.0 已发行之后在 v1.5.0 上打 v1.5.1。"""
    _tags_on_commits(repo, ["v1.5.0", "v1.6.0"])
    _git(repo, "checkout", "-q", "v1.5.0")
    _tags_on_commits(repo, ["v1.5.1"], annotated=annotated)
    assert _check(repo, "v1.5.1", tmp_path) == WorkerExit(1, "", (
        "::error::tag v1.5.1 不能发行：仓库里已有版本号不小于它的正式发行 tag v1.6.0。"
        + _REFUSED_ADVICE.format(newest="v1.6.0") + "\n"))


def test_a_tag_not_above_several_release_tags_names_how_many_and_the_highest(repo, tmp_path):
    """按版本号比较：v1.10.0 大于 v1.9.1；挡住的 tag 不止一个时，说明给出个数与其中最大的那一个。"""
    _tags_on_commits(repo, ["v1.9.0", "v1.9.2", "v1.10.0"])
    _tags_on_commits(repo, ["v1.9.1"])
    assert _check(repo, "v1.9.1", tmp_path) == WorkerExit(1, "", (
        "::error::tag v1.9.1 不能发行：仓库里已有 2 个版本号不小于它的正式发行 tag，其中最大的是 v1.10.0。"
        + _REFUSED_ADVICE.format(newest="v1.10.0") + "\n"))


def test_a_tag_whose_version_equals_a_release_tag_under_another_name_is_refused(repo, tmp_path):
    """版本号必须严格大于：v1.05.0 与 v1.5.0 的版本号相同。"""
    _tags_on_commits(repo, ["v1.05.0", "v1.5.0"])
    assert _check(repo, "v1.5.0", tmp_path) == WorkerExit(1, "", (
        "::error::tag v1.5.0 不能发行：仓库里已有版本号不小于它的正式发行 tag v1.05.0。"
        + _REFUSED_ADVICE.format(newest="v1.05.0") + "\n"))


# ---- 无法检查 -------------------------------------------------------------------------------------------------------
def test_a_shallow_clone_is_refused(repo, tmp_path):
    """浅克隆只带着取回的提交上的 tag：这里看得到的只有 v1.5.1，检查会没有可比对象，所以不检查；同一组 tag 在完整的仓库里不能发行。"""
    _tags_on_commits(repo, ["v1.5.0", "v1.6.0"])
    _git(repo, "checkout", "-q", "v1.5.0")
    _tags_on_commits(repo, ["v1.5.1"])
    clone = tmp_path / "shallow"
    _git(tmp_path, "clone", "-q", "--depth", "1", "--branch", "v1.5.1", repo.as_uri(), str(clone))
    assert _git(clone, "tag", "--list").split() == ["v1.5.1"], "前提：浅克隆看不到更早的 tag"
    assert _check(clone, "v1.5.1", tmp_path) == WorkerExit(2, "", (
        "::error::这是浅克隆，看不全已发行的 tag，无法确认版本号是否递增。在完整克隆里重新执行（GitHub Actions 的 checkout 设"
        " fetch-depth: 0）\n"))
    assert _check(repo, "v1.5.1", tmp_path) == WorkerExit(1, "", (
        "::error::tag v1.5.1 不能发行：仓库里已有版本号不小于它的正式发行 tag v1.6.0。"
        + _REFUSED_ADVICE.format(newest="v1.6.0") + "\n")), "同一组 tag 在完整的仓库里不能发行"


def test_a_tag_that_is_not_in_the_repo_cannot_be_checked(repo, tmp_path):
    _tags_on_commits(repo, ["v1.5.0"])
    assert _check(repo, "v1.5.1", tmp_path) == WorkerExit(
        2, "", "::error::仓库里没有 tag v1.5.1，无法检查。先打下这个 tag 再执行\n")


def test_a_tag_of_another_form_cannot_be_checked(repo, tmp_path):
    _tags_on_commits(repo, ["v1.5.1rc1"], annotated=False)
    assert _check(repo, "v1.5.1rc1", tmp_path) == WorkerExit(
        2, "", "::error::tag v1.5.1rc1 不是 vX.Y.Z 形态，无法按版本号检查：只有正式发行的 tag 才能发行\n")


def test_a_directory_outside_any_repo_cannot_be_checked(tmp_path):
    """说明里转述 git 自己的报错：期望取自同一个环境里现场执行的同一条 git 命令。"""
    outside = tmp_path / "plain"
    outside.mkdir()
    git = subprocess.run(["git", "-C", str(outside), "rev-parse", "--show-toplevel"], env=_env(tmp_path),
                         capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert git.returncode != 0 and git.stderr.strip(), "前提：tmp_path 之下不是仓库"
    assert _check(outside, "v1.5.0", tmp_path) == WorkerExit(
        2, "", f"::error::执行 git rev-parse --show-toplevel 失败：{git.stderr.strip()}\n")


# ---- 两条工作流 -----------------------------------------------------------------------------------------------------
def _jobs(workflow: str) -> dict:
    return yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))["jobs"]


def _calls_check(step: dict) -> bool:
    return "check_release_version.py" in step.get("run", "")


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
    assert steps[check] == {"name": "gate：版本号大于已有的正式发行 tag", "run": (
        'uv run --no-project python .github/scripts/check_release_version.py --tag "${GITHUB_REF_NAME}"')}
    _assert_failure_stops_the_job(job, steps[check], "release.yml 的 build")


def test_ci_gate_rehearsal_checks_the_local_tag_after_tagging_and_before_building():
    """演练那一步整份与字面量比：工作树干净才往下；打下本地 tag 之后、构建之前执行检查；`set -euo pipefail` 使检查失败时这一步停下，
    演练里不关掉失败即停；用完删去本地 tag。"""
    job = _jobs("ci.yml")["build-smoke"]
    steps = job["steps"]
    step = steps[_index(steps, _calls_check, "执行检查")]
    assert step == {"name": "发布 gate 演练（本地临时 tag，不 push）", "run": (
        "set -euo pipefail\n"
        'if [ -n "$(git status --porcelain)" ]; then\n'
        '  echo "::error::工作树不干净，gate 演练无意义："; git status --porcelain; exit 1\n'
        "fi\n"
        'git -c user.email=ci@localhost -c user.name=ci tag -a v99.0.0 -m "ci gate rehearsal (local only)"\n'
        "uv run --no-project python .github/scripts/check_release_version.py --tag v99.0.0\n"
        "uv build --all-packages --out-dir /tmp/dist-rehearsal\n"
        "uv run --no-project python .github/scripts/check_dist_metadata.py \\\n"
        "  --dist /tmp/dist-rehearsal --expect-version 99.0.0\n"
        "git tag -d v99.0.0\n")}
    _assert_failure_stops_the_job(job, step, "ci.yml 的 build-smoke")
