"""命令行工具经真实的 Nova Act worker 列出引擎与确定性 step：worker 写出的文本不随本机的编码（ADR 0037 决策 7「标准 JSON」条的写的
一方），所以下面几种输入下 novaact 都是可用的引擎、清单照常列出。

`GHERKAI_WORKER_NOVAACT_CMD` 指向执行测试的解释器上的 `python -m gherkai_worker_novaact`，即本仓库的 worker 入口；定位链的其余几级摆成
没有命中，Midscene 因此没有定位到。点名的输入：
- latin1：环境变量 `PYTHONIOENCODING=latin-1`（worker 子进程继承它，三个标准流的编码因此不是 UTF-8）；
- c_locale：`LC_ALL=C`、`PYTHONCOERCECLOCALE=0` 与 `PYTHONUTF8=0`（worker 子进程继承它们，区域设置的编码因此是 ASCII）；
- surrogate_step：`--steps-dir` 指向的目录里一条确定性 step 的模式带代理项，一处是一个不成对的高代理项，一处是相邻的两个低代理项；
  description 与 example 是普通的中文；
- both：latin1 与 surrogate_step 同时。
出口是 `list-engines --json`、`list-deterministic --engine novaact --json` 与它的人读表格，各比对退出码、整份文档或整份输出与整个标准错误。
`--json` 里读回的模式与 step 文件里注册的相同（不成对的代理项读回的仍是那几个代理项）。人读表格里模式带代理项时（surrogate_step 与 both），
代理项在排版之前写成六个字符的转义，列宽按转义之后的字符算，那一行与边框对齐；说明长到要在格内折行、其中带代理项时，折出的各行同样与边框
对齐（`--steps-dir` 指向另一个目录，那条 step 的说明里有两个不成对的代理项，终端宽度定为 80 列）。
"""
from __future__ import annotations

import json
import shlex
import sys

import pytest

from gherkai_cli import __main__ as m
from gherkai_runtime import compose

from _exits import Table, cli_exit, parse_output, parse_table

# 收集期取到的真实现：conftest 的 autouse 替身在用例运行时才装上
_REAL_QUERY_CAPABILITIES = compose.query_capabilities

_SURROGATE_STEP_FILE = ('from gherkai_worker_novaact.deterministic import deterministic\n\n\n'
                        '@deterministic("^打开\\ud800首页\\udc80\\udc81$", description="打开首页", example="Given 打开首页")\n'
                        'def open_home(ctx):\n'
                        '    pass\n')

_C_LOCALE = {"LC_ALL": "C", "PYTHONCOERCECLOCALE": "0", "PYTHONUTF8": "0"}
# 名字 →（设 PYTHONIOENCODING=latin-1，区域设置的编码是 ASCII，steps 目录里有带代理项的模式）
_INPUTS = {"latin1": (True, False, False), "c_locale": (False, True, False), "surrogate_step": (False, False, True),
           "both": (True, False, True)}

_MIDSCENE_NOT_FOUND = ("引擎 midscene 的 worker 运行时未找到。装法：npm i -g @gherkai/worker-midscene（需 Node ≥ 22）；"
                       "或用 env GHERKAI_WORKER_MIDSCENE_CMD（+ 可选 GHERKAI_WORKER_MIDSCENE_CWD）显式指向自建/仓库内 worker")

_DESKTOP_WEB = [{"device": "desktop", "ui_kinds": ["web"]}]
_BUILTIN_PATTERN = (r'^[ \t\r\n\f\v\u00a0\u3000]*'
                    r'(?![^" \t\r\n\f\v\u00a0\u3000]*[.,;:!?)\]}。，、；：！？）】」』〉》］｝〕．…”’〗][ \t\r\n\f\v\u00a0\u3000]*$)'
                    r'(?P<q1>"?)(?P<url>[A-Za-z][A-Za-z0-9+.\-]*://[^" \t\r\n\f\v\u00a0\u3000]+)(?P<q2>")?'
                    r'[ \t\r\n\f\v\u00a0\u3000]*$')
_BUILTIN_DESCRIPTION = "内建导航：整句只是一个地址时直接打开它（网页目标只接受 http(s) 地址）"
_BUILTIN_EXAMPLE = 'Given "https://www.wikipedia.org/"'
_BUILTIN_STEP = {"pattern": _BUILTIN_PATTERN, "description": _BUILTIN_DESCRIPTION, "example": _BUILTIN_EXAMPLE,
                 "keywords": ["Given", "When"], "targets": _DESKTOP_WEB, "available_targets": _DESKTOP_WEB}
_SURROGATE_STEP = {"pattern": "^打开\ud800首页\udc80\udc81$", "description": "打开首页", "example": "Given 打开首页",
                   "keywords": ["Given", "When", "Then"], "targets": _DESKTOP_WEB, "available_targets": _DESKTOP_WEB}


@pytest.fixture
def real_novaact(tmp_path, monkeypatch):
    """定位链只有第 1 级的显式覆写能命中，它指向本仓库的 Nova worker；返回按点名的输入摆好环境、给出 `--steps-dir` 参数的函数。"""
    monkeypatch.setattr(compose, "query_capabilities", _REAL_QUERY_CAPABILITIES)
    monkeypatch.setattr(compose, "_find_worker_spec", lambda module: False)
    monkeypatch.setattr(compose.shutil, "which", lambda name: None)
    monkeypatch.setattr(compose, "_nova_act_timeout_cached", None)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")
    for name in ("GHERKAI_WORKER_MIDSCENE_CMD", "GHERKAI_WORKER_MIDSCENE_CWD", "GHERKAI_WORKER_NOVAACT_CWD", "GHERKAI_STEPS_DIR",
                 "NOVA_ACT_TIMEOUT_S", "NOVA_GRACE_MARGIN_S", "NOVA_MODEL_ID", "PYTHONIOENCODING", *_C_LOCALE):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CMD", f"{shlex.quote(sys.executable)} -m gherkai_worker_novaact")
    monkeypatch.chdir(tmp_path)  # 当前目录下没有 steps/ 与配置文件

    def place(name: str) -> list[str]:
        latin1, c_locale, surrogate_step = _INPUTS[name]
        if latin1:
            monkeypatch.setenv("PYTHONIOENCODING", "latin-1")
        for key, value in (_C_LOCALE.items() if c_locale else ()):
            monkeypatch.setenv(key, value)
        if not surrogate_step:
            return []
        steps = tmp_path / "steps-with-surrogate"
        steps.mkdir()
        (steps / "surrogate.py").write_text(_SURROGATE_STEP_FILE, encoding="utf-8")
        return ["--steps-dir", str(steps)]

    return place


@pytest.mark.parametrize("name", list(_INPUTS))
def test_list_engines_reports_novaact_available(name, capsys, real_novaact):
    """list-engines --json 以 0 退出、标准错误为空，文档整份是两行：midscene 没有定位到（写处置指引），novaact 可用（拉起命令是显式
    覆写的那一条，没有原因）。"""
    steps_args = real_novaact(name)
    got = cli_exit(capsys, ["list-engines", "--json", *steps_args])
    assert (got.code, json.loads(got.out), got.err) == (0, [
        {"engine": "midscene", "available": False, "cmd": None, "cwd": None, "source": None, "hint": _MIDSCENE_NOT_FOUND, "reason": None},
        {"engine": "novaact", "available": True, "cmd": [sys.executable, "-m", "gherkai_worker_novaact"], "cwd": None,
         "source": "env GHERKAI_WORKER_NOVAACT_CMD", "hint": None, "reason": None},
    ], "")


@pytest.mark.parametrize("name", list(_INPUTS))
def test_list_deterministic_lists_the_steps_of_novaact(name, capsys, real_novaact):
    """list-deterministic --engine novaact --json 以 0 退出、标准错误为空：清单先是内建导航一条，有 steps 目录时再列那条带代理项的模式，
    读回的模式与注册的相同。"""
    steps_args = real_novaact(name)
    steps = [_BUILTIN_STEP, _SURROGATE_STEP] if steps_args else [_BUILTIN_STEP]
    got = cli_exit(capsys, ["list-deterministic", "--engine", "novaact", "--json", *steps_args])
    assert (got.code, json.loads(got.out), got.err) == (0, {"engine": "novaact", "deterministic_steps": steps}, "")


@pytest.mark.parametrize("name", ["latin1", "c_locale"])
def test_list_deterministic_table_lists_the_builtin_step_of_novaact(name, capsys, real_novaact):
    """list-deterministic --engine novaact 的人读形态以 0 退出、标准错误为空：说明行接一张表，只有内建导航一行，说明与示例是中文与原样的
    地址，关键字是声明的两个，目标是桌面网页。"""
    real_novaact(name)
    got = cli_exit(capsys, ["list-deterministic", "--engine", "novaact"])
    assert (got.code, parse_output(got.out), got.err) == (0, [
        "引擎 novaact 的确定性 step（1 条；由该引擎 worker 的注册表维护）：",
        Table(["示例", "说明", "模式", "关键字", "目标"], [[_BUILTIN_EXAMPLE, _BUILTIN_DESCRIPTION, _BUILTIN_PATTERN, "Given / When", "桌面网页"]]),
    ], "")


# 人读表格里那条带代理项的 step 一行：模式里的三个代理项写成转义（转义里的反斜杠是格里的字符）
_SURROGATE_ROW = ["Given 打开首页", "打开首页", "^打开\\ud800首页\\udc80\\udc81$", "任意", "桌面网页"]


@pytest.mark.parametrize("name", ["surrogate_step", "both"])
def test_list_deterministic_table_writes_the_surrogates_of_a_pattern_as_escapes_in_line_with_the_frame(name, capsys, real_novaact):
    """list-deterministic --engine novaact --steps-dir <目录> 的人读形态，那条 step 的模式带不成对的代理项：以 0 退出、标准错误为空，说明行
    接一张两行的表，整张表解析得出（带转义的那一行与边框对齐），模式一格是转义之后的写法。"""
    steps_args = real_novaact(name)
    got = cli_exit(capsys, ["list-deterministic", "--engine", "novaact", *steps_args])
    assert (got.code, parse_output(got.out), got.err) == (0, [
        "引擎 novaact 的确定性 step（2 条；由该引擎 worker 的注册表维护）：",
        Table(["示例", "说明", "模式", "关键字", "目标"],
              [[_BUILTIN_EXAMPLE, _BUILTIN_DESCRIPTION, _BUILTIN_PATTERN, "Given / When", "桌面网页"], _SURROGATE_ROW]),
    ], "")


_LONG_DESCRIPTION_STEP_FILE = ('from gherkai_worker_novaact.deterministic import deterministic\n\n\n'
                               '@deterministic("^打开首页$", description="打开首页之后等待页面加载完成\\udc80，再检查标题栏与导航栏\\ud800是否都显示出来",\n'
                               '               example="Given 打开首页")\n'
                               'def open_home(ctx):\n'
                               '    pass\n')


def test_a_folded_description_with_surrogates_stays_in_line_with_the_frame(capsys, real_novaact, tmp_path, monkeypatch):
    """终端 80 列，list-deterministic --engine novaact --steps-dir <目录> 的人读形态，那条 step 的说明长到要在格内折行、其中带两个不成对的
    代理项：以 0 退出、标准错误为空；说明一列折过行，折出的各行都与边框对齐，接回之后是转义之后的写法。"""
    from gherkai_runtime import textui

    steps = tmp_path / "steps-with-a-long-description"
    steps.mkdir()
    (steps / "long.py").write_text(_LONG_DESCRIPTION_STEP_FILE, encoding="utf-8")
    monkeypatch.setattr(textui, "output_width", lambda: 80)
    got = cli_exit(capsys, ["list-deterministic", "--engine", "novaact", "--steps-dir", str(steps)])
    title, _, table = got.out.partition("\n")
    assert (got.code, title, parse_table(table, folded=(1, 4)), got.err) == (
        0, "引擎 novaact 的确定性 step（2 条；由该引擎 worker 的注册表维护）：",
        Table(["示例", "说明", "模式", "关键字", "目标"],
              [[_BUILTIN_EXAMPLE, _BUILTIN_DESCRIPTION, _BUILTIN_PATTERN, "Given / When", "桌面网页"],
               ["Given 打开首页", "打开首页之后等待页面加载完成\\udc80，再检查标题栏与导航栏\\ud800是否都显示出来", "^打开首页$", "任意", "桌面网页"]]),
        "")
    assert len(table.splitlines()) > 6, table   # 前提：说明一列确实折过行（不折时是上框、表头、分隔线、两行与下框共六行）
