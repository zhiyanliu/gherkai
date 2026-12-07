"""命令行工具的标准输出与标准错误遇到当前编码写不出的字符时写成转义（ADR 0041 决策三「写不出的字符」条）。

进程内的 capsys 换掉了两个输出流，照不出真实的流在编码时出错：这里的用例起真实的子进程（`python -m gherkai_cli`，与当前进程同一个
解释器、继承同一组模块搜索路径），按字节核两个输出流。worker 由打印给定输出的假 worker 子进程充当，经定位链第 1 级的显式覆写
（`GHERKAI_WORKER_<引擎>_CMD`）指向它。子进程的输出流编码由 `PYTHONIOENCODING` 定下：设成 `utf-8` 时与 UTF-8 终端相同，不成对的
代理项写不出；设成 `ascii` 时与非 UTF-8 终端相同，中文同样写不出；设成 `latin-1` 时与写得出一部分非 ASCII 字符（如 `é`、`·`）的
非 UTF-8 终端相同，带 `--json` 的命令在这样的流上同样只写 ASCII。人读的表格与树里写不出的字符在排版之前写成转义，列宽按写出来的字符算；
latin-1 与 ASCII 写不出框线，表格与树的框线与引导线是 ASCII 字符。

submit 启动的两种后台进程（`_tunnel_watch` 与 `_reconcile` 入口）同样起真实的子进程，由一段驱动按 `python -m gherkai_cli` 的方式执行
入口，只把接触外部的几处（隧道服务、轮询云端 run、推进 run）换成替身（见 `_BACKGROUND_DRIVER`），核回报之后写进日志的字节。
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys

import pytest

from gherkai_core.wire import WORKER_PROTOCOL_VERSION

from _exits import Table, Tree, WorkerExit, json_doc, parse_output, process_exit

# 假 worker：argv = <模式> <引擎> <旗标>。能力自述合约定，唯一一条确定性 step 的模式用代理项区间匹配一个基本平面之外的字符（不带 u
# 标志的 JS 正则的写法，四个代理项各不成对），描述里也有一个不成对的代理项；匹配查询对每条 step 都答命中这一条。match_not_json 模式的
# 匹配查询输出一段不是 JSON 的文字（UTF-8），里面有拉丁字母扩展区与基本平面之外的字符；JSON 的输出按 json.dumps 的缺省写法只用 ASCII。
# emoji 模式的那条 step 不带代理项，description 是「表情😀 é」（中文、基本平面之外的字符与 latin-1 写得出的 é）。
# 标准输入按字节读：子进程继承的 PYTHONIOENCODING 只管命令行工具这一侧的输出流
_FAKE_WORKER = r'''
import json, sys
mode, engine, flag = sys.argv[1], sys.argv[2], sys.argv[-1]
STEP = {"pattern": "^输入表情 (?<e>[\ud800-\udbff][\udc00-\udfff])$", "description": "说明\udc00", "example": "When 输入表情 x"}
if mode == "emoji":
    STEP = {"pattern": "^输入表情 x$", "description": "表情😀 é", "example": "When 输入表情 x"}
if flag == "--capabilities":
    print(json.dumps({"schema_version": %(protocol)d, "engine": engine, "min_grace_s": 31,
                      "targets": [{"device": "desktop", "ui_kinds": ["web"]}], "deterministic_steps": [STEP],
                      "model_id": "model-" + engine}))
    sys.exit(0)
if flag == "--match-steps":
    items = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    if mode == "match_not_json":
        sys.stdout.buffer.write("café 😀 不是 JSON\n".encode("utf-8"))
        sys.exit(0)
    print(json.dumps([{"pattern": STEP["pattern"], "description": STEP["description"]} for _ in items]))
    sys.exit(0)
sys.exit(1)
''' % {"protocol": WORKER_PROTOCOL_VERSION}

_PATTERN = "^输入表情 (?<e>[\ud800-\udbff][\udc00-\udfff])$"
_DESCRIPTION = "说明\udc00"


def _fake_worker_env(tmp_path):
    """在 tmp_path 下写好假 worker 与 n.feature，返回 (假 worker 的路径, 按输出流编码与 novaact 假 worker 的模式给出子进程环境的函数)。
    两个引擎都指向假 worker；输出流编码只由调用时给的 `encoding` 定：`PYTHONIOENCODING` 按它设下，宿主的 `PYTHONUTF8` 不继承
    （gherkai 读的环境变量已由共用的测试环境去掉）。"""
    script = tmp_path / "fake_worker.py"
    script.write_text(_FAKE_WORKER, encoding="utf-8")
    (tmp_path / "n.feature").write_text("@engine:novaact\nFeature: f\n  Scenario: s\n    When 输入表情 x\n", encoding="utf-8")
    base = {k: v for k, v in os.environ.items() if k != "PYTHONUTF8"}

    def env(encoding: str, novaact_mode: str) -> dict:
        given = dict(base, PYTHONIOENCODING=encoding)
        for engine, mode in (("novaact", novaact_mode), ("midscene", "ok")):
            given[f"GHERKAI_WORKER_{engine.upper()}_CMD"] = shlex.join([sys.executable, str(script), mode, engine])
        return given

    return script, env


@pytest.fixture
def gherkai_process(tmp_path):
    """在 tmp_path 下以真实子进程执行 `python -m gherkai_cli <参数…>` 的函数，返回整份出口（`process_exit`：两条流按 UTF-8 严格解码）。
    写出的字节是合法 UTF-8 的用例用它，按文字整份比：UTF-8 输出流上的，以及只写出 ASCII 的（ASCII 输出流上的全部输出，latin-1 输出流上
    带 `--json` 的标准输出）；只写出 ASCII 时，与 ASCII 的字面量相等即是。"""
    script, env = _fake_worker_env(tmp_path)

    def run(*argv: str, encoding: str = "utf-8", novaact_mode: str = "ok") -> WorkerExit:
        return process_exit([sys.executable, "-P", "-m", "gherkai_cli", *argv], env=env(encoding, novaact_mode), cwd=tmp_path)

    run.script = str(script)
    return run


@pytest.fixture
def cli(tmp_path):
    """同上，返回 (退出码, 标准输出的字节, 标准错误的字节)。要按原始字节比的用例用它（latin-1 输出流上的人读输出与标准错误写出的
    字节不是 UTF-8），帮助那一条也用它（同一份帮助在 UTF-8 与 ASCII 输出流上逐码点对照）。"""
    script, env = _fake_worker_env(tmp_path)

    def run(*argv: str, encoding: str = "utf-8", novaact_mode: str = "ok") -> tuple[int, bytes, bytes]:
        proc = subprocess.run([sys.executable, "-P", "-m", "gherkai_cli", *argv], cwd=tmp_path, env=env(encoding, novaact_mode),
                              capture_output=True, stdin=subprocess.DEVNULL, timeout=120)
        return proc.returncode, proc.stdout, proc.stderr

    return run


def _listed_step() -> dict:
    """list-deterministic --json 里那一条 step：取值与假 worker 自述里的相同（模式与描述都带着不成对的代理项）。"""
    return {"pattern": _PATTERN, "description": _DESCRIPTION, "example": "When 输入表情 x",
            "available_targets": [{"device": "desktop", "ui_kinds": ["web"]}]}


def test_list_deterministic_json_writes_lone_surrogates_as_json_escapes(gherkai_process):
    """`list-deterministic --json`：以 0 结束、标准错误为空；不成对的代理项在标准输出的字节里是 `\\udc00` 这样的转义，整份输出按 UTF-8
    解码之后恰是一个标准 JSON 值加一个换行（`json_doc`），读出的值连同类型与自述里的相同。"""
    got = gherkai_process("list-deterministic", "--engine", "novaact", "--json")
    # 写不出的代理项写成转义，写得出的中文照原样
    assert got == WorkerExit(0, (
        '{\n  "engine": "novaact",\n  "deterministic_steps": [\n    {\n'
        '      "pattern": "^输入表情 (?<e>[\\ud800-\\udbff][\\udc00-\\udfff])$",\n'
        '      "description": "说明\\udc00",\n'
        '      "example": "When 输入表情 x",\n'
        '      "available_targets": [\n        {\n          "device": "desktop",\n          "ui_kinds": [\n            "web"\n'
        '          ]\n        }\n      ]\n    }\n  ]\n}\n'), "")
    assert json_doc(got.out) == {"engine": "novaact", "deterministic_steps": [_listed_step()]}


# list-deterministic 的人读输出（UTF-8 输出流上逐字如此）：代理项在排版之前写成转义，列宽按转义之后的字符算，带转义的那一行与边框对齐
_TABLE = (
    "引擎 novaact 的确定性 step（1 条；由该引擎 worker 的注册表维护）：\n"
    "╭─────────────────┬────────────┬─────────────────────────────────────────────────┬────────┬──────────╮\n"
    "│ 示例            │ 说明       │ 模式                                            │ 关键字 │ 目标     │\n"
    "├─────────────────┼────────────┼─────────────────────────────────────────────────┼────────┼──────────┤\n"
    "│ When 输入表情 x │ 说明\\udc00 │ ^输入表情 (?<e>[\\ud800-\\udbff][\\udc00-\\udfff])$ │ 任意   │ 桌面网页 │\n"
    "╰─────────────────┴────────────┴─────────────────────────────────────────────────┴────────┴──────────╯\n")
_TABLE_HEADER = ["示例", "说明", "模式", "关键字", "目标"]
# 同一张表在 ASCII 输出流上：非 ASCII 字符都在排版之前写成转义，框线是 ASCII 字符（上下框只在两端有「+」）
_TABLE_IN_ASCII = (
    "\\u5f15\\u64ce novaact \\u7684\\u786e\\u5b9a\\u6027 step\\uff081 \\u6761\\uff1b\\u7531\\u8be5\\u5f15\\u64ce worker \\u7684\\u6ce8"
    "\\u518c\\u8868\\u7ef4\\u62a4\\uff09\\uff1a\n"
    "+------------------------------------------------------------------------------------------------------------------------------------------------------------------------+\n"
    "| \\u793a\\u4f8b                    | \\u8bf4\\u660e       | \\u6a21\\u5f0f                                                    | \\u5173\\u952e\\u5b57 "
    "| \\u76ee\\u6807             |\n"
    "|---------------------------------+--------------------+-----------------------------------------------------------------+--------------------"
    "+--------------------------|\n"
    "| When \\u8f93\\u5165\\u8868\\u60c5 x | \\u8bf4\\u660e\\udc00 | ^\\u8f93\\u5165\\u8868\\u60c5 (?<e>[\\ud800-\\udbff][\\udc00-\\udfff])$ "
    "| \\u4efb\\u610f       | \\u684c\\u9762\\u7f51\\u9875 |\n"
    "+------------------------------------------------------------------------------------------------------------------------------------------------------------------------+\n")
# plan 的人读输出（UTF-8 输出流上逐字如此）
_PLAN = ("plan（用例预检，未执行）  1 job(scope)  ·  1 scenario  ·  远程访问会话 0  ·  default_engine=novaact\n"
         "└── job scope='n.feature:3' (name='s') engine=novaact target=desktop/web\n"
         "    └── scenario 'n.feature:3'  (1 step)\n"
         "        └── [0] When 输入表情 x  ← 确定性: 说明\\udc00\n")
# 同一棵树在 ASCII 输出流上：引导线是 ASCII 字符，节点里的非 ASCII 字符写成转义
_PLAN_IN_ASCII = (
    "plan\\uff08\\u7528\\u4f8b\\u9884\\u68c0\\uff0c\\u672a\\u6267\\u884c\\uff09  1 job(scope)  \\u00b7  1 scenario  \\u00b7  "
    "\\u8fdc\\u7a0b\\u8bbf\\u95ee\\u4f1a\\u8bdd 0  \\u00b7  default_engine=novaact\n"
    "`-- job scope='n.feature:3' (name='s') engine=novaact target=desktop/web\n"
    "    `-- scenario 'n.feature:3'  (1 step)\n"
    "        `-- [0] When \\u8f93\\u5165\\u8868\\u60c5 x  \\u2190 \\u786e\\u5b9a\\u6027: \\u8bf4\\u660e\\udc00\n")
_PLAN_ANNOTATION_IN_ASCII = "  \\u2190 \\u786e\\u5b9a\\u6027: \\u8bf4\\u660e\\udc00"


def _on_ascii(text: str) -> str:
    """一段只含基本平面字符的文字在 ASCII 输出流上的写法：非 ASCII 的每个码点写成 `\\uXXXX`。"""
    assert all(ord(ch) <= 0xFFFF for ch in text)
    return "".join(ch if ord(ch) < 0x80 else f"\\u{ord(ch):04x}" for ch in text)


def test_list_deterministic_table_writes_lone_surrogates_as_escapes(gherkai_process):
    """`list-deterministic`（人读的表）：以 0 结束、标准错误为空，表里的模式与说明里不成对的代理项写成转义，带转义的那一行与边框对齐，
    整张表解析得出。"""
    got = gherkai_process("list-deterministic", "--engine", "novaact")
    assert got == WorkerExit(0, _TABLE, "")
    assert parse_output(got.out) == [
        "引擎 novaact 的确定性 step（1 条；由该引擎 worker 的注册表维护）：",
        Table(_TABLE_HEADER, [["When 输入表情 x", "说明\\udc00", "^输入表情 (?<e>[\\ud800-\\udbff][\\udc00-\\udfff])$", "任意", "桌面网页"]])]


def test_plan_writes_the_annotation_with_a_lone_surrogate_as_an_escape(gherkai_process):
    """`plan`（人读）：以 0 结束、标准错误为空，那一步的确定性标注照出，描述里不成对的代理项写成转义。"""
    assert gherkai_process("plan", "n.feature") == WorkerExit(0, _PLAN, "")


def test_list_engines_json_reads_back_with_both_engines_available(gherkai_process):
    """`list-engines --json`：能力自述里有不成对的代理项的引擎照常判为可用，以 0 结束、标准错误为空，输出读得回。"""
    got = gherkai_process("list-engines", "--json")
    assert (got.code, json_doc(got.out), got.err) == (0, [
        {"engine": engine, "available": True, "cmd": [sys.executable, gherkai_process.script, "ok", engine], "cwd": None,
         "source": f"env GHERKAI_WORKER_{engine.upper()}_CMD", "hint": None, "reason": None}
        for engine in ("midscene", "novaact")], "")


def test_ascii_output_writes_chinese_as_escapes_without_a_traceback(gherkai_process):
    """输出流的编码是 ASCII（非 UTF-8 终端）：中文与不成对的代理项都写成 `\\uXXXX` 转义，不以编码错误的回溯结束。人读的表与 plan 的树
    逐字是这样写出的：框线与引导线是 ASCII 字符，表里的转义在排版之前写出、与框线对齐；`--json` 的输出全是 ASCII，恰是一个标准
    JSON 值加一个换行（`json_doc`），读出的值连同类型与自述里的相同。"""
    assert gherkai_process("list-deterministic", "--engine", "novaact", encoding="ascii") == WorkerExit(0, _TABLE_IN_ASCII, "")
    assert gherkai_process("plan", "n.feature", encoding="ascii") == WorkerExit(0, _PLAN_IN_ASCII, "")
    got = gherkai_process("list-deterministic", "--engine", "novaact", "--json", encoding="ascii")
    assert got == WorkerExit(0, (
        '{\n  "engine": "novaact",\n  "deterministic_steps": [\n    {\n'
        '      "pattern": "^\\u8f93\\u5165\\u8868\\u60c5 (?<e>[\\ud800-\\udbff][\\udc00-\\udfff])$",\n'
        '      "description": "\\u8bf4\\u660e\\udc00",\n'
        '      "example": "When \\u8f93\\u5165\\u8868\\u60c5 x",\n'
        '      "available_targets": [\n        {\n          "device": "desktop",\n          "ui_kinds": [\n            "web"\n'
        '          ]\n        }\n      ]\n    }\n  ]\n}\n'), "")
    assert json_doc(got.out) == {"engine": "novaact", "deterministic_steps": [_listed_step()]}


@pytest.mark.parametrize("argv", [("--help",), ("plan", "--help")])
def test_ascii_output_writes_help_as_escapes_without_a_traceback(cli, argv):
    """帮助在参数解析时就写出：输出流的编码是 ASCII 时，帮助里的中文同样写成 `\\uXXXX` 转义，以 0 结束、标准错误为空，不以编码错误的
    回溯结束。写出的是同一份帮助在 UTF-8 输出流上的文字逐个码点转义之后的样子。"""
    rc, out, err = cli(*argv)
    assert (rc, err) == (0, b"")
    help_text = out.decode("utf-8")
    assert "确定性" in help_text  # 前提：帮助里有 ASCII 写不出的字
    rc, out, err = cli(*argv, encoding="ascii")
    assert (rc, out.decode("ascii"), err) == (0, _on_ascii(help_text), b"")


def test_ascii_stderr_writes_json_escapes_for_every_character_it_cannot_write(gherkai_process):
    """标准错误与标准输出是同一种写法：编码是 ASCII 时，worker 输出里的拉丁字母扩展区字符与基本平面之外的字符同样写成 `\\uXXXX`（后者
    写成一对代理项的转义），不是解释器缺省的 `\\xNN` 与 `\\UNNNNNNNN`。这里是 plan 降级那一句：匹配查询的输出不是 JSON，句末引出它的开头。"""
    assert gherkai_process("plan", "n.feature", encoding="ascii", novaact_mode="match_not_json") == WorkerExit(
        0, _PLAN_IN_ASCII.replace(_PLAN_ANNOTATION_IN_ASCII, ""),  # 那一步没有标注
        "\\uff08\\u6807\\u6ce8\\u964d\\u7ea7\\uff09\\u5f15\\u64ce novaact \\u7684\\u786e\\u5b9a\\u6027\\u547d\\u4e2d\\u67e5\\u8be2"
        "\\u5931\\u8d25\\uff0c\\u8be5\\u5f15\\u64ce step \\u65e0\\u6d3e\\u53d1\\u6807\\u6ce8\\uff1a\\u5f15\\u64ce novaact \\u7684"
        "\\u786e\\u5b9a\\u6027 step \\u67e5\\u8be2\\u8f93\\u51fa\\u975e JSON\\uff1a\\u300ccaf\\u00e9 \\ud83d\\ude00 "
        "\\u4e0d\\u662f JSON\\u300d\n")


def test_explain_writes_a_lone_surrogate_in_the_evidence_as_an_escape(gherkai_process, tmp_path):
    """证据文件里的推理带不成对的代理项（Midscene 的写法，文件里是 `\\ud83d` 这样的转义；证据只供显示，照收）：`explain` 的人读形态以 0
    结束、标准错误为空，标准输出的字节按 UTF-8 解码是整份那一棵树，那个字符写成 `\\ud83d`、中文照原样。"""
    from test_main import (_EXPLAIN_TEXT_WITH_A_LONE_SURROGATE, _evidence_with_a_lone_surrogate, _explain_run,
                           _with_lone_surrogates_escaped)

    evidence = _with_lone_surrogates_escaped(json.dumps(_evidence_with_a_lone_surrogate(), ensure_ascii=False))
    root, run_id = _explain_run(tmp_path / "explain", evidence_text=evidence)
    assert gherkai_process("explain", run_id, "--report-dir", str(root)) == WorkerExit(0, _EXPLAIN_TEXT_WITH_A_LONE_SURROGATE, "")


# ---- 带 --json 的命令在不是 UTF-8 的输出流上只写 ASCII（ADR 0041 决策三「写不出的字符」条）----

# emoji 模式的假 worker 自述里那一条 step 读回的值（description 里有中文、基本平面之外的字符与 latin-1 写得出的 é）
_EMOJI_LISTING = {"engine": "novaact", "deterministic_steps": [
    {"pattern": "^输入表情 x$", "description": "表情😀 é", "example": "When 输入表情 x",
     "available_targets": [{"device": "desktop", "ui_kinds": ["web"]}]}]}
# list-deterministic --json 在 UTF-8 输出流上的整份文字：非 ASCII 字符照原样写出
_EMOJI_JSON_IN_UTF8 = ('{\n  "engine": "novaact",\n  "deterministic_steps": [\n    {\n'
                       '      "pattern": "^输入表情 x$",\n'
                       '      "description": "表情😀 é",\n'
                       '      "example": "When 输入表情 x",\n'
                       '      "available_targets": [\n        {\n          "device": "desktop",\n          "ui_kinds": [\n'
                       '            "web"\n          ]\n        }\n      ]\n    }\n  ]\n}\n')
# 同一份文档在 latin-1 与 ASCII 输出流上的整份文字：只有 ASCII，é 与 latin-1 写不出的字符一样写成转义，😀 写成一对代理项的转义
_EMOJI_JSON_IN_ASCII = ('{\n  "engine": "novaact",\n  "deterministic_steps": [\n    {\n'
                        '      "pattern": "^\\u8f93\\u5165\\u8868\\u60c5 x$",\n'
                        '      "description": "\\u8868\\u60c5\\ud83d\\ude00 \\u00e9",\n'
                        '      "example": "When \\u8f93\\u5165\\u8868\\u60c5 x",\n'
                        '      "available_targets": [\n        {\n          "device": "desktop",\n          "ui_kinds": [\n'
                        '            "web"\n          ]\n        }\n      ]\n    }\n  ]\n}\n')


@pytest.mark.parametrize("encoding, written", [("latin-1", _EMOJI_JSON_IN_ASCII), ("ascii", _EMOJI_JSON_IN_ASCII),
                                               ("utf-8", _EMOJI_JSON_IN_UTF8)], ids=["latin-1", "ascii", "utf-8"])
def test_list_deterministic_json_is_utf8_text_on_every_output_encoding(gherkai_process, encoding, written):
    """`list-deterministic --engine novaact --json`，自述里那条 step 的 description 是「表情😀 é」：以 0 结束、标准错误为空。输出编码不是
    UTF-8（latin-1、ASCII）时标准输出只有 ASCII，latin-1 写得出的 é 同样写成转义；UTF-8 时照原样写出。三种编码下的整份字节按 UTF-8
    严格解码之后各与字面量相等，读回的是同一份文档。"""
    got = gherkai_process("list-deterministic", "--engine", "novaact", "--json", encoding=encoding, novaact_mode="emoji")
    assert got == WorkerExit(0, written, "")
    assert json_doc(got.out) == _EMOJI_LISTING


# plan 的人读输出（emoji 模式）在三种输出编码上的整份字节：人读输出沿用终端的编码，只转义写不出的字符。latin-1 写得出的 · 与 é 是
# 那个编码的字节 0xB7 与 0xE9，中文、箭头与 😀 写成转义；ASCII 上全部非 ASCII 字符写成转义。两种编码都写不出引导线，树的引导线是 ASCII
# 字符
_EMOJI_PLAN_IN_UTF8 = ("plan（用例预检，未执行）  1 job(scope)  ·  1 scenario  ·  远程访问会话 0  ·  default_engine=novaact\n"
                       "└── job scope='n.feature:3' (name='s') engine=novaact target=desktop/web\n"
                       "    └── scenario 'n.feature:3'  (1 step)\n"
                       "        └── [0] When 输入表情 x  ← 确定性: 表情😀 é\n").encode("utf-8")
_EMOJI_PLAN_IN_LATIN1 = (b"plan\\uff08\\u7528\\u4f8b\\u9884\\u68c0\\uff0c\\u672a\\u6267\\u884c\\uff09  1 job(scope)  \xb7  1 scenario  \xb7  "
                         b"\\u8fdc\\u7a0b\\u8bbf\\u95ee\\u4f1a\\u8bdd 0  \xb7  default_engine=novaact\n"
                         b"`-- job scope='n.feature:3' (name='s') engine=novaact target=desktop/web\n"
                         b"    `-- scenario 'n.feature:3'  (1 step)\n"
                         b"        `-- [0] When \\u8f93\\u5165\\u8868\\u60c5 x  \\u2190 \\u786e\\u5b9a\\u6027: "
                         b"\\u8868\\u60c5\\ud83d\\ude00 \xe9\n")
_EMOJI_PLAN_IN_ASCII = (b"plan\\uff08\\u7528\\u4f8b\\u9884\\u68c0\\uff0c\\u672a\\u6267\\u884c\\uff09  1 job(scope)  \\u00b7  1 scenario  "
                        b"\\u00b7  \\u8fdc\\u7a0b\\u8bbf\\u95ee\\u4f1a\\u8bdd 0  \\u00b7  default_engine=novaact\n"
                        b"`-- job scope='n.feature:3' (name='s') engine=novaact target=desktop/web\n"
                        b"    `-- scenario 'n.feature:3'  (1 step)\n"
                        b"        `-- [0] When \\u8f93\\u5165\\u8868\\u60c5 x  \\u2190 \\u786e\\u5b9a\\u6027: "
                        b"\\u8868\\u60c5\\ud83d\\ude00 \\u00e9\n")


# 写不出框线的输出流上（latin-1、ASCII），表格与树的框线与引导线是 ASCII 字符；`parse_output` 认的是 UTF-8 输出流上的那一种。两种框线的
# 每个字符都占一格、位置相同，`_with_unicode_frames` 按位置逐个换回之后交给它解析：格里的文字不动，不在框线位置上的 ASCII 字符也不动，
# 带转义的一格与框线对不齐时，解析照样在那一行抛出
_ASCII_GUIDES = {"    ": "    ", "|   ": "│   ", "+-- ": "├── ", "`-- ": "└── "}


def _ascii_border_to_unicode(line: str, columns: set[int], ascii_ends: str, ascii_mid: str, corners: str) -> str:
    """表格的一条 ASCII 横线换成 UTF-8 输出流上的那一条：两端与竖线位置上是预期的 ASCII 字符时换成 `corners` 里的三种，横线 `-` 换成
    `─`，别的字符原样留下。"""
    left, mid, right = corners
    last = len(line) - 1
    return "".join(left if k == 0 and ch == ascii_ends else right if k == last and ch == ascii_ends
                   else mid if k in columns and ch == ascii_mid else "─" if ch == "-" else ch for k, ch in enumerate(line))


def _with_unicode_frames(text: str) -> str:
    """一段人读输出里 ASCII 字符画的表格框线与树的引导线换成 UTF-8 输出流上的写法（见上）。竖线的位置取自表头下的分隔线：ASCII 框线的
    上下框只在两端有「+」。"""
    lines = text.split("\n")
    in_table: set[int] = set()
    for sep, line in enumerate(lines):
        if not line.startswith("|-"):
            continue
        columns = {k for k, ch in enumerate(line) if ch in "|+"}
        top = max(j for j in range(sep) if lines[j].startswith("+-"))
        bottom = next(j for j in range(sep + 1, len(lines)) if lines[j].startswith("+-"))
        lines[top] = _ascii_border_to_unicode(lines[top], columns, "+", "-", "╭┬╮")
        lines[sep] = _ascii_border_to_unicode(line, columns, "|", "+", "├┼┤")
        lines[bottom] = _ascii_border_to_unicode(lines[bottom], columns, "+", "-", "╰┴╯")
        for j in [*range(top + 1, sep), *range(sep + 1, bottom)]:
            lines[j] = "".join("│" if k in columns and ch == "|" else ch for k, ch in enumerate(lines[j]))
        in_table.update(range(top, bottom + 1))
    for j, line in enumerate(lines):
        pos = 0
        while j not in in_table and line[pos:pos + 4] in _ASCII_GUIDES:
            line = line[:pos] + _ASCII_GUIDES[line[pos:pos + 4]] + line[pos + 4:]
            pos += 4
        lines[j] = line
    return "\n".join(lines)


def _parsed(out: bytes, encoding: str) -> list:
    """按输出流的编码解码之后解析整份人读输出；不是 UTF-8 的先把 ASCII 框线与引导线换回（`_with_unicode_frames`）。"""
    text = out.decode(encoding)
    return parse_output(text if encoding == "utf-8" else _with_unicode_frames(text))


# emoji 模式的 plan 树按各编码解码之后的节点：latin-1 写得出的 · 与 é 照原样，别的非 ASCII 字符是转义
_EMOJI_PLAN_ROOT_ESCAPED = ("plan\\uff08\\u7528\\u4f8b\\u9884\\u68c0\\uff0c\\u672a\\u6267\\u884c\\uff09  1 job(scope)  %(dot)s  1 scenario  "
                            "%(dot)s  \\u8fdc\\u7a0b\\u8bbf\\u95ee\\u4f1a\\u8bdd 0  %(dot)s  default_engine=novaact")
_EMOJI_PLAN_STEP_ESCAPED = ("[0] When \\u8f93\\u5165\\u8868\\u60c5 x  \\u2190 \\u786e\\u5b9a\\u6027: "
                            "\\u8868\\u60c5\\ud83d\\ude00 %(e)s")
_EMOJI_PLAN_TREES = {
    "utf-8": ("plan（用例预检，未执行）  1 job(scope)  ·  1 scenario  ·  远程访问会话 0  ·  default_engine=novaact",
              "[0] When 输入表情 x  ← 确定性: 表情😀 é"),
    "latin-1": (_EMOJI_PLAN_ROOT_ESCAPED % {"dot": "·"}, _EMOJI_PLAN_STEP_ESCAPED % {"e": "é"}),
    "ascii": (_EMOJI_PLAN_ROOT_ESCAPED % {"dot": "\\u00b7"}, _EMOJI_PLAN_STEP_ESCAPED % {"e": "\\u00e9"}),
}


@pytest.mark.parametrize("encoding, written", [("latin-1", _EMOJI_PLAN_IN_LATIN1), ("ascii", _EMOJI_PLAN_IN_ASCII),
                                               ("utf-8", _EMOJI_PLAN_IN_UTF8)], ids=["latin-1", "ascii", "utf-8"])
def test_human_output_keeps_the_terminal_encoding_and_escapes_only_what_it_cannot_write(cli, encoding, written):
    """不带 `--json` 的人读命令（`plan`，emoji 模式的标注带「表情😀 é」）：以 0 结束、标准错误为空，标准输出沿用终端的编码，只把这个编码
    写不出的字符写成转义。latin-1 上 · 与 é 按 latin-1 的字节写出；只有带 `--json` 的命令在不是 UTF-8 的输出流上才只写 ASCII。按那个编码
    解码之后整棵树解析得出，各节点是写出来的文字。"""
    got = cli("plan", "n.feature", encoding=encoding, novaact_mode="emoji")
    assert got == (0, written, b"")
    root, step = _EMOJI_PLAN_TREES[encoding]
    assert _parsed(got[1], encoding) == [Tree([(0, root), (1, "job scope='n.feature:3' (name='s') engine=novaact target=desktop/web"),
                                               (2, "scenario 'n.feature:3'  (1 step)"), (3, step)])]


# list-deterministic 的人读表格（emoji 模式）在三种输出编码上的整份字节：说明一格是「表情😀 é」。UTF-8 上没有任何转义；latin-1 与 ASCII
# 上框线是 ASCII 字符，格里写不出的字符在排版之前写成转义、列宽按转义之后的字符算，latin-1 写得出的 é 是那个编码的字节 0xE9
_EMOJI_TABLE_IN_UTF8 = ("引擎 novaact 的确定性 step（1 条；由该引擎 worker 的注册表维护）：\n"
                        "╭─────────────────┬──────────┬──────────────┬────────┬──────────╮\n"
                        "│ 示例            │ 说明     │ 模式         │ 关键字 │ 目标     │\n"
                        "├─────────────────┼──────────┼──────────────┼────────┼──────────┤\n"
                        "│ When 输入表情 x │ 表情😀 é │ ^输入表情 x$ │ 任意   │ 桌面网页 │\n"
                        "╰─────────────────┴──────────┴──────────────┴────────┴──────────╯\n").encode("utf-8")
_EMOJI_TABLE_TITLE_ESCAPED = (b"\\u5f15\\u64ce novaact \\u7684\\u786e\\u5b9a\\u6027 step\\uff081 \\u6761\\uff1b\\u7531\\u8be5\\u5f15\\u64ce "
                              b"worker \\u7684\\u6ce8\\u518c\\u8868\\u7ef4\\u62a4\\uff09\\uff1a\n")
_EMOJI_TABLE_IN_LATIN1 = (
    _EMOJI_TABLE_TITLE_ESCAPED
    + b"+---------------------------------------------------------------------------------------------------------------------------------------------+\n"
    b"| \\u793a\\u4f8b                    | \\u8bf4\\u660e               | \\u6a21\\u5f0f                 | \\u5173\\u952e\\u5b57 | \\u76ee\\u6807             |\n"
    b"|---------------------------------+----------------------------+------------------------------+--------------------+--------------------------|\n"
    b"| When \\u8f93\\u5165\\u8868\\u60c5 x | \\u8868\\u60c5\\ud83d\\ude00 \xe9 | ^\\u8f93\\u5165\\u8868\\u60c5 x$ | \\u4efb\\u610f       "
    b"| \\u684c\\u9762\\u7f51\\u9875 |\n"
    b"+---------------------------------------------------------------------------------------------------------------------------------------------+\n")
_EMOJI_TABLE_IN_ASCII = (
    _EMOJI_TABLE_TITLE_ESCAPED
    + b"+--------------------------------------------------------------------------------------------------------------------------------------------------+\n"
    b"| \\u793a\\u4f8b                    | \\u8bf4\\u660e                    | \\u6a21\\u5f0f                 | \\u5173\\u952e\\u5b57 "
    b"| \\u76ee\\u6807             |\n"
    b"|---------------------------------+---------------------------------+------------------------------+--------------------"
    b"+--------------------------|\n"
    b"| When \\u8f93\\u5165\\u8868\\u60c5 x | \\u8868\\u60c5\\ud83d\\ude00 \\u00e9 | ^\\u8f93\\u5165\\u8868\\u60c5 x$ | \\u4efb\\u610f       "
    b"| \\u684c\\u9762\\u7f51\\u9875 |\n"
    b"+--------------------------------------------------------------------------------------------------------------------------------------------------+\n")


# 同一张表按各编码解码之后的说明行与各格：latin-1 与 ASCII 只差 é 的写法
def _escaped_emoji_table(e: str) -> list:
    return [_EMOJI_TABLE_TITLE_ESCAPED.decode("ascii").rstrip("\n"),
            Table(["\\u793a\\u4f8b", "\\u8bf4\\u660e", "\\u6a21\\u5f0f", "\\u5173\\u952e\\u5b57", "\\u76ee\\u6807"],
                  [["When \\u8f93\\u5165\\u8868\\u60c5 x", "\\u8868\\u60c5\\ud83d\\ude00 " + e, "^\\u8f93\\u5165\\u8868\\u60c5 x$",
                    "\\u4efb\\u610f", "\\u684c\\u9762\\u7f51\\u9875"]])]


_EMOJI_TABLES = {
    "utf-8": ["引擎 novaact 的确定性 step（1 条；由该引擎 worker 的注册表维护）：",
              Table(_TABLE_HEADER, [["When 输入表情 x", "表情😀 é", "^输入表情 x$", "任意", "桌面网页"]])],
    "latin-1": _escaped_emoji_table("é"),
    "ascii": _escaped_emoji_table("\\u00e9"),
}


@pytest.mark.parametrize("encoding, written", [("latin-1", _EMOJI_TABLE_IN_LATIN1), ("ascii", _EMOJI_TABLE_IN_ASCII),
                                               ("utf-8", _EMOJI_TABLE_IN_UTF8)], ids=["latin-1", "ascii", "utf-8"])
def test_human_table_escapes_what_the_terminal_cannot_write_before_the_layout(cli, encoding, written):
    """`list-deterministic --engine novaact` 的人读表格，说明一格是「表情😀 é」：以 0 结束、标准错误为空，整份字节与字面量相等。表格沿用
    终端的编码、只转义写不出的字符，转义在排版之前写出，列宽按写出来的字符算：按那个编码解码之后整张表解析得出（框线对齐），各格是
    写出来的文字。UTF-8 上没有任何转义。"""
    got = cli("list-deterministic", "--engine", "novaact", encoding=encoding, novaact_mode="emoji")
    assert got == (0, written, b"")
    assert _parsed(got[1], encoding) == _EMOJI_TABLES[encoding]


# plan --json 的整份文档（场景名是 latin-1 写得出的「café」）：name 与 text 两处按输出编码换写法
_CAFE_PLAN_JSON = ('{\n  "default_engine": "novaact",\n  "job_count": 1,\n  "scenario_count": 1,\n  "device_session_count": 0,\n'
                   '  "devices": {},\n  "jobs": [\n    {\n      "scope_id": "e.feature:3",\n      "scope_name": "%(name)s",\n'
                   '      "engine": "novaact",\n      "scenarios": [\n        {\n          "id": "e.feature:3",\n'
                   '          "name": "%(name)s",\n          "steps": [\n            {\n              "index": 0,\n'
                   '              "keyword": "When",\n              "text": "%(text)s"\n            }\n          ]\n        }\n'
                   '      ],\n      "assertion_votes": 1,\n      "timeout_s": 300.0,\n      "target": {\n        "device": "desktop",\n'
                   '        "ui_kind": "web"\n      },\n      "device_request": null\n    }\n  ]\n}\n')
_CAFE_PLAN_IN_UTF8 = (_CAFE_PLAN_JSON % {"name": "café", "text": "输入表情 x"}).encode("utf-8")
_CAFE_PLAN_IN_ASCII = (_CAFE_PLAN_JSON % {"name": "caf\\u00e9", "text": "\\u8f93\\u5165\\u8868\\u60c5 x"}).encode("ascii")
# 同一次 plan 在标准错误上的降级那一句（匹配查询的输出不是 JSON，句末引出它的开头「café 😀 不是 JSON」）：标准错误沿用终端的编码，
# latin-1 上 é 是那个编码的字节 0xE9
_CAFE_DEGRADED_IN_UTF8 = ("（标注降级）引擎 novaact 的确定性命中查询失败，该引擎 step 无派发标注：引擎 novaact 的确定性 step 查询输出非 "
                          "JSON：「café 😀 不是 JSON」\n").encode("utf-8")
_CAFE_DEGRADED_ESCAPED = (b"\\uff08\\u6807\\u6ce8\\u964d\\u7ea7\\uff09\\u5f15\\u64ce novaact \\u7684\\u786e\\u5b9a\\u6027\\u547d\\u4e2d"
                          b"\\u67e5\\u8be2\\u5931\\u8d25\\uff0c\\u8be5\\u5f15\\u64ce step \\u65e0\\u6d3e\\u53d1\\u6807\\u6ce8\\uff1a"
                          b"\\u5f15\\u64ce novaact \\u7684\\u786e\\u5b9a\\u6027 step \\u67e5\\u8be2\\u8f93\\u51fa\\u975e JSON\\uff1a"
                          b"\\u300ccaf%s \\ud83d\\ude00 \\u4e0d\\u662f JSON\\u300d\n")
_CAFE_DEGRADED_IN_LATIN1 = _CAFE_DEGRADED_ESCAPED % b"\xe9"
_CAFE_DEGRADED_IN_ASCII = _CAFE_DEGRADED_ESCAPED % b"\\u00e9"
# 那份文档读回的值
_CAFE_PLAN = {
    "default_engine": "novaact", "job_count": 1, "scenario_count": 1, "device_session_count": 0, "devices": {},
    "jobs": [{"scope_id": "e.feature:3", "scope_name": "café", "engine": "novaact",
              "scenarios": [{"id": "e.feature:3", "name": "café", "steps": [{"index": 0, "keyword": "When", "text": "输入表情 x"}]}],
              "assertion_votes": 1, "timeout_s": 300.0, "target": {"device": "desktop", "ui_kind": "web"}, "device_request": None}]}


@pytest.mark.parametrize("encoding, out_written, err_written", [
    ("latin-1", _CAFE_PLAN_IN_ASCII, _CAFE_DEGRADED_IN_LATIN1), ("ascii", _CAFE_PLAN_IN_ASCII, _CAFE_DEGRADED_IN_ASCII),
    ("utf-8", _CAFE_PLAN_IN_UTF8, _CAFE_DEGRADED_IN_UTF8)], ids=["latin-1", "ascii", "utf-8"])
def test_plan_json_is_utf8_text_while_its_stderr_keeps_the_terminal_encoding(cli, tmp_path, encoding, out_written, err_written):
    """另一条带 `--json` 的命令（`plan e.feature --json`，场景名「café」；匹配查询的输出不是 JSON，标准错误上有降级那一句，句里有
    「café 😀」）：以 0 结束。标准输出与 `list-deterministic --json` 同一种写法：不是 UTF-8 的输出流上只有 ASCII，latin-1 写得出的
    é 同样写成转义；三种编码下的整份字节各与字面量相等，各按 UTF-8 严格解码、读回的是同一份文档。标准错误不跟着改：沿用终端的编码，
    latin-1 上 é 照那个编码的字节写出，只转义写不出的字符。"""
    (tmp_path / "e.feature").write_text("@engine:novaact\nFeature: f\n  Scenario: café\n    When 输入表情 x\n", encoding="utf-8")
    rc, out, err = cli("plan", "e.feature", "--json", encoding=encoding, novaact_mode="match_not_json")
    assert (rc, out, err) == (0, out_written, err_written)
    assert json_doc(out.decode("utf-8")) == _CAFE_PLAN


# ---- submit 启动的两种后台进程：回报之后写进日志的文字同一种写法 ----

# 后台进程的驱动：在真实进程里按 `python -m gherkai_cli <入口> --report-fd N` 的方式执行命令行工具的入口（argv 即入口与参数），只把
# 接触外部的几处换掉。隧道服务换成不联网的假服务；守护进程轮询云端 run 的那一步换成立即读到 run 已结束（passed）；后台推进进程推进 run
# 的那一步换成往标准错误写一句（推进期间的进度与说明都写在那里），句子里有拉丁字母扩展区、基本平面之外的字符与一个不成对的代理项
_BACKGROUND_DRIVER = r'''
import runpy, sys
from gherkai_core.model import Status
from gherkai_runtime import detached, tunnel as gtunnel, tunnel_host
from gherkai_cli.console import progress

class FakeTunnel:
    def start(self, local_origin, *, closes_at, timeout_s=None):
        return gtunnel.TunnelInfo(url="https://t.example", local_origin=gtunnel.normalize_origin(local_origin),
                                  warmup_url="https://t.example/warmup", closer=lambda: None)

gtunnel.PROVIDERS["ngrok"] = FakeTunnel
tunnel_host.watch_cloud_run = lambda run_id, **kw: tunnel_host.WatchEnd(reason="run_ended", status=Status.PASSED)
detached.advance_local_run = lambda advancer, meta, **kw: progress("后台推进：café 😀 \udc00")
runpy.run_module("gherkai_cli", run_name="__main__", alter_sys=True)
'''


def _start_background(entry: str, env: dict) -> tuple[subprocess.Popen, int, int]:
    """以 `entry` 启动一个后台进程（经驱动），返回 (进程, 它标准输入的写端, 回报管道的读端)；输出流的编码是 ASCII。"""
    stdin_r, stdin_w = os.pipe()
    report_r, report_w = os.pipe()
    try:
        proc = subprocess.Popen([sys.executable, "-P", "-c", _BACKGROUND_DRIVER, entry, "--report-fd", str(report_w)],
                                stdin=stdin_r, stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=(report_w,),
                                env=dict(env, PYTHONIOENCODING="ascii"))
    finally:
        os.close(stdin_r)
        os.close(report_w)
    return proc, stdin_w, report_r


def _background_env(tmp_path) -> dict:
    """后台进程的环境：不继承宿主的 `PYTHONUTF8`（输出流编码由 `_start_background` 设下的 `PYTHONIOENCODING` 定），系统临时目录
    指到 tmp_path（守护进程的日志落在那里），时区固定（日志里的时刻按本机时间写）。gherkai 读的环境变量已由共用的测试环境去掉。"""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONUTF8"}
    return dict(env, TMPDIR=str(tmp_path), TZ="Asia/Shanghai")


def test_tunnel_watch_daemon_writes_its_log_with_escapes_on_an_ascii_stream(tmp_path):
    """隧道守护进程（`_tunnel_watch` 入口）的输出流编码是 ASCII：收到 run 的标识之后写进日志的两句里，中文写成 `\\uXXXX` 转义，不以
    编码错误结束；以 0 结束，回报之前标准输出与标准错误都没有写字。"""
    from gherkai_runtime import handoff

    run_id, closes_at = "20300101T000000Z-aaaaaa", "2099-01-01T00:00:00+00:00"
    proc, stdin_w, report_r = _start_background("_tunnel_watch", _background_env(tmp_path))
    try:
        assert handoff.write_all(stdin_w, handoff.encode_watch_input(handoff.WatchInput(
            local_origin="http://localhost:3000", tunnel_provider="ngrok", closes_at=closes_at, runs_table="T",
            region="us-east-1", profile=None)))
        report = handoff.decode_watch_report(handoff.read_line(report_r))
        assert handoff.write_all(stdin_w, f"{run_id}\n".encode("ascii"))
    finally:
        os.close(stdin_w)
        os.close(report_r)
    out, err = proc.communicate(timeout=60)
    assert (proc.returncode, report.exit_code, out, err) == (0, 0, b"", b"")
    log = (tmp_path / f"gherkai-tunnel-watch-{run_id}.log").read_bytes().decode("ascii")
    assert log == _on_ascii(f"tunnel-watch: 隧道已建立，等待 run {run_id} 结束（最晚到 2099-01-01 08:00:00 关闭）\n"
                            f"tunnel-watch: run {run_id} 已结束（passed），隧道已关闭\n")


@pytest.mark.real_filesystem
def test_reconcile_writes_its_log_with_json_escapes_on_an_ascii_stream(tmp_path):
    """本机后台推进进程（`_reconcile` 入口）的输出流编码是 ASCII：建成 run、回报之后写进 reconcile.log 的一句里，写不出的字符逐个写成
    `\\uXXXX`（基本平面之外的写成一对代理项的转义），不是解释器缺省的 `\\xNN` 与 `\\UNNNNNNNN`；以 0 结束，回报之前标准输出与标准错误
    都没有写字。"""
    from gherkai_core.model import Job, Scenario, Step
    from gherkai_runtime import handoff

    job = Job(scope_id="s", scope_name="s", engine="novaact", timeout_s=300.0,
              scenarios=(Scenario(id="t.feature:2", name="s", steps=(Step(0, "When", "x"),)),))
    reports = tmp_path / "reports"
    proc, stdin_w, report_r = _start_background("_reconcile", _background_env(tmp_path))
    try:
        assert handoff.write_all(stdin_w, handoff.encode_advancer_input(handoff.AdvancerInput(
            jobs=(job,), steps_dir=None, max_concurrency=1, per_job_tail_s=310.0, expose_local=None,
            tunnel_provider="ngrok", region="us-east-1", profile=None, report_dir=str(reports))))
        report = handoff.decode_advancer_report(handoff.read_line(report_r))
    finally:
        os.close(stdin_w)
        os.close(report_r)
    out, err = proc.communicate(timeout=60)
    assert (proc.returncode, report.exit_code, report.message, out, err) == (0, 0, None, b"", b"")
    log = (reports / report.run_id / "reconcile.log").read_bytes().decode("ascii")
    assert log == "\\u540e\\u53f0\\u63a8\\u8fdb\\uff1acaf\\u00e9 \\ud83d\\ude00 \\udc00\n"
