"""`tools/doc_rules_check.py` 与提交闸门 `.claude/hooks/commit-gate.sh` 的单测（ADR 0046 决策三：写完即查与提交闸门）。

`--uncommitted` 的扫描集合在临时 git 仓库里构造；命令行入口以真实子进程执行，比对整份出口，只有模式与文件路径同给的一条
例外：那时的说明有缺陷，用例只核对退出码、标准输出为空与说明里的几个字（见用例里的注释）。提交闸门按命令形态选哪种模式，用一个
只记录参数的替身 `uv` 核对，不真的扫描。`--staged` 与「指定的 markdown 不存在」两项在 `test_code_comments.py`。
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from _doc_rules import REPO
from _exits import WorkerExit, json_doc, matching_text, process_exit

GUARD = REPO / "tools" / "doc_rules_check.py"
HOOK = REPO / ".claude" / "hooks" / "commit-gate.sh"


@pytest.fixture
def git_repo(tmp_path, monkeypatch):
    """空的临时仓库（初始提交由用例自己做）；在 git hook 里执行测试时不沿用外层仓库的 GIT_DIR 等变量。"""
    for var in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE"):
        monkeypatch.delenv(var, raising=False)
    _git(tmp_path, "init", "-q")
    return tmp_path


def _git(cwd: Path, *args: str) -> None:
    """布置临时仓库的一条 git 命令，失败即停。标准输出不取，标准错误照常写出（git 的提示随版本与全局配置而变，不在比较之内）。"""
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                    "-c", "core.hooksPath=/dev/null", *args], cwd=cwd, check=True, stdout=subprocess.DEVNULL)


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _load_guard_cli():
    spec = importlib.util.spec_from_file_location("doc_rules_check", GUARD)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_uncommitted_mode_scans_the_union_of_index_working_tree_and_untracked(git_repo, monkeypatch):
    """`--uncommitted` 取暂存区、工作区相对 HEAD 的改动与未跟踪文件的并集：暂存后又改了工作区的文件两版都扫，暂存后在工作区
    删掉的只扫暂存版，两版相同的只扫一次；没有改动的文件、graphify-out/ 与 .gitignore 忽略的文件不在其中。暂存区里的版本在前，
    其余按路径排序。"""
    for rel in ("a.md", "b.md", "c.md", "d.md", "f.md", "graphify-out/g.md"):
        _write(git_repo, rel, "提交的版本\n")
    _write(git_repo, ".gitignore", "ignored.md\n")
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-q", "-m", "init")

    _write(git_repo, "a.md", "暂存的版本\n")
    _write(git_repo, "b.md", "暂存后删掉\n")
    _write(git_repo, "f.md", "暂存后未再改\n")
    _write(git_repo, "graphify-out/g.md", "图谱的改动\n")
    _git(git_repo, "add", "a.md", "b.md", "f.md", "graphify-out/g.md")
    _write(git_repo, "a.md", "工作区的版本\n")
    (git_repo / "b.md").unlink()
    _write(git_repo, "c.md", "只在工作区改\n")
    _write(git_repo, "e.md", "未跟踪\n")
    _write(git_repo, "说明.md", "非 ASCII 文件名\n")
    _write(git_repo, "graphify-out/new.md", "未跟踪的图谱文件\n")
    _write(git_repo, "ignored.md", "被忽略\n")

    guard = _load_guard_cli()
    monkeypatch.setattr(guard, "REPO", git_repo)
    assert guard._uncommitted_targets() == [
        (git_repo / "a.md", None, "暂存的版本\n"),
        (git_repo / "b.md", None, "暂存后删掉\n"),
        (git_repo / "f.md", None, "暂存后未再改\n"),
        (git_repo / "a.md", None, "工作区的版本\n"),
        (git_repo / "c.md", None, "只在工作区改\n"),
        (git_repo / "e.md", None, "未跟踪\n"),
        (git_repo / "说明.md", None, "非 ASCII 文件名\n"),
    ]


def test_uncommitted_mode_reports_hits_outside_the_index(git_repo):
    """命令行入口端到端：只在工作区改动、尚未暂存的命中，`--staged` 放行而 `--uncommitted` 报出；两版共有的命中只报一次，
    graphify-out/ 里的命中不报。规则与扫描面取自复制进临时仓库的 `_doc_rules.py`。"""
    for rel in ("tools/doc_rules_check.py", "cli/tests/_doc_rules.py"):
        (git_repo / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / rel, git_repo / rel)
    _write(git_repo, "docs/internals/x.md", "# 标题\n\n干净的正文。\n")
    _write(git_repo, "docs/internals/y.md", "# 标题\n\n干净的正文。\n")
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-q", "-m", "init")

    _write(git_repo, "docs/internals/x.md", "# 标题\n\n判据 = 范围\n")
    _write(git_repo, "docs/internals/y.md", "# 标题\n\n结论 = 已知\n")
    _git(git_repo, "add", "docs/internals/y.md")
    _write(git_repo, "docs/internals/y.md", "# 标题\n\n结论 = 已知\n\n补一段干净的正文。\n")
    _write(git_repo, "graphify-out/z.md", "判据 = 范围\n")

    def check(mode: str) -> WorkerExit:
        return process_exit([sys.executable, str(git_repo / "tools" / "doc_rules_check.py"), mode], cwd=git_repo,
                            env=dict(os.environ))

    assert check("--staged") == WorkerExit(1, "docs/internals/y.md:3: 符号当谓语 · 结论 = 已知\n",
                                           "doc_rules_check：扫了 1 个文件，命中 1 处\n")
    # 暂存区里的版本先扫，其余按路径排序
    assert check("--uncommitted") == WorkerExit(1, ("docs/internals/y.md:3: 符号当谓语 · 结论 = 已知\n"
                                                    "docs/internals/x.md:3: 符号当谓语 · 判据 = 范围\n"),
                                                "doc_rules_check：扫了 2 个文件，命中 2 处\n")


@pytest.mark.parametrize("argv", [["--bogus"], ["--uncommited"], ["-x"]])
def test_unrecognized_options_exit_2(argv):
    """拼错的选项以退出码 2 结束：当成路径跳过会以退出码 0 结束，hook 会把它当成检查已通过。"""
    assert process_exit([sys.executable, str(GUARD), *argv], cwd=REPO, env=dict(os.environ)) == WorkerExit(
        2, "", f"doc_rules_check：无法识别的参数 {argv[0]}（--changed / --staged / --uncommitted 只能单独使用，其余参数都应是文件路径）\n")


def test_a_mode_given_with_paths_exits_2():
    """模式与文件路径同给时以退出码 2 结束：把模式当成路径跳过会以退出码 0 结束，hook 会把它当成检查已通过。"""
    # 说明现在把认得的模式也称作「无法识别的参数」，与括号里的一句相矛盾，不写成期望：这里只核对退出码、标准输出为空与这几个字
    proc = subprocess.run([sys.executable, str(GUARD), "--staged", "docs/README.md"], cwd=REPO, capture_output=True,
                          text=True)
    assert (proc.returncode, proc.stdout) == (2, "") and "无法识别的参数" in proc.stderr, proc.stderr


def test_missing_path_exits_2_even_outside_every_scan_face():
    """指定的路径不存在时，不论能否归到某个扫描面都以退出码 2 结束（这里的 `.txt` 不属于任何扫描面）。"""
    assert process_exit([sys.executable, str(GUARD), "no-such-dir/no-such-file.txt"], cwd=REPO,
                        env=dict(os.environ)) == WorkerExit(
        2, "", "doc_rules_check：自身出错（FileNotFoundError: 指定的路径不存在或不是文件：no-such-dir/no-such-file.txt）\n")


@pytest.fixture
def gate(tmp_path):
    """在替身项目目录里执行提交闸门：替身 `uv` 把收到的参数写进记录文件，按 FAKE_RC 退出、按 FAKE_OUT 输出命中行、按 FAKE_ERR
    往标准错误写。返回闸门的整份出口与记录文件的全文（没有调用 `uv` 时为 None）。"""
    project = tmp_path / "project"
    (project / "tools").mkdir(parents=True)
    (project / "tools" / "doc_rules_check.py").write_text("", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_uv = bin_dir / "uv"
    fake_uv.write_text('#!/bin/sh\nprintf \'%s\\n\' "$*" > "$RECORD"\nprintf \'%s\' "${FAKE_OUT:-}"\n'
                       'printf \'%s\' "${FAKE_ERR:-}" >&2\nexit "${FAKE_RC:-0}"\n', encoding="utf-8")
    fake_uv.chmod(0o755)
    record = tmp_path / "record"

    def run(command: str, fake_rc: int = 0, fake_out: str = "", fake_err: str = "") -> tuple[WorkerExit, str | None]:
        record.unlink(missing_ok=True)
        env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}", "RECORD": str(record),
               "CLAUDE_PROJECT_DIR": str(project), "FAKE_RC": str(fake_rc), "FAKE_OUT": fake_out, "FAKE_ERR": fake_err}
        got = process_exit(["bash", str(HOOK)], stdin=json.dumps({"tool_input": {"command": command}}), env=env)
        return got, record.read_bytes().decode("utf-8") if record.exists() else None

    return run


@pytest.mark.parametrize(("command", "mode"), [
    ("git commit -F /tmp/msg", "--staged"),
    ("git commit --amend --no-edit", "--staged"),
    ("git commit -ma", "--staged"),
    ("git commit -F msg -- ", "--staged"),
    ("git commit -F msg 2>&1 | tail -5", "--staged"),
    ("git commit -F msg && git log -1", "--staged"),
    ("git commit -F msg\ngit log -1", "--staged"),
    ("git commit -m 'git add 的说明'", "--staged"),
    ("git commit --author 'A <a@example.com>' -F msg", "--staged"),
    ("git commit -uno -F msg", "--staged"),
    ("git commit -F msg  # 提交说明", "--staged"),
    ("git add -A && git commit -F msg", "--uncommitted"),
    ("git stage -A && git commit -F msg", "--uncommitted"),
    ("git add graphify-out && git commit --amend --no-edit", "--uncommitted"),
    ("git commit -F msg; git add graphify-out; git commit --amend --no-edit", "--uncommitted"),
    ("git commit -a", "--uncommitted"),
    ("git commit --all -F msg", "--uncommitted"),
    ("git commit -am 'msg'", "--uncommitted"),
    ("git commit -i -F msg docs/x.md", "--uncommitted"),
    ("git commit --only -F msg docs/x.md", "--uncommitted"),
    ("git commit -F msg docs/x.md", "--uncommitted"),
    ("git commit -mfix docs/x.md", "--uncommitted"),
    ("git commit -F msg -- docs/x.md", "--uncommitted"),
    ("git commit --pathspec-from-file=paths.txt", "--uncommitted"),
    ("git commit --pathspec-fr=paths.txt", "--uncommitted"),
    ("bash -c 'git add -A && git commit -F msg'", "--uncommitted"),
    ("/usr/bin/git commit -a", "--uncommitted"),
    ("/usr/bin/git commit -F msg", "--staged"),
    ("git commit -F - <<'EOF'\n说明里提到 git add\nEOF", "--staged"),
    ("git commit -F msg docs/x.md > /tmp/out 2>&1", "--uncommitted"),
    ("git commit -F msg 2>/dev/null docs/x.md", "--uncommitted"),
    ('git commit -m "unterminated', "--uncommitted"),
    ("git status", None),
    ("git -C sub commit -a", None),
])
def test_commit_gate_picks_the_scan_by_command_form(gate, command, mode):
    """提交内容在闸门运行时还没进暂存区的形态（先 add 再 commit、`-a` / `-i` / `-o`、路径参数）改为调用 `--uncommitted`，
    常规形态仍调用 `--staged`，切词失败按超集处理；命令文本里没有 `git commit` 时不调用检查（`git -C` 属已登记的盲区）。"""
    called = None if mode is None else f"run --quiet python tools/doc_rules_check.py {mode}\n"
    assert gate(command) == (WorkerExit(0, "", ""), called)


def test_commit_gate_blocks_on_hits_and_reports_tool_failures(gate):
    """检查有命中（退出码 1）时阻断并回显命中行，超集形态另提示不在本次提交里的文件同样先改；检查自身出错（退出码 2）时
    不阻断，经 additionalContext 告知 agent。"""
    assert gate("git commit -a", fake_rc=1, fake_out="docs/x.md:3: 符号当谓语 · 判据 = 范围\n") == (WorkerExit(2, "", (
        "提交闸门：这条命令要提交的内容在检查时还没有全部进入暂存区，已整份扫描暂存区、工作区改动与未跟踪文件，其中有措辞护栏命中"
        "（ADR 0045 决策六 / 悬空指针红线），先改再提交（命中的文件不在本次提交里时同样先改）：\n"
        "docs/x.md:3: 符号当谓语 · 判据 = 范围\n")), "run --quiet python tools/doc_rules_check.py --uncommitted\n")
    # 常规形态下命中的文件都在本次提交里，说明不带「不在本次提交里」那一句
    assert gate("git commit -F msg", fake_rc=1, fake_out="docs/x.md:3: 符号当谓语 · 判据 = 范围\n") == (WorkerExit(2, "", (
        "提交闸门：暂存区里有措辞护栏命中（ADR 0045 决策六 / 悬空指针红线），先改再提交：\n"
        "docs/x.md:3: 符号当谓语 · 判据 = 范围\n")), "run --quiet python tools/doc_rules_check.py --staged\n")
    # 检查工具的标准错误为空时，说明在「措辞检查」之后以冒号结尾、后面没有内容：这一段有缺陷，不写成期望，说明只比到「措辞检查」
    # 为止，其余整份比对
    failed, called = gate("git commit -F msg", fake_rc=2)
    assert (failed.code, json_doc(failed.out), failed.err, called) == (0, {"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "additionalContext": matching_text(r"提交闸门这次没能完成检查（tools/doc_rules_check\.py --staged 退出码 2），本次提交不阻断，"
                                           r"这次提交的内容尚未经过措辞检查(?s:.*)")}}, "",
        "run --quiet python tools/doc_rules_check.py --staged\n")


@pytest.mark.parametrize(("fake_err", "relayed"), [
    ("doc_rules_check：自身出错（RuntimeError: boom）\n", "doc_rules_check：自身出错（RuntimeError: boom）"),
    ("".join(f"第 {i} 行\n" for i in range(1, 26)), "\n".join(f"第 {i} 行" for i in range(6, 26))),
], ids=["one-line", "longer-than-20-lines"])
def test_commit_gate_relays_the_tail_of_the_tools_error_output(gate, fake_err, relayed):
    """检查自身出错（退出码 2）时，additionalContext 在说明之后带上检查工具标准错误的末尾 20 行（末尾的换行去掉）：agent 由此
    知道没能检查的原因。"""
    failed, called = gate("git commit -F msg", fake_rc=2, fake_err=fake_err)
    assert (failed.code, json_doc(failed.out), failed.err, called) == (0, {"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "additionalContext": "提交闸门这次没能完成检查（tools/doc_rules_check.py --staged 退出码 2），本次提交不阻断，"
                             f"这次提交的内容尚未经过措辞检查：{relayed}"}}, "",
        "run --quiet python tools/doc_rules_check.py --staged\n")
