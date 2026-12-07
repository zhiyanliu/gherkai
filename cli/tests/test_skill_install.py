"""`gherkai skill install` 的行为护栏（ADR 0043 决策三）：纯文件系统、零网络、零 AWS。

覆盖：首装（包内那份逐字节 + 版本标记）、`--print`（stdout 只此一处）、跨版本收敛（旧 reference 必须消失）、
自护判据（不像本命令装的目录 → 以退出码 2 结束且一个字节都不动）、`--agent all` 两处落点、`--global` 认 HOME、
那行提示的追加语义（幂等、按 agent 挑 CLAUDE.md / AGENTS.md、非交互缺省不写、一个文件失败不连累另一个）、取不到版本时的标记、
裸 `gherkai skill` 由 argparse 以退出码 2 结束。

执行 `skill install` 的用例从命令行的入口进入，比退出码、整个标准输出与整个标准错误，并比目标目录之下的整份快照。标准错误里带版本的
用例由 `installed_as` 把本机的发行版本定为 1.5.0（取不到版本的那一条定为没有装成包），标准错误因此不随执行测试的机器变。
"""
from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from gherkai_cli import __main__ as m
from gherkai_cli import skill_install

from _exits import Dir, Exit, File, StreamLayer, cli_exit, installed_as, tree, written_so_far

# 包内那份 skill 的源文件（安装的源）。定位与被测 code 一样只有这一条路：包目录下 skills/gherkai，无仓库根回落。
SRC = Path(m.__file__).resolve().parent / "skills" / "gherkai"
CLAUDE_SKILLS = Path(".claude") / "skills" / "gherkai"
CODEX_SKILLS = Path(".agents") / "skills" / "gherkai"
# 由使用者加进 agent 指令文件的那一行
POINTER = "驾驭 gherkai 用 skill `gherkai`"


def _without_bytecode(snapshot: dict) -> dict:
    """`tree` 的快照去掉 __pycache__ 目录及其之下、以 .pyc 结尾的条目：安装时不复制它们（与拷贝侧判法一致）。"""
    return {path: entry for path, entry in snapshot.items()
            if "__pycache__" not in path.split("/") and not path.endswith(".pyc")}


def _skill_at(where: str, marker: bytes = b"1.5.0\n") -> dict:
    """在 where（相对快照根的 POSIX 路径）装好的 skill 在快照里的各项：包内那份（不含字节码）加内容为 marker 的版本标记
    `.gherkai-skill-version`。where 的各级上层目录由用例自己列出。"""
    packaged = _without_bytecode(tree(SRC))
    return {**{where if path == "." else f"{where}/{path}": entry for path, entry in packaged.items()},
            f"{where}/.gherkai-skill-version": File(marker)}


def _installed(agent: str, root: Path, label: str = "版本 1.5.0") -> str:
    """装好一处之后标准错误上的那一行：agent 的 skill 目录在 root 之下。"""
    home = {"claude-code": CLAUDE_SKILLS, "codex": CODEX_SKILLS}[agent]
    return f"{agent}：skill `gherkai` 已安装到 {root / home}（{label}）\n"


def _pointer_hint(*files: Path) -> str:
    """没有加那一行时标准错误上的两行：请使用者把它加进这几个指令文件。"""
    return f"如需进一步提醒 agent 使用这个 skill，可把下面这一行加入 {'、'.join(str(f) for f in files)}：\n  {POINTER}\n"


def _refused(dst: Path) -> str:
    """dst 不像本命令装的目录时标准错误上的那一句。"""
    return f"{dst} 已存在，且不是本命令安装的。安装会整个替换它，为避免误删，已停止安装。请先把它移到别处，然后重新执行\n"


def test_source_tree_is_locatable():
    # 扫描面为空即红：包内 skill 搬家 / 打包漏掉时，下面每条断言都会退化成空集比空集。
    assert (SRC / "SKILL.md").is_file(), f"包内没找到 skill 源：{SRC}"


def test_fresh_install_writes_packaged_tree_plus_marker(tmp_path, monkeypatch):
    """装完的目录是包内那份（逐字节）加版本标记（本机的发行版本一行）；标准输出只给 --print 用，落点提示写在标准错误上。"""
    installed_as(monkeypatch, "1.5.0")
    got = cli_exit(["skill", "install", "--dir", str(tmp_path)])
    assert got == Exit(0, "", _installed("claude-code", tmp_path) + _pointer_hint(tmp_path / "CLAUDE.md"))
    assert tree(tmp_path) == {".": Dir(), ".claude": Dir(), ".claude/skills": Dir(), **_skill_at(".claude/skills/gherkai")}


def test_print_outputs_packaged_skill_md_exactly(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    got = cli_exit(["skill", "install", "--print"])
    assert got == Exit(0, (SRC / "SKILL.md").read_bytes().decode("utf-8"), "")
    assert tree(tmp_path) == {".": Dir()}   # --print 只打印、不装


def test_reinstall_converges_and_drops_stale_files(tmp_path, monkeypatch):
    installed_as(monkeypatch, "1.5.0")
    expected = Exit(0, "", _installed("claude-code", tmp_path) + _pointer_hint(tmp_path / "CLAUDE.md"))
    assert cli_exit(["skill", "install", "--dir", str(tmp_path)]) == expected
    dst = tmp_path / CLAUDE_SKILLS
    (dst / "references" / "stale.md").write_text("上一版多出来的 reference", encoding="utf-8")
    (dst / "leftover").mkdir()
    (dst / "leftover" / "junk.md").write_text("x", encoding="utf-8")

    assert cli_exit(["skill", "install", "--dir", str(tmp_path)]) == expected
    # 整目录收敛：旧 reference 与多出来的目录都不留
    assert tree(tmp_path) == {".": Dir(), ".claude": Dir(), ".claude/skills": Dir(), **_skill_at(".claude/skills/gherkai")}


def test_empty_target_dir_is_accepted(tmp_path, monkeypatch):
    installed_as(monkeypatch, "1.5.0")
    (tmp_path / CLAUDE_SKILLS).mkdir(parents=True)
    got = cli_exit(["skill", "install", "--dir", str(tmp_path)])
    assert got == Exit(0, "", _installed("claude-code", tmp_path) + _pointer_hint(tmp_path / "CLAUDE.md"))
    assert tree(tmp_path) == {".": Dir(), ".claude": Dir(), ".claude/skills": Dir(), **_skill_at(".claude/skills/gherkai")}


def test_refuses_target_that_is_not_ours(tmp_path):
    dst = tmp_path / CLAUDE_SKILLS
    dst.mkdir(parents=True)
    (dst / "mine.md").write_text("用户自己的东西", encoding="utf-8")

    assert cli_exit(["skill", "install", "--dir", str(tmp_path)]) == Exit(2, "", _refused(dst))
    # 一个字节都没动，也没有写版本标记
    assert tree(tmp_path) == {".": Dir(), ".claude": Dir(), ".claude/skills": Dir(), ".claude/skills/gherkai": Dir(),
                              ".claude/skills/gherkai/mine.md": File("用户自己的东西".encode())}


def test_agent_all_refuses_before_touching_the_other_location(tmp_path):
    # 两处目标只要一处不认，两处都不装（半装态更难收拾）
    foreign = tmp_path / CODEX_SKILLS
    foreign.mkdir(parents=True)
    (foreign / "mine.md").write_text("x", encoding="utf-8")

    assert cli_exit(["skill", "install", "--dir", str(tmp_path), "--agent", "all"]) == Exit(2, "", _refused(foreign))
    assert tree(tmp_path) == {".": Dir(), ".agents": Dir(), ".agents/skills": Dir(), ".agents/skills/gherkai": Dir(),
                              ".agents/skills/gherkai/mine.md": File(b"x")}


def test_agent_all_writes_both_locations(tmp_path, monkeypatch):
    installed_as(monkeypatch, "1.5.0")
    got = cli_exit(["skill", "install", "--dir", str(tmp_path), "--agent", "all"])
    assert got == Exit(0, "", _installed("claude-code", tmp_path) + _installed("codex", tmp_path)
                       + _pointer_hint(tmp_path / "CLAUDE.md", tmp_path / "AGENTS.md"))
    assert tree(tmp_path) == {".": Dir(), ".agents": Dir(), ".agents/skills": Dir(), **_skill_at(".agents/skills/gherkai"),
                              ".claude": Dir(), ".claude/skills": Dir(), **_skill_at(".claude/skills/gherkai")}


def test_agent_codex_writes_agents_skills_only(tmp_path, monkeypatch):
    installed_as(monkeypatch, "1.5.0")
    got = cli_exit(["skill", "install", "--dir", str(tmp_path), "--agent", "codex"])
    assert got == Exit(0, "", _installed("codex", tmp_path) + _pointer_hint(tmp_path / "AGENTS.md"))
    assert tree(tmp_path) == {".": Dir(), ".agents": Dir(), ".agents/skills": Dir(), **_skill_at(".agents/skills/gherkai")}


def test_global_installs_under_home(tmp_path, monkeypatch):
    """用户级安装落在 HOME 之下，不往项目里写东西；那一行的提示仍指向当前目录所在项目的指令文件。"""
    installed_as(monkeypatch, "1.5.0")
    home, proj = tmp_path / "home", tmp_path / "proj"
    home.mkdir()
    proj.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(proj)

    got = cli_exit(["skill", "install", "--global", "--agent", "all"])
    assert got == Exit(0, "", _installed("claude-code", home) + _installed("codex", home)
                       + _pointer_hint(proj / "CLAUDE.md", proj / "AGENTS.md"))
    assert tree(tmp_path) == {".": Dir(), "home": Dir(),
                              "home/.agents": Dir(), "home/.agents/skills": Dir(), **_skill_at("home/.agents/skills/gherkai"),
                              "home/.claude": Dir(), "home/.claude/skills": Dir(), **_skill_at("home/.claude/skills/gherkai"),
                              "proj": Dir()}


def test_pointer_yes_appends_exactly_once_across_two_runs(tmp_path, monkeypatch):
    installed_as(monkeypatch, "1.5.0")
    claude_md = tmp_path / "CLAUDE.md"
    assert cli_exit(["skill", "install", "--dir", str(tmp_path), "--pointer", "yes"]) == Exit(
        0, "", _installed("claude-code", tmp_path) + f"已加入 {claude_md}：{POINTER}\n")
    assert cli_exit(["skill", "install", "--dir", str(tmp_path), "--pointer", "yes"]) == Exit(
        0, "", _installed("claude-code", tmp_path) + f"{claude_md} 中已有这一行，未重复添加\n")
    # 文件不存在时会建出来；只建 CLAUDE.md，不碰 AGENTS.md
    assert tree(tmp_path) == {".": Dir(), ".claude": Dir(), ".claude/skills": Dir(), **_skill_at(".claude/skills/gherkai"),
                              "CLAUDE.md": File(f"{POINTER}\n".encode())}


def test_pointer_yes_for_codex_appends_to_agents_md_keeping_existing(tmp_path, monkeypatch):
    installed_as(monkeypatch, "1.5.0")
    (tmp_path / "AGENTS.md").write_text("# 项目约定\n已有内容\n", encoding="utf-8")
    got = cli_exit(["skill", "install", "--dir", str(tmp_path), "--agent", "codex", "--pointer", "yes"])
    assert got == Exit(0, "", _installed("codex", tmp_path) + f"已加入 {tmp_path / 'AGENTS.md'}：{POINTER}\n")
    # 原有内容原样留着，那一行与它隔一个空行接在后面；不建 CLAUDE.md
    assert tree(tmp_path) == {".": Dir(), ".agents": Dir(), ".agents/skills": Dir(), **_skill_at(".agents/skills/gherkai"),
                              "AGENTS.md": File(f"# 项目约定\n已有内容\n\n{POINTER}\n".encode())}


def test_pointer_no_leaves_instruction_file_alone(tmp_path, monkeypatch):
    installed_as(monkeypatch, "1.5.0")
    (tmp_path / "CLAUDE.md").write_text("原样\n", encoding="utf-8")
    got = cli_exit(["skill", "install", "--dir", str(tmp_path), "--pointer", "no"])
    # 只打印那一行，由使用者手动加入
    assert got == Exit(0, "", _installed("claude-code", tmp_path) + _pointer_hint(tmp_path / "CLAUDE.md"))
    assert tree(tmp_path) == {".": Dir(), ".claude": Dir(), ".claude/skills": Dir(), **_skill_at(".claude/skills/gherkai"),
                              "CLAUDE.md": File("原样\n".encode())}


def test_non_tty_default_does_not_touch_pointer_file(tmp_path, monkeypatch):
    """没有给 --pointer、标准输入不是终端（管道、CI）：缺省取否，不问，也不拿标准输入里的内容当回答，不写指令文件，只打印那一行。
    标准输入里放着一行 y：命令要是去读回答，读到的就是同意。"""
    installed_as(monkeypatch, "1.5.0")
    got = cli_exit(["skill", "install", "--dir", str(tmp_path)], stdin=b"y\n")
    assert got == Exit(0, "", _installed("claude-code", tmp_path) + _pointer_hint(tmp_path / "CLAUDE.md"))
    assert tree(tmp_path) == {".": Dir(), ".claude": Dir(), ".claude/skills": Dir(), **_skill_at(".claude/skills/gherkai")}


class _Tty(StreamLayer):
    """装在标准输入之上的假终端：isatty 为真，其余交给底下的流（答案由 monkeypatch 的 input 给）。执行入口不换掉这一层，所以命令读到的
    标准输入是终端。"""

    def __init__(self, base) -> None:
        self.base = base

    def isatty(self) -> bool:
        return True

    def __getattr__(self, name):
        return getattr(self.base, name)


@pytest.mark.parametrize("reply, appended", [("y", True), ("Y", True), ("yes", True), ("", False), ("n", False)])
def test_tty_asks_once_and_honours_the_answer(tmp_path, monkeypatch, reply, appended):
    installed_as(monkeypatch, "1.5.0")
    monkeypatch.setattr(skill_install.sys, "stdin", _Tty(skill_install.sys.stdin))
    # 每次读回答记下 input 收到的参数与那一刻两条流已经写出的全文
    calls: list[tuple[tuple, tuple[str, str]]] = []

    def answer(*args):
        calls.append((args, written_so_far()))
        return reply

    monkeypatch.setattr("builtins.input", answer)

    got = cli_exit(["skill", "install", "--dir", str(tmp_path), "--agent", "all"])
    claude_md, agents_md = tmp_path / "CLAUDE.md", tmp_path / "AGENTS.md"
    installed = _installed("claude-code", tmp_path) + _installed("codex", tmp_path)
    # 问句不带换行：真实终端里使用者的回车接在它后面，这里的回答由替身给出、不回显
    asked = f"是否把「{POINTER}」这一行加入 {claude_md}、{agents_md}？(y/N) "
    answered = (f"已加入 {claude_md}：{POINTER}\n已加入 {agents_md}：{POINTER}\n" if appended
                else _pointer_hint(claude_md, agents_md))
    assert got == Exit(0, "", installed + asked + answered)
    # 只问一次（--agent all 也只问一次）；先在标准错误上写出问句，再读回答；input 不带提示，带了的话提示写在标准输出上
    assert calls == [((), ("", installed + asked))]
    pointer_files = {"AGENTS.md": File(f"{POINTER}\n".encode()), "CLAUDE.md": File(f"{POINTER}\n".encode())} if appended else {}
    assert tree(tmp_path) == {".": Dir(), ".agents": Dir(), ".agents/skills": Dir(), **_skill_at(".agents/skills/gherkai"),
                              ".claude": Dir(), ".claude/skills": Dir(), **_skill_at(".claude/skills/gherkai"), **pointer_files}


def test_unknown_version_writes_the_unknown_token(tmp_path, monkeypatch):
    # 从源码直接运行（未装成包）：标记记「版本未知」、安装照常完成（不拒装）
    installed_as(monkeypatch, None)
    got = cli_exit(["skill", "install", "--dir", str(tmp_path)])
    assert got == Exit(0, "", _installed("claude-code", tmp_path, "版本未知") + _pointer_hint(tmp_path / "CLAUDE.md"))
    assert tree(tmp_path) == {".": Dir(), ".claude": Dir(), ".claude/skills": Dir(),
                              **_skill_at(".claude/skills/gherkai", "版本未知\n".encode())}


def test_missing_dir_is_refused(tmp_path):
    nope = tmp_path / "nope"
    got = cli_exit(["skill", "install", "--dir", str(nope)])
    assert got == Exit(2, "", f"--dir='{nope}' 不是目录。请传入项目根目录的路径，或先创建该目录\n")
    assert tree(tmp_path) == {".": Dir()}   # 打错 --dir 不凭空造出一棵树


def test_dir_and_global_are_mutually_exclusive(tmp_path, monkeypatch):
    monkeypatch.setenv("COLUMNS", "200")    # 终端宽度固定，用法占一行
    got = cli_exit(["skill", "install", "--dir", str(tmp_path), "--global"])
    assert got == Exit(2, "", "usage: gherkai skill install [-h] [--agent {claude-code,codex,all}] [--dir DIR | --global] [--print] "
                              "[--pointer {yes,no}]\n"
                              "gherkai skill install: error: argument --global: not allowed with argument --dir\n")
    assert tree(tmp_path) == {".": Dir()}   # 参数报错时什么都不装


def test_bare_skill_exits_2():
    # 子动词必填：裸 `gherkai skill` 由 argparse 报错并以退出码 2 结束
    with pytest.raises(SystemExit) as e:
        m.main(["skill"])
    assert e.value.code == 2


def test_write_failure_stays_inside_the_exit_code_set(tmp_path):
    # 落盘失败（这里：.claude 位上是个文件）也只许以退出码 2 结束，不许抛栈给使用者；那个文件原样留着
    (tmp_path / ".claude").write_text("这是个文件、不是目录", encoding="utf-8")
    got = cli_exit(["skill", "install", "--dir", str(tmp_path)])
    assert got == Exit(2, "", f"安装失败：[Errno {errno.ENOTDIR}] {os.strerror(errno.ENOTDIR)}: '{tmp_path / '.claude' / 'skills'}'。"
                              "请检查路径中已存在的各级是否都是目录、目录是否可写、磁盘空间是否充足，然后重新执行\n")
    assert tree(tmp_path) == {".": Dir(), ".claude": File("这是个文件、不是目录".encode())}


def test_non_utf8_pointer_file_stays_inside_the_exit_code_set(tmp_path, monkeypatch):
    # 使用方的 CLAUDE.md 不是 UTF-8（中文环境用 GBK 的编辑器存出来的）：读侧同样只许以退出码 2 结束、不许抛栈
    installed_as(monkeypatch, "1.5.0")
    claude_md = tmp_path / "CLAUDE.md"
    before = "中文\n".encode("gb18030")
    claude_md.write_bytes(before)
    got = cli_exit(["skill", "install", "--dir", str(tmp_path), "--pointer", "yes"])
    # 说真因（编码），不误导去查写权限
    assert got == Exit(2, "", _installed("claude-code", tmp_path)
                       + f"skill 已安装，但 {claude_md} 不是 UTF-8 编码，为避免损坏原文没有修改它。请手动加入这一行：{POINTER}\n")
    # 宁可不写也不写坏：读不了就一个字节都别动（errors="replace" 那种写法会把用户文件的非 UTF-8 段落毁掉）
    assert tree(tmp_path) == {".": Dir(), ".claude": Dir(), ".claude/skills": Dir(), **_skill_at(".claude/skills/gherkai"),
                              "CLAUDE.md": File(before)}


def test_agent_all_pointer_failure_on_one_file_still_handles_the_other(tmp_path, monkeypatch):
    # `--agent all` 要加两个指令文件：CLAUDE.md 读不了时 AGENTS.md 照样加上，两个文件的结果都要点名报出
    installed_as(monkeypatch, "1.5.0")
    claude_md, agents_md = tmp_path / "CLAUDE.md", tmp_path / "AGENTS.md"
    before = "中文\n".encode("gbk")
    claude_md.write_bytes(before)
    got = cli_exit(["skill", "install", "--dir", str(tmp_path), "--agent", "all", "--pointer", "yes"])
    assert got == Exit(2, "", _installed("claude-code", tmp_path) + _installed("codex", tmp_path)
                       + f"skill 已安装，但 {claude_md} 不是 UTF-8 编码，为避免损坏原文没有修改它。请手动加入这一行：{POINTER}\n"
                       + f"已加入 {agents_md}：{POINTER}\n")
    assert tree(tmp_path) == {".": Dir(), ".agents": Dir(), ".agents/skills": Dir(), **_skill_at(".agents/skills/gherkai"),
                              ".claude": Dir(), ".claude/skills": Dir(), **_skill_at(".claude/skills/gherkai"),
                              "AGENTS.md": File(f"{POINTER}\n".encode()), "CLAUDE.md": File(before)}
