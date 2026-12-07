"""查用例写法的工具（cli/tests/_case_forms.py）的用例与它在全仓上的护栏。

工具自己的用例：每条规则各有报出的样例与放行的样例（相近而合乎形态的写法、不是 Exception 子类的类、输入一侧的同名写法），每格一条，
期望是整份命中清单的字面量；样例逐个用到工具里各张名单的每一项（取一部分的方法与函数、改写与切开的写法、共用入口与它们的字段、读出
口的共用辅助、记下调用与文件操作的共用辅助、夹具、子进程的写法、打开方式、期望一侧经过的包装、钉住常量的写法）。工具里的几张表（共
用入口、交回句柄的共用辅助与句柄上交回出口里一项的方法、读出口与读文件的共用辅助、记下调用与文件操作的共用辅助、worker 的入口函数、
仓库路径常量、测试目录、Lambda 的入口、规则）与字面量整份相等；共用入口的各字段另与辅助返回的出口类型的字段对照，句柄的类就是交回句
柄的辅助交回的那个，各表点名的 `_exits` 辅助都在它的 `__all__` 里。跨文件的解析（导入的函数与夹具、conftest 里的夹具）由给出的语料
里写定的别的文件核对。命令行经真实子进程（`process_exit`）执行，出口整份比对：仓库之外的文件直接给出；仓库里的文件、目录的展开、登
记的例外、别的测试文件里的钉法、自己写定的生产模块、`--update-table` 与全仓护栏的比对，在临时目录里搭一个仓库的缩影（工具的副本、指
回本仓库的生产包、git 工作区）执行，样例的内容与登记表由用例写定，改后的登记表整份比对、另核表有没有被写过。全仓护栏的比对是工具的
`table_problems`，护栏与缩影里的两格调的是同一个函数。工具自身的缺陷没有现成的输入能触发，那一格经 `main_exit` 在进程里换上一个抛出
异常的函数。

全仓一条：五个 Python 测试目录里 git 列出的每个 Python 文件（测试文件、辅助模块、conftest 与交给子进程执行的脚本），命中数与「尚有
旧写法」的登记表 cli/tests/case_forms_pending.txt 逐文件、逐规则相等（登记过例外的命中不算）。不在表里的文件与规则必须没有命中；表里的数
只许降：少于登记时失败，说明里写把登记改成多少、用哪条命令改，多于登记时失败，说明里列出这个文件这条规则现在的各处命中。表用工具的
`--update-table` 更新（它拒绝让任何一行升高），这条命令写在表开头的说明里，有一条用例核对说明里的命令就是它。清理期间这张表是工作面，
清到一行不剩时把表连同这一段说明删去，这一条改为全部测试文件零命中。登记的例外各自还要有命中，没有了即失败：理由已不成立的登记要
删去。登记的增删由读 diff 的人核对，不另拿 `REGISTERED` 与字面量整份相比。
"""
from __future__ import annotations

import ast
import os
import re
import shlex
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import _case_forms
import _exits
from _case_forms import (LAMBDA_HANDLERS, PRODUCTION_PACKAGES, REGISTERED, REPO_PATHS, RULES, SHARED_ENTRIES, SHARED_HANDLES,
                         SHARED_PARTS, SHARED_READERS, SHARED_RECORDERS, TEST_DIRS, WORKER_MAINS, _TRANSPARENT_CALLS, Hit, against_table,
                         read_table, repository_hits, scan, stale_registrations, summary_lines, table_problems, unregistered)
from _exits import Exit, Raised, WorkerExit, json_doc, main_exit, matching_text, outcome, process_exit, typed, worker_env

REPO = Path(__file__).resolve().parents[2]
TOOL = REPO / "cli" / "tests" / "_case_forms.py"
TABLE = REPO / "cli" / "tests" / "case_forms_pending.txt"
SAMPLE = "sample/test_sample.py"
_COMMAND = shlex.join([sys.executable, str(TOOL)])   # 工具在说明里给出的照抄命令的开头


def _hits(source: str, *, corpus: dict[str, str] | None = None) -> list[Hit]:
    return scan({SAMPLE: textwrap.dedent(source)}, corpus or {})


def _hit(line: int, rule: str, text: str, scope: str = "test_a") -> Hit:
    return Hit(SAMPLE, line, scope, rule, text)


# ── 工具里的表 ────────────────────────────────────────────────────────────────

def test_the_lambda_entries_are_the_ones_the_stack_registers():
    assert LAMBDA_HANDLERS == frozenset({"exit_observer.handler", "reconciler.handler", "reconciler.kicker_handler"})


def test_the_shared_entries_table():
    assert SHARED_ENTRIES == {
        "_exits.cli_exit": ("code", "out", "err"),
        "_exits.main_exit": ("code", "out", "err"),
        "_exits.call_exit": ("value", "out", "err"),
        "_exits.lambda_exit": ("value", "out", "err", "logged"),
        "_exits.raised_exit": ("value", "out", "err"),
        "_exits.logged_exit": ("value", "out", "err", "logged"),
        "_exits.process_exit": ("code", "out", "err"),
        "_exits.novaact_worker_exit": ("code", "out", "err"),
        "_exits.process_bytes": ("code", "out", "err"),
        "_exits.RunningProcess.wait": ("code", "out", "err"),
        "_deploy_exits.deploy_main": ("code", "out", "err"),
        "_deploy_exits.DeployRig.run": ("code", "out", "err"),
    }


def _returned_exit_types() -> dict[str, str]:
    """共用入口返回的出口类型的名字，取自两个辅助模块的源：函数与方法的返回标注（`_deploy_exits` 不导入：它连带导入部署 provider，命令行
    前端的测试不依赖它）。"""
    found = {}
    for module, rel in (("_exits", "cli/tests/_exits.py"), ("_deploy_exits", "deploy_aws/tests/_deploy_exits.py")):
        tree = ast.parse((REPO / rel).read_bytes().decode("utf-8"))
        for node in tree.body:
            members = [(f"{module}.{node.name}.{m.name}", m) for m in node.body if isinstance(m, ast.FunctionDef)] \
                if isinstance(node, ast.ClassDef) else [(f"{module}.{node.name}", node)] if isinstance(node, ast.FunctionDef) else []
            found.update((name, ast.unparse(fn.returns)) for name, fn in members if fn.returns is not None)
    return found


def test_the_shared_entries_give_the_fields_of_the_exits_they_return():
    """共用入口的表与辅助对得上：各项的字段是它返回的出口类型（`_exits` 里的具名元组）的字段，按先后。"""
    returned = _returned_exit_types()
    assert {name: getattr(_exits, returned[name])._fields for name in SHARED_ENTRIES} == SHARED_ENTRIES


def test_every_helper_the_tool_names_in_exits_is_a_public_name_of_it():
    """工具各张表里点名的 `_exits` 辅助（共用入口、读出口与读文件的、记下调用与文件操作的、交回句柄的与句柄的类、句柄上交回出口里一项
    的、期望一侧经过的）都在它的 `__all__` 里：辅助改名或删去时表跟着改。"""
    named = [*SHARED_ENTRIES, *SHARED_READERS, *SHARED_RECORDERS, *SHARED_HANDLES, *SHARED_HANDLES.values(), *SHARED_PARTS,
             *_TRANSPARENT_CALLS]
    assert [name for name in named if name.startswith("_exits.") and name.split(".")[1] not in _exits.__all__] == []


def test_the_shared_readers_table():
    assert SHARED_READERS == {"_exits.json_doc": "read", "_exits.json_lines": "read", "_exits.parse_output": "read",
                              "_exits.parse_table": "read", "_exits.parse_tree": "read", "_exits.written_so_far": "written",
                              "_exits.tree": "snapshot", "_exits.frames_elided": "read", "_exits.fields_of": "read"}


def test_the_shared_recorders_table():
    assert SHARED_RECORDERS == {"_exits.aws_requests": "returned", "_exits.file_ops": "with", "_exits.spawns": "with"}


def test_the_worker_entries_table():
    assert WORKER_MAINS == frozenset({"gherkai_worker_novaact.run_scope.main", "gherkai_worker_novaact.__main__.main"})


def test_the_repository_path_constants_table():
    assert REPO_PATHS == frozenset({"_doc_rules.REPO", "_doc_rules.SKILL_ROOT", "_doc_rules.PRESENTATIONS",
                                    "_doc_rules.RELEASE_FOOTER"})


def test_the_test_directories_table():
    assert TEST_DIRS == ("cli/tests", "core/tests", "runtime/tests", "deploy_aws/tests", "engines/novaact/tests")


def test_the_rules_table():
    assert RULES == {
        "entry-main": "直接调用命令行的 main（gherkai_cli.__main__.main），不经 cli_exit；守的是 main 原样抛出异常时改用 "
                      "raised_exit(main, argv)，守的是 Ctrl-C 从 main 照常传出时改用 raised_exit(main, argv, interrupt=True)",
        "entry-worker-main": "直接调用 Nova Act worker 的入口函数（gherkai_worker_novaact 的 main），不经 main_exit 或 "
                             "novaact_worker_exit；守的是入口原样抛出异常时改用 raised_exit(main, argv)，守的是 Ctrl-C 从入口照常"
                             "传出时改用 raised_exit(main, argv, interrupt=True)",
        "entry-lambda": "直接调用 Lambda 的 handler，不经 lambda_exit",
        "entry-readouterr": "读 capsys、capfd 的 readouterr()，不经共用入口取两条流；入口抛出异常之后读两条流的改用 "
                            "raised_exit(main, argv)，Ctrl-C 照常传出之后读的改用 raised_exit(main, argv, interrupt=True)",
        "entry-subprocess": "用 subprocess.run、check_output 自己取子进程的输出，不经 process_exit（要流上的原始字节时用 process_bytes）",
        "entry-popen": "用 subprocess.Popen 经管道取子进程的输出，不经 running_process",
        "entry-wrapped": "调用经旧入口取出口的本地函数（函数体里有上面几条入口规则的命中，或它又调用这样的函数），或按参数名取用这样的"
                         "夹具",
        "exit-partial": "共用入口的出口、记下的调用与文件操作或读回的文件内容只比了一部分：in、startswith、count、len、re、取下标、"
                        "切片或属性、筛选、strip 之后再比",
        "raises": "用 pytest.raises 核 Exception 的子类，不经 outcome(...) == Raised(确切的类型, 整句)",
        "json-loads": "用 json.loads、json.load 读共用入口的输出或读回的文件，不经 json_doc（读回的文件给 end=\"\"）、json_lines",
        "read-text": "以文本方式读文件（read_text、文本方式的 open），不取字节按 UTF-8 严格解码（read_bytes().decode(\"utf-8\")，"
                     "或 tree 的条目的 data）",
        "expected-dataclass": "期望里构造的生产数据类带位置参数，或没有按关键字列全 init 的各字段",
        "expected-constant": "期望里用到的生产常量，全部测试里没有一条断言拿它与字面量整份相等",
        "eq-class": "测试文件里定义带 __eq__ 或 __ne__ 的类：期望里按要素比的部分用共用的匹配对象（matching、matching_text）",
    }


# ── 各条规则：报出与放行 ──────────────────────────────────────────────────────

_CELLS = [
    pytest.param("""\
        from gherkai_cli import __main__ as m
        from gherkai_cli.__main__ import main as run_cli
        import gherkai_cli.__main__


        def test_a():
            assert m.main(["status"]) == 2
            run_cli(["plan"])
            gherkai_cli.__main__.main([])


        def test_b():
            from gherkai_cli.__main__ import main
            main(["run"])
        """, [_hit(7, "entry-main", 'assert m.main(["status"]) == 2'), _hit(8, "entry-main", 'run_cli(["plan"])'),
              _hit(9, "entry-main", "gherkai_cli.__main__.main([])"), _hit(14, "entry-main", 'main(["run"])', "test_b")],
        id="entry-main-under-each-import-name"),
    pytest.param("""\
        import codex_usage
        from _exits import Exit, cli_exit


        def main(argv):
            return 0


        def test_a():
            assert cli_exit(["status"]) == Exit(2, "", "")
            assert main([]) == 0
            assert codex_usage.main([]) == 0
        """, [], id="entry-main-passes-cli-exit-and-other-mains"),
    pytest.param("""\
        import gherkai_worker_novaact.run_scope
        import gherkai_worker_novaact.run_scope as worker
        from gherkai_worker_novaact import __main__ as entry
        from gherkai_worker_novaact import run_scope as rs
        from gherkai_worker_novaact.run_scope import main as run_worker


        def test_a(monkeypatch):
            monkeypatch.setattr("sys.argv", ["gherkai-worker-novaact", "--capabilities"])
            assert rs.main() == 0
            run_worker()
            gherkai_worker_novaact.run_scope.main()
            assert worker.main() == 0
            entry.main()
            go = rs.main
            go()


        def test_b():
            from gherkai_worker_novaact.__main__ import main
            assert main() == 0


        def test_c():
            from _exits import Exit, main_exit
            assert main_exit(lambda argv: rs.main(), ["--capabilities"]) == Exit(0, "", "")
        """, [_hit(10, "entry-worker-main", "assert rs.main() == 0"), _hit(11, "entry-worker-main", "run_worker()"),
              _hit(12, "entry-worker-main", "gherkai_worker_novaact.run_scope.main()"),
              _hit(13, "entry-worker-main", "assert worker.main() == 0"), _hit(14, "entry-worker-main", "entry.main()"),
              _hit(16, "entry-worker-main", "go()"), _hit(21, "entry-worker-main", "assert main() == 0", "test_b"),
              _hit(26, "entry-worker-main", 'assert main_exit(lambda argv: rs.main(), ["--capabilities"]) == Exit(0, "", "")',
                   "test_c")],
        id="entry-worker-main-under-each-import-name-and-alias-and-wrapped-before-main-exit"),
    pytest.param("""\
        from _exits import Exit, WorkerExit, main_exit, novaact_worker_exit
        from gherkai_worker_novaact import __main__ as entry
        from gherkai_worker_novaact import run_scope as rs


        def main():
            return 0


        def test_a(job_line):
            assert main_exit(rs.main, ["--capabilities"]) == Exit(0, "{}\\n", "")
            assert main_exit(rs.main, [], stdin=job_line) == Exit(0, "", "")
            assert main_exit(entry.main, ["--match-steps"], stdin=b"[]") == Exit(0, "[]\\n", "")
            assert novaact_worker_exit("--capabilities") == WorkerExit(0, "{}\\n", "")
            assert rs._one_line("a") == "a"
            assert main() == 0
        """, [], id="entry-worker-main-passes-the-shared-entries-other-functions-and-other-mains"),
    pytest.param("""\
        import reconciler
        from _exits import LambdaExit, lambda_exit, outcome
        from gherkai_deploy_aws.lambdas.exit_observer import handler as observe


        def _entry():
            return reconciler.handler({"Records": []}, None)


        def _twice():
            return reconciler.handler({"Records": []}, None)


        def test_a():
            assert reconciler.kicker_handler({}, None) == {"ok": True}
            observe({"detail": {}}, None)
            assert outcome(_entry) == {"ok": True}
            assert lambda_exit(_twice) == LambdaExit({"ok": True}, [], [], [])
            assert _twice() == {"ok": True}
        """, [_hit(7, "entry-lambda", 'return reconciler.handler({"Records": []}, None)', "_entry"),
              _hit(11, "entry-lambda", 'return reconciler.handler({"Records": []}, None)', "_twice"),
              _hit(15, "entry-lambda", "assert reconciler.kicker_handler({}, None) == {\"ok\": True}"),
              _hit(16, "entry-lambda", 'observe({"detail": {}}, None)'),
              _hit(19, "entry-wrapped", 'assert _twice() == {"ok": True}')],
        id="entry-lambda-called-directly-and-in-wrappers-given-elsewhere"),
    pytest.param("""\
        import reconciler
        from _exits import LambdaExit, lambda_exit

        _ENTRIES = {"stream": lambda: reconciler.handler({"Records": []}, None)}


        def _entry():
            return reconciler.handler({"Records": []}, None)


        def test_a():
            assert lambda_exit(reconciler.handler, {"Records": []}, None) == LambdaExit({"ok": True}, [], [], [])
            assert lambda_exit(_ENTRIES["stream"]) == LambdaExit({"ok": True}, [], [], [])
            assert lambda_exit(_entry) == LambdaExit({"ok": True}, [], [], [])
            assert reconciler.exit_from_task({}) == (0, False, None, None)
        """, [], id="entry-lambda-passes-entries-given-to-lambda-exit"),
    pytest.param("""\
        def test_a(capsys):
            print("x")
            assert capsys.readouterr().out == "x\\n"


        def test_b(capfd):
            captured = capfd
            assert captured.readouterr() == ("", "")


        def test_c(capsysbinary, capfdbinary):
            assert capsysbinary.readouterr() == (b"", b"")
            assert capfdbinary.readouterr() == (b"", b"")
        """, [_hit(3, "entry-readouterr", 'assert capsys.readouterr().out == "x\\n"'),
              _hit(8, "entry-readouterr", 'assert captured.readouterr() == ("", "")', "test_b"),
              _hit(12, "entry-readouterr", 'assert capsysbinary.readouterr() == (b"", b"")', "test_c"),
              _hit(13, "entry-readouterr", 'assert capfdbinary.readouterr() == (b"", b"")', "test_c")], id="entry-readouterr"),
    pytest.param("""\
        from _exits import Exit, cli_exit


        def test_a(recorder):
            assert recorder.readouterr() == []
            assert cli_exit(["--version"]) == Exit(0, "gherkai 1.5.0\\n", "")
        """, [], id="entry-readouterr-passes-other-objects"),
    pytest.param("""\
        import subprocess
        import sys
        from subprocess import PIPE, run


        def test_a():
            proc = subprocess.run([sys.executable, "-c", "pass"], capture_output=True)
            out = subprocess.check_output(["git", "ls-files"])
            run(["true"], stdout=PIPE)
            subprocess.run(["true"], **{"stderr": subprocess.PIPE})
            subprocess.run(["true"], **{"capture_output": True})
            subprocess.run(["true"], **{name: subprocess.PIPE for name in ("stdout",)})
            options = {"stdout": subprocess.PIPE}
            subprocess.run(["true"], **options)
            status, text = subprocess.getstatusoutput("true")
            listing = subprocess.getoutput("ls")
        """, [_hit(7, "entry-subprocess", 'proc = subprocess.run([sys.executable, "-c", "pass"], capture_output=True)'),
              _hit(8, "entry-subprocess", 'out = subprocess.check_output(["git", "ls-files"])'),
              _hit(9, "entry-subprocess", 'run(["true"], stdout=PIPE)'),
              _hit(10, "entry-subprocess", 'subprocess.run(["true"], **{"stderr": subprocess.PIPE})'),
              _hit(11, "entry-subprocess", 'subprocess.run(["true"], **{"capture_output": True})'),
              _hit(12, "entry-subprocess", 'subprocess.run(["true"], **{name: subprocess.PIPE for name in ("stdout",)})'),
              _hit(14, "entry-subprocess", 'subprocess.run(["true"], **options)'),
              _hit(15, "entry-subprocess", 'status, text = subprocess.getstatusoutput("true")'),
              _hit(16, "entry-subprocess", 'listing = subprocess.getoutput("ls")')], id="entry-subprocess"),
    pytest.param("""\
        import subprocess
        import sys

        from _exits import WorkerExit, process_exit


        def test_a(tmp_path):
            subprocess.run([sys.executable, "-c", "pass"], check=True)
            with open(tmp_path / "out", "wb") as sink:
                subprocess.run(["true"], stdout=sink, stderr=subprocess.DEVNULL)
            assert process_exit([sys.executable, "-c", "pass"]) == WorkerExit(0, "", "")
        """, [], id="entry-subprocess-passes-runs-without-captured-output"),
    pytest.param("""\
        import subprocess


        def test_a():
            proc = subprocess.Popen(["cat"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            errors = subprocess.Popen(["true"], stderr=subprocess.PIPE)
        """, [_hit(5, "entry-popen", 'proc = subprocess.Popen(["cat"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)'),
              _hit(6, "entry-popen", 'errors = subprocess.Popen(["true"], stderr=subprocess.PIPE)')], id="entry-popen"),
    pytest.param("""\
        import subprocess


        def test_a():
            proc = subprocess.Popen(["cat"], stdin=subprocess.PIPE)
            other = subprocess.Popen(["true"], stdout=subprocess.DEVNULL)
        """, [], id="entry-popen-passes-a-pipe-on-stdin-only"),
    pytest.param("""\
        from _exits import cli_exit


        def test_a():
            got = cli_exit(["status"])
            assert "x" in got.out
            assert "y" not in got.err
            assert got.code in (0, 1)
            assert "z" not in got.out + got.err
            assert "w" in f"{got.out}"
            found = "v" in got.err
            assert found
        """, [_hit(6, "exit-partial", 'assert "x" in got.out'), _hit(7, "exit-partial", 'assert "y" not in got.err'),
              _hit(8, "exit-partial", "assert got.code in (0, 1)"),
              _hit(9, "exit-partial", 'assert "z" not in got.out + got.err'),
              _hit(10, "exit-partial", 'assert "w" in f"{got.out}"'), _hit(11, "exit-partial", 'found = "v" in got.err')],
        id="exit-partial-membership"),
    pytest.param("""\
        from _exits import cli_exit, json_doc


        def test_a():
            got = cli_exit(["status", "--json"])
            assert got.err.startswith("run")
            assert got.err.endswith("y\\n")
            assert got.out.count("\\n") == 2
            assert got.out.index("y") == 0
            assert got.out.find("y") >= 0
            assert got.out.rfind("y") == 3
            assert got.out.rindex("y") == 3
            assert json_doc(got.out).value.get("run_id") == "r1"
            assert json_doc(got.out).value.keys() == {"run_id"}
            assert list(json_doc(got.out).value.values()) == ["r1"]
        """, [_hit(6, "exit-partial", 'assert got.err.startswith("run")'),
              _hit(7, "exit-partial", 'assert got.err.endswith("y\\n")'),
              _hit(8, "exit-partial", 'assert got.out.count("\\n") == 2'),
              _hit(9, "exit-partial", 'assert got.out.index("y") == 0'),
              _hit(10, "exit-partial", 'assert got.out.find("y") >= 0'),
              _hit(11, "exit-partial", 'assert got.out.rfind("y") == 3'),
              _hit(12, "exit-partial", 'assert got.out.rindex("y") == 3'),
              _hit(13, "exit-partial", 'assert json_doc(got.out).value.get("run_id") == "r1"'),
              _hit(14, "exit-partial", 'assert json_doc(got.out).value.keys() == {"run_id"}'),
              _hit(15, "exit-partial", 'assert list(json_doc(got.out).value.values()) == ["r1"]')], id="exit-partial-methods"),
    pytest.param("""\
        import re

        from _exits import cli_exit


        def test_a():
            got = cli_exit(["status"])
            styled = re.compile("r")
            assert len(got.out) == 3
            assert list(filter(None, got.out.splitlines())) == ["a"]
            assert re.search("r", got.err)
            assert re.match("r", got.err)
            assert re.fullmatch("r", string=got.err)
            assert re.findall("r", got.out) == ["r"]
            assert list(re.finditer("r", got.out)) == []
            assert styled.findall(got.out) == ["r"]
            assert styled.search(got.err)
            assert styled.match(got.err)
            assert styled.fullmatch(got.err)
            assert list(styled.finditer(got.out)) == []
        """, [_hit(9, "exit-partial", "assert len(got.out) == 3"),
              _hit(10, "exit-partial", 'assert list(filter(None, got.out.splitlines())) == ["a"]'),
              _hit(11, "exit-partial", 'assert re.search("r", got.err)'),
              _hit(12, "exit-partial", 'assert re.match("r", got.err)'),
              _hit(13, "exit-partial", 'assert re.fullmatch("r", string=got.err)'),
              _hit(14, "exit-partial", 'assert re.findall("r", got.out) == ["r"]'),
              _hit(15, "exit-partial", 'assert list(re.finditer("r", got.out)) == []'),
              _hit(16, "exit-partial", 'assert styled.findall(got.out) == ["r"]'),
              _hit(17, "exit-partial", "assert styled.search(got.err)"),
              _hit(18, "exit-partial", "assert styled.match(got.err)"),
              _hit(19, "exit-partial", "assert styled.fullmatch(got.err)"),
              _hit(20, "exit-partial", "assert list(styled.finditer(got.out)) == []")], id="exit-partial-functions-and-regexes"),
    pytest.param("""\
        from _exits import call_exit, cli_exit, json_doc, json_lines, lambda_exit


        def test_a(handler):
            got = cli_exit(["status", "--json"])
            assert got.out.splitlines()[-1] == "done"
            assert got.err[:4] == "run "
            assert [line for line in got.out.splitlines() if line] == ["a"]
            last = got.err.splitlines()[0]
            assert last == "run r1"
            assert len(json_lines(got.out)) == 1
            assert json_doc(got.out).value["run_id"] == "r1"
            assert got[:2] == (0, "")
            assert {key: value for key, value in json_doc(got.out).value.items() if key != "at"} == {}
            lam = lambda_exit(handler, {}, None)
            assert lam.logged[0].message == "boom"
            assert lam.out[1:] == []
            raised = call_exit(int, "x")
            assert raised.value.message == "invalid literal"
            for line in cli_exit(["list-runs"]).out.splitlines()[1:]:
                assert line == "x"
        """, [_hit(6, "exit-partial", 'assert got.out.splitlines()[-1] == "done"'),
              _hit(7, "exit-partial", 'assert got.err[:4] == "run "'),
              _hit(8, "exit-partial", 'assert [line for line in got.out.splitlines() if line] == ["a"]'),
              _hit(9, "exit-partial", "last = got.err.splitlines()[0]"),
              _hit(11, "exit-partial", "assert len(json_lines(got.out)) == 1"),
              _hit(12, "exit-partial", 'assert json_doc(got.out).value["run_id"] == "r1"'),
              _hit(13, "exit-partial", 'assert got[:2] == (0, "")'),
              _hit(14, "exit-partial", 'assert {key: value for key, value in json_doc(got.out).value.items() if key != "at"} == {}'),
              _hit(16, "exit-partial", 'assert lam.logged[0].message == "boom"'),
              _hit(16, "exit-partial", 'assert lam.logged[0].message == "boom"'),
              _hit(17, "exit-partial", "assert lam.out[1:] == []"),
              _hit(19, "exit-partial", 'assert raised.value.message == "invalid literal"'),
              _hit(20, "exit-partial", 'for line in cli_exit(["list-runs"]).out.splitlines()[1:]:')],
        id="exit-partial-subscripts-slices-attributes-and-filters"),
    pytest.param("""\
        from _exits import cli_exit, json_doc, process_exit


        def test_a():
            got = cli_exit(["status"])
            assert got.out.strip() == "a"
            assert (got.code, got.out.rstrip(), got.err) == (0, "a", "")
            assert [got.code, got.err.lstrip()] == [0, "x"]
            assert {"out": got.out.strip()} == {"out": "a"}
            assert got.out.strip().splitlines() == ["a", "b"]
            assert got.out.rstrip("\\n").split("\\n") == ["a", "b"]
            assert json_doc(got.out.strip()) == {}
            out = got.out.strip()
            assert (got.code, out) == (0, "x")
            assert [line.strip() for line in got.out.splitlines()] == ["a", "b"]
            assert got.out.splitlines()[0].strip() == "a"
            worker = process_exit(["x"])
            assert (worker.code, worker.out.strip()) == (0, "v1.5.0")
        """, [_hit(6, "exit-partial", 'assert got.out.strip() == "a"'),
              _hit(7, "exit-partial", 'assert (got.code, got.out.rstrip(), got.err) == (0, "a", "")'),
              _hit(8, "exit-partial", 'assert [got.code, got.err.lstrip()] == [0, "x"]'),
              _hit(9, "exit-partial", 'assert {"out": got.out.strip()} == {"out": "a"}'),
              _hit(10, "exit-partial", 'assert got.out.strip().splitlines() == ["a", "b"]'),
              _hit(11, "exit-partial", 'assert got.out.rstrip("\\n").split("\\n") == ["a", "b"]'),
              _hit(12, "exit-partial", "assert json_doc(got.out.strip()) == {}"),
              _hit(13, "exit-partial", "out = got.out.strip()"),
              _hit(15, "exit-partial", 'assert [line.strip() for line in got.out.splitlines()] == ["a", "b"]'),
              _hit(16, "exit-partial", 'assert got.out.splitlines()[0].strip() == "a"'),
              _hit(16, "exit-partial", 'assert got.out.splitlines()[0].strip() == "a"'),
              _hit(18, "exit-partial", 'assert (worker.code, worker.out.strip()) == (0, "v1.5.0")')],
        id="exit-partial-strip-anywhere-in-the-checked-value"),
    pytest.param("""\
        from _exits import cli_exit, json_doc, typed


        def test_a():
            got = cli_exit(["status"])
            rows = got.err.strip().splitlines()
            assert rows == ["a"]
            doc = json_doc(got.err.strip())
            assert doc == {}
            text = str(got.out[:3])
            assert text == "run"
            ordered = sorted(got.out.splitlines()[1:])
            assert ordered == ["a"]
            lowered = got.out[:3].lower()
            assert lowered == "run"
            joined = got.out[:3] + got.err
            assert joined == "run"
            cells = [line.strip() for line in got.out.splitlines()]
            assert cells == ["a"]
            wrapped = typed(got.out[:3])
            assert wrapped == typed("run")
            head = got.out.splitlines()[0]
            assert "x" in head
            tail = got.err.splitlines()[-1]
            assert tail == "y"
            assert tail != "z"
            shown = [line.strip() if line else line for line in got.out.splitlines()]
            assert shown == ["a"]
            kept = [line.strip() for line in got.out.splitlines() if line]
            assert kept == ["a"]
        """, [_hit(6, "exit-partial", "rows = got.err.strip().splitlines()"),
              _hit(8, "exit-partial", "doc = json_doc(got.err.strip())"),
              _hit(10, "exit-partial", "text = str(got.out[:3])"),
              _hit(12, "exit-partial", "ordered = sorted(got.out.splitlines()[1:])"),
              _hit(14, "exit-partial", "lowered = got.out[:3].lower()"),
              _hit(16, "exit-partial", "joined = got.out[:3] + got.err"),
              _hit(18, "exit-partial", "cells = [line.strip() for line in got.out.splitlines()]"),
              _hit(20, "exit-partial", "wrapped = typed(got.out[:3])"),
              _hit(22, "exit-partial", "head = got.out.splitlines()[0]"), _hit(23, "exit-partial", 'assert "x" in head'),
              _hit(24, "exit-partial", "tail = got.err.splitlines()[-1]"),
              _hit(27, "exit-partial", "shown = [line.strip() if line else line for line in got.out.splitlines()]"),
              _hit(29, "exit-partial", "kept = [line.strip() for line in got.out.splitlines() if line]"),
              _hit(29, "exit-partial", "kept = [line.strip() for line in got.out.splitlines() if line]")],
        id="exit-partial-carried-through-assignments-is-reported-at-each-place-a-part-is-taken-once"),
    pytest.param("""\
        import re

        from _exits import cli_exit


        def test_a(tmp_path):
            got = cli_exit(["status"])
            pattern = re.compile(r"\\s+")
            assert "x" in got.out.lower()
            assert "y" in got.err.replace(str(tmp_path), "<tmp>")
            assert got.out.upper().startswith("X")
            assert "x" in got.out.casefold()
            assert "x" in got.out.swapcase()
            assert "X" in got.out.title()
            assert "X" in got.out.capitalize()
            assert " " in got.out.expandtabs()
            assert "x" in got.out.translate({})
            assert b"x" in got.out.encode()
            assert "x" in got.out.encode().decode()
            assert "z" in re.sub("a", "b", got.out)
            assert "z" in pattern.sub("", got.out)
            assert "0" in str(got.code)
            assert "'" in repr(got.err)
            assert "a" in "\\n".join(got.out.splitlines())
            assert got.out.split()[0] == "run"
            assert got.out.rsplit(" ", 1)[1] == "passed"
            assert got.out.partition(":")[2] == " passed"
            assert got.out.rpartition(":")[0] == "run r1"
            assert re.split(r"\\s+", got.out)[0] == "run"
            assert pattern.split(got.out)[0] == "run"
            assert sorted(got.out.splitlines())[0] == "a"
            assert list(got.out.splitlines())[0] == "a"
            assert tuple(got.out.splitlines())[-1] == "b"
            assert "a" in set(got.out.splitlines())
            assert "a" in frozenset(got.out.splitlines())
            assert list(reversed(got.out.splitlines()))[0] == "b"
            for number, line in enumerate(got.err.splitlines()):
                assert "x" in line
        """, [_hit(9, "exit-partial", 'assert "x" in got.out.lower()'),
              _hit(10, "exit-partial", 'assert "y" in got.err.replace(str(tmp_path), "<tmp>")'),
              _hit(11, "exit-partial", 'assert got.out.upper().startswith("X")'),
              _hit(12, "exit-partial", 'assert "x" in got.out.casefold()'),
              _hit(13, "exit-partial", 'assert "x" in got.out.swapcase()'),
              _hit(14, "exit-partial", 'assert "X" in got.out.title()'),
              _hit(15, "exit-partial", 'assert "X" in got.out.capitalize()'),
              _hit(16, "exit-partial", 'assert " " in got.out.expandtabs()'),
              _hit(17, "exit-partial", 'assert "x" in got.out.translate({})'),
              _hit(18, "exit-partial", 'assert b"x" in got.out.encode()'),
              _hit(19, "exit-partial", 'assert "x" in got.out.encode().decode()'),
              _hit(20, "exit-partial", 'assert "z" in re.sub("a", "b", got.out)'),
              _hit(21, "exit-partial", 'assert "z" in pattern.sub("", got.out)'),
              _hit(22, "exit-partial", 'assert "0" in str(got.code)'),
              _hit(23, "exit-partial", "assert \"'\" in repr(got.err)"),
              _hit(24, "exit-partial", 'assert "a" in "\\n".join(got.out.splitlines())'),
              _hit(25, "exit-partial", 'assert got.out.split()[0] == "run"'),
              _hit(26, "exit-partial", 'assert got.out.rsplit(" ", 1)[1] == "passed"'),
              _hit(27, "exit-partial", 'assert got.out.partition(":")[2] == " passed"'),
              _hit(28, "exit-partial", 'assert got.out.rpartition(":")[0] == "run r1"'),
              _hit(29, "exit-partial", 'assert re.split(r"\\s+", got.out)[0] == "run"'),
              _hit(30, "exit-partial", 'assert pattern.split(got.out)[0] == "run"'),
              _hit(31, "exit-partial", 'assert sorted(got.out.splitlines())[0] == "a"'),
              _hit(32, "exit-partial", 'assert list(got.out.splitlines())[0] == "a"'),
              _hit(33, "exit-partial", 'assert tuple(got.out.splitlines())[-1] == "b"'),
              _hit(34, "exit-partial", 'assert "a" in set(got.out.splitlines())'),
              _hit(35, "exit-partial", 'assert "a" in frozenset(got.out.splitlines())'),
              _hit(36, "exit-partial", 'assert list(reversed(got.out.splitlines()))[0] == "b"'),
              _hit(38, "exit-partial", 'assert "x" in line')],
        id="exit-partial-after-each-rewrite-and-split-of-the-exit"),
    pytest.param("""\
        import pytest

        from _deploy_exits import DeployRig, deploy_main
        from _exits import call_exit, cli_exit, lambda_exit, main_exit, novaact_worker_exit, process_exit


        def _status(run_id):
            return cli_exit(["status", run_id])


        @pytest.fixture
        def listed():
            return cli_exit(["list-runs"])


        def test_a(listed, handler, rig: DeployRig):
            code, out, err = _status("r1")
            assert "r1" in out
            assert "r2" in listed.out
            made = DeployRig(release="1.5.0")
            assert "deploy" in made.run(["deploy", "--diff"]).err
            assert "1.5.0" in rig.run(["--version"]).out
            assert "x" in main_exit(handler, ["x"]).out
            assert "boom" in call_exit(int, "x").err
            assert "ok" in lambda_exit(handler, {}, None).value
            assert process_exit(["true"]).code in (0, 1)
            assert "precheck" in novaact_worker_exit(stdin=b"").err
            assert "deploy" in deploy_main(["deploy"], release="1.5.0").out
        """, [_hit(18, "exit-partial", 'assert "r1" in out'), _hit(19, "exit-partial", 'assert "r2" in listed.out'),
              _hit(21, "exit-partial", 'assert "deploy" in made.run(["deploy", "--diff"]).err'),
              _hit(22, "exit-partial", 'assert "1.5.0" in rig.run(["--version"]).out'),
              _hit(23, "exit-partial", 'assert "x" in main_exit(handler, ["x"]).out'),
              _hit(24, "exit-partial", 'assert "boom" in call_exit(int, "x").err'),
              _hit(25, "exit-partial", 'assert "ok" in lambda_exit(handler, {}, None).value'),
              _hit(26, "exit-partial", 'assert process_exit(["true"]).code in (0, 1)'),
              _hit(27, "exit-partial", 'assert "precheck" in novaact_worker_exit(stdin=b"").err'),
              _hit(28, "exit-partial", 'assert "deploy" in deploy_main(["deploy"], release="1.5.0").out')],
        id="exit-partial-from-each-shared-entry-a-wrapper-a-fixture-and-an-annotated-rig"),
    pytest.param("""\
        import pytest

        from _exits import cli_exit


        def test_a():
            got = cli_exit(["status"])
            if "Traceback" in got.err:
                pytest.fail(got.err)
        """, [_hit(8, "exit-partial", 'if "Traceback" in got.err:')], id="exit-partial-in-an-if-that-fails-the-test"),
    pytest.param("""\
        import re

        from _exits import Exit, cli_exit, json_doc, parse_output
        from gherkai_cli import compose


        def test_a(tmp_path, store):
            got = cli_exit(["status", "--json"])
            assert got == Exit(0, '{"run_id": "r1"}\\n', "")
            assert (got.code, json_doc(got.out), got.err) == (0, {"run_id": "r1"}, "")
            assert json_doc(got.out).value == {"run_id": "r1"}
            assert got[2] == ""
            assert got.out.splitlines() == ['{"run_id": "r1"}']
            assert parse_output(re.sub("x", "", got.out)) == ['{"run_id": "r1"}']
            assert got.err.replace(str(tmp_path), "<tmp>") == ""
            assert sorted(got.out.splitlines()) == ['{"run_id": "r1"}']
            assert [line.replace(" ", "") if line.startswith(" ") else line for line in got.out.splitlines()] == []
            run_id = json_doc(got.out).value["run_id"]
            assert cli_exit(["status", run_id]) == Exit(0, "passed\\n", "")
            assert compose.events_db_path(tmp_path, run_id).exists()
            assert run_id in store
            assert got.out == f"run {run_id}: pending\\n"
            for run in json_doc(got.out).value["runs"]:
                assert cli_exit(["explain", run["id"]]) == Exit(0, "", "")
            assert [cli_exit(["explain", run["id"]]) for run in json_doc(got.out).value["runs"] if run["ok"]] == [Exit(0, "", "")]
            first = got.out.splitlines()[0]
            assert [cli_exit(["explain", first])] == [Exit(0, "", "")]
            text = "run r1 passed"
            assert "r1" in text
            shown = got.out
            if store:
                shown = "run r1"
            assert "r1" in shown
            picked = got.out if store else "run r1"
            assert "r1" in picked
        """, [], id="exit-partial-passes-whole-exits-rewrites-and-parts-given-as-inputs-or-expected-elements"),
    pytest.param("""\
        import contextlib

        from _exits import AwsRequest, aws_requests, file_ops, spawns


        def test_a(monkeypatch, tmp_path):
            requests = aws_requests(monkeypatch)
            assert len(requests) == 1
            assert requests[0] == AwsRequest("s3", "GetObject", {})
            assert requests[1:] == []
            assert AwsRequest("s3", "GetObject", {}) in requests
            assert [r.operation for r in requests] == ["GetObject"]
            assert [r for r in requests if r.service == "s3"] == []
            with file_ops(tmp_path) as ops:
                pass
            assert ops[-1].path == "a.json"
            assert {op.kind for op in ops} == {"open"}
            with spawns() as spawned:
                pass
            assert [s.args for s in spawned] == [["git"]]
            for spawn in spawned:
                assert spawn.via == "popen"
            with contextlib.ExitStack() as stack:
                opened = stack.enter_context(file_ops(tmp_path))
            assert opened.count(None) == 0
        """, [_hit(8, "exit-partial", "assert len(requests) == 1"),
              _hit(9, "exit-partial", 'assert requests[0] == AwsRequest("s3", "GetObject", {})'),
              _hit(10, "exit-partial", "assert requests[1:] == []"),
              _hit(11, "exit-partial", 'assert AwsRequest("s3", "GetObject", {}) in requests'),
              _hit(12, "exit-partial", 'assert [r.operation for r in requests] == ["GetObject"]'),
              _hit(13, "exit-partial", 'assert [r for r in requests if r.service == "s3"] == []'),
              _hit(16, "exit-partial", 'assert ops[-1].path == "a.json"'),
              _hit(16, "exit-partial", 'assert ops[-1].path == "a.json"'),
              _hit(17, "exit-partial", 'assert {op.kind for op in ops} == {"open"}'),
              _hit(20, "exit-partial", 'assert [s.args for s in spawned] == [["git"]]'),
              _hit(22, "exit-partial", 'assert spawn.via == "popen"'),
              _hit(25, "exit-partial", "assert opened.count(None) == 0")],
        id="exit-partial-of-the-recorded-requests-file-operations-and-spawns"),
    pytest.param("""\
        import contextlib

        from _exits import AwsRequest, FileOp, Spawn, aws_requests, file_ops, spawns


        def test_a(monkeypatch, tmp_path, check, calls):
            requests = aws_requests(monkeypatch)
            assert requests == [AwsRequest("s3", "GetObject", {})]
            assert list(requests) == []
            with file_ops(tmp_path) as ops, spawns() as spawned:
                pass
            assert (ops, spawned) == ([FileOp("open", "a.json", "O_RDONLY")], [Spawn("popen")])
            assert not spawned
            with contextlib.ExitStack() as stack:
                opened = stack.enter_context(file_ops(tmp_path))
            assert opened == []
            with spawns(refuse="不该起进程"):
                pass
            with spawns() as calls["spawned"]:
                pass
            assert calls["spawned"][0].args == ["git"]
            paths = [op.path for op in ops]
            assert check(ops[0], requests[1:]) == 1
            assert check(paths) == 1
        """, [], id="exit-partial-passes-whole-records-records-given-as-inputs-and-records-bound-to-other-targets"),
    pytest.param("""\
        from _exits import CallExit, Raised, call_exit, lambda_exit, outcome


        def test_a(handler, error):
            got = call_exit(int, "x")
            assert (got, got.value.error is error) == (CallExit(Raised(ValueError, "x"), "", ""), True)
            assert got.value.error.args == ("x",)
            assert Raised.of(got.value.error.__cause__) == Raised(OSError, "y")
            lam = lambda_exit(handler, {}, None)
            assert lam.value.error.response["Error"]["Code"] == "ThrottlingException"
            assert lam.logged[0].exc.error is error
            assert [record.exc.error for record in lam.logged] == [error]
            value, out, err = call_exit(int, "x")
            assert value.error.__cause__ is None
            assert lam[0].error.args == ()
            raised = outcome(int, "x")
            assert raised.error.args[0] == "x"
            assert outcome(int, "x").error.__cause__ is None
        """, [], id="exit-partial-passes-the-exception-a-raised-carries-and-what-is-taken-from-it"),
    pytest.param("""\
        from _exits import Raised, call_exit, lambda_exit


        def test_a(handler):
            got = call_exit(int, "x")
            assert got.value.message == "x"
            assert (got.value.error, got.out[:3]) == (None, "abc")
            lam = lambda_exit(handler, {}, None)
            assert lam.logged[0].exc == Raised(OSError, "y")
        """, [_hit(6, "exit-partial", 'assert got.value.message == "x"'),
              _hit(7, "exit-partial", 'assert (got.value.error, got.out[:3]) == (None, "abc")'),
              _hit(9, "exit-partial", 'assert lam.logged[0].exc == Raised(OSError, "y")'),
              _hit(9, "exit-partial", 'assert lam.logged[0].exc == Raised(OSError, "y")')],
        id="exit-partial-still-reports-the-other-parts-next-to-the-exception-a-raised-carries"),
    pytest.param("""\
        import pytest

        from gherkai_core import errors


        class _Boom(RuntimeError):
            pass


        def test_a(flag):
            with pytest.raises(ValueError):
                int("x")
            with pytest.raises(errors.WorkerExitError, match="worker"):
                pass
            with pytest.raises((SystemExit, KeyError)):
                pass
            with pytest.raises(_Boom):
                pass
            expected = KeyError if flag else LookupError
            with pytest.raises(expected):
                pass
            with pytest.raises(expected_exception=OSError):
                pass
        """, [_hit(11, "raises", "with pytest.raises(ValueError):"),
              _hit(13, "raises", 'with pytest.raises(errors.WorkerExitError, match="worker"):'),
              _hit(15, "raises", "with pytest.raises((SystemExit, KeyError)):"), _hit(17, "raises", "with pytest.raises(_Boom):"),
              _hit(20, "raises", "with pytest.raises(expected):"),
              _hit(22, "raises", "with pytest.raises(expected_exception=OSError):")], id="raises-exception-subclasses"),
    pytest.param("""\
        import pytest


        @pytest.mark.parametrize("error", [ValueError, pytest.param(OSError, id="os")])
        def test_a(error):
            with pytest.raises(error):
                raise error("x")
        """, [_hit(6, "raises", "with pytest.raises(error):")], id="raises-a-class-given-by-parametrize"),
    pytest.param("""\
        import pytest

        from _exits import Raised, outcome


        def test_a(error):
            with pytest.raises(SystemExit):
                pass
            with pytest.raises(KeyboardInterrupt):
                pass
            with pytest.raises(BaseException):
                pass
            with pytest.raises(pytest.fail.Exception):
                pass
            with pytest.raises(type(error)):
                pass
            with pytest.raises(expected_exception=SystemExit):
                pass
            assert outcome(int, "x") == Raised(ValueError, "invalid literal for int() with base 10: 'x'")
        """, [], id="raises-passes-classes-that-are-not-exception-subclasses-and-unknown-ones"),
    pytest.param("""\
        import json

        from _exits import cli_exit


        def test_a(tmp_path):
            got = cli_exit(["status", "--json"])
            assert json.loads(got.out) == {"run_id": "r1"}
            assert json.loads((tmp_path / "run_meta.json").read_text(encoding="utf-8")) == {}
            with open(tmp_path / "run_state.json", "rb") as state:
                assert json.load(state) == {}
            assert [json.loads(line) for line in got.err.splitlines()] == []
            assert json.loads((tmp_path / "jobs.json").read_bytes()) == {}
            with (tmp_path / "events.json").open("rb") as events:
                assert json.loads(events.read()) == {}
        """, [_hit(8, "json-loads", 'assert json.loads(got.out) == {"run_id": "r1"}'),
              _hit(9, "json-loads", 'assert json.loads((tmp_path / "run_meta.json").read_text(encoding="utf-8")) == {}'),
              _hit(9, "read-text", 'assert json.loads((tmp_path / "run_meta.json").read_text(encoding="utf-8")) == {}'),
              _hit(11, "json-loads", "assert json.load(state) == {}"),
              _hit(12, "json-loads", "assert [json.loads(line) for line in got.err.splitlines()] == []"),
              _hit(13, "json-loads", 'assert json.loads((tmp_path / "jobs.json").read_bytes()) == {}'),
              _hit(15, "json-loads", "assert json.loads(events.read()) == {}")], id="json-loads"),
    pytest.param("""\
        import json
        from pathlib import Path

        import _doc_rules
        from _doc_rules import REPO
        from _exits import cli_exit, json_doc

        FIXTURE = Path(__file__).resolve().parent / "fixtures" / "job-lines.json"


        def test_a(tmp_path, body):
            got = cli_exit(["status", "--json"])
            assert json_doc(got.out) == {"run_id": "r1"}
            assert json_doc((tmp_path / "run_meta.json").read_bytes().decode("utf-8"), end="") == {}
            assert json.loads(FIXTURE.read_text(encoding="utf-8")) == {"jobs": {}}
            assert json.loads(FIXTURE.read_bytes()) == {"jobs": {}}
            with open(FIXTURE, "rb") as fixture_file:
                assert json.load(fixture_file) == {"jobs": {}}
            with FIXTURE.open("rb") as same_file:
                assert json.load(same_file) == {"jobs": {}}
            assert json.loads((REPO / "package.json").read_text(encoding="utf-8")) == {}
            assert json.loads((_doc_rules.REPO / ".claude" / "settings.json").read_bytes()) == {}
            assert json.loads(body) == {}
        """, [], id="json-loads-passes-json-doc-files-in-the-repository-and-unknown-text"),
    pytest.param("""\
        import json

        from _exits import File, tree


        def _doc(entry: File):
            return json.loads(entry.data.decode("utf-8"))


        def test_a(tmp_path):
            assert json.loads(tree(tmp_path)["run_meta.json"].data) == {}
            assert json.loads(tree(tmp_path)["run_state.json"].data.decode("utf-8")) == {}
            snap = tree(tmp_path)
            assert json.loads(snap.get("jobs.json").data) == {}
            for name, entry in snap.items():
                assert json.loads(entry.data) == {}
            assert [json.loads(e.data) for e in tree(tmp_path).values()] == []
            assert json.loads((tmp_path / "events.json").read_bytes().decode("utf-8")) == {}
        """, [_hit(7, "json-loads", 'return json.loads(entry.data.decode("utf-8"))', "_doc"),
              _hit(11, "json-loads", 'assert json.loads(tree(tmp_path)["run_meta.json"].data) == {}'),
              _hit(12, "json-loads", 'assert json.loads(tree(tmp_path)["run_state.json"].data.decode("utf-8")) == {}'),
              _hit(14, "json-loads", 'assert json.loads(snap.get("jobs.json").data) == {}'),
              _hit(16, "json-loads", "assert json.loads(entry.data) == {}"),
              _hit(17, "json-loads", "assert [json.loads(e.data) for e in tree(tmp_path).values()] == []"),
              _hit(18, "json-loads", 'assert json.loads((tmp_path / "events.json").read_bytes().decode("utf-8")) == {}')],
        id="json-loads-of-snapshot-entries-and-decoded-bytes"),
    pytest.param("""\
        import json
        from pathlib import Path

        from _exits import Dir, File, json_doc, tree

        FIXTURES = Path(__file__).resolve().parent / "fixtures"


        def test_a(tmp_path, entry):
            assert json_doc(tree(tmp_path)["run_meta.json"].data.decode("utf-8"), end="") == {}
            assert tree(tmp_path) == {".": Dir(), "a.json": File(b"{}")}
            assert tree(tmp_path).get("a.json") == File(b"{}")
            assert list(tree(tmp_path).values()) == [Dir(), File(b"{}")]
            assert json.loads(tree(FIXTURES)["job-lines.json"].data) == {}
            for name, item in tree(tmp_path).items():
                assert json.loads(name) == {}
            assert json.loads(entry.data) == {}
        """, [], id="json-loads-passes-json-doc-whole-snapshots-snapshots-in-the-repository-and-paths"),
    pytest.param("""\
        import json

        from _exits import cli_exit


        def test_a():
            got = cli_exit(["status", "--json"])
            assert json.loads(got.err) == {} and "x" in got.out
        """, [_hit(8, "exit-partial", 'assert json.loads(got.err) == {} and "x" in got.out'),
              _hit(8, "json-loads", 'assert json.loads(got.err) == {} and "x" in got.out')],
        id="hits-on-one-line-in-the-order-of-the-rules"),
    pytest.param("""\
        import io
        from pathlib import Path


        def test_a(tmp_path):
            path = tmp_path / "run_meta.json"
            assert path.read_text(encoding="utf-8") == "{}"
            with open(path) as f:
                assert f.read() == "{}"
            with open(path, "r", encoding="utf-8") as f:
                pass
            with path.open(encoding="utf-8") as f:
                pass
            with io.open(path, mode="rt") as f:
                pass
            with open(path, "r+") as f:
                pass
            with open(path, "w+") as f:
                pass
            with path.open(errors="strict") as f:
                pass
            with path.open(newline="") as f:
                pass
            with (tmp_path / "a.json").open() as f:
                pass
            with Path(path).open() as f:
                pass
        """, [_hit(7, "read-text", 'assert path.read_text(encoding="utf-8") == "{}"'),
              _hit(8, "read-text", "with open(path) as f:"),
              _hit(10, "read-text", 'with open(path, "r", encoding="utf-8") as f:'),
              _hit(12, "read-text", 'with path.open(encoding="utf-8") as f:'),
              _hit(14, "read-text", 'with io.open(path, mode="rt") as f:'),
              _hit(16, "read-text", 'with open(path, "r+") as f:'),
              _hit(18, "read-text", 'with open(path, "w+") as f:'),
              _hit(20, "read-text", 'with path.open(errors="strict") as f:'),
              _hit(22, "read-text", 'with path.open(newline="") as f:'),
              _hit(24, "read-text", 'with (tmp_path / "a.json").open() as f:'),
              _hit(26, "read-text", "with Path(path).open() as f:")], id="read-text"),
    pytest.param("""\
        import os
        import zipfile
        from pathlib import Path

        import _doc_rules
        from _doc_rules import PRESENTATIONS, RELEASE_FOOTER, SKILL_ROOT
        from _exits import tree

        REPO = Path(__file__).resolve().parents[2]


        def test_a(tmp_path):
            path = tmp_path / "run_meta.json"
            assert path.read_bytes().decode("utf-8") == "{}"
            assert tree(tmp_path)["run_meta.json"].data.decode("utf-8") == "{}"
            with open(path, "rb") as f:
                pass
            with open(path, "w", encoding="utf-8") as f:
                f.write("{}")
            with open(path, "a") as f:
                pass
            with path.open() as f:
                pass
            with (tmp_path / "a.json").open("rb") as f:
                pass
            os.close(os.open(path, os.O_RDONLY))
            assert (REPO / "docs" / "README.md").read_text(encoding="utf-8") != ""
            with open(REPO / "CHANGELOG.md", encoding="utf-8") as f:
                pass
            assert (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8") != ""
            assert (PRESENTATIONS / "README.md").read_text(encoding="utf-8") != ""
            assert RELEASE_FOOTER.read_text(encoding="utf-8") != ""
            assert (_doc_rules.REPO / "README.md").read_text(encoding="utf-8") != ""
            with zipfile.ZipFile(tmp_path / "a.zip") as archive, archive.open("a.txt") as member:
                pass
        """, [], id="read-text-passes-bytes-writes-and-files-in-the-repository"),
    pytest.param("""\
        import pytest

        from _exits import Exit
        from gherkai_core.model import Target


        @pytest.mark.parametrize("expected", [Target("phone")])
        def test_a(got, expected):
            assert got == Target("phone", "app")
            assert got == [Target(device="phone")]
            assert got == Exit(0, f"{Target('phone')}\\n", "")
            wanted = Target(ui_kind="web")
            assert got == wanted
            assert got == expected
        """, [_hit(7, "expected-dataclass", '@pytest.mark.parametrize("expected", [Target("phone")])'),
              _hit(9, "expected-dataclass", 'assert got == Target("phone", "app")'),
              _hit(10, "expected-dataclass", 'assert got == [Target(device="phone")]'),
              _hit(11, "expected-dataclass", "assert got == Exit(0, f\"{Target('phone')}\\n\", \"\")"),
              _hit(12, "expected-dataclass", 'wanted = Target(ui_kind="web")')], id="expected-dataclass"),
    pytest.param("""\
        from gherkai_core.model import Target


        def place(target):
            return target


        def test_a(got, extra):
            assert got == Target(device="phone", ui_kind="app", app=None)
            assert got == place(Target("phone"))
            assert got == Target(**extra)
        """, [], id="expected-dataclass-passes-every-field-by-keyword-and-the-arguments-of-the-call-under-test"),
    pytest.param("""\
        from _exits import typed
        from gherkai_core.model import EVIDENCE_REF_KIND as KIND
        from gherkai_core.model import MAX_ID_BYTES as N
        from gherkai_core.model import TARGET_DEVICES as DEVICES
        from gherkai_core.model import VALID_TARGETS as PAIRS


        def test_a(got):
            assert got == str(N)
            assert got == repr(N)
            assert got == bytes(N)
            assert got == int(N)
            assert got == float(N)
            assert got == bool(N)
            assert got == tuple(DEVICES)
            assert got == list(DEVICES)
            assert got == set(DEVICES)
            assert got == frozenset(DEVICES)
            assert got == sorted(DEVICES)
            assert got == dict(PAIRS)
            assert typed(got) == typed(N)
            assert got == "{}".format(KIND)
            assert got == ",".join(DEVICES)
            assert got == "x".replace("x", KIND)
            assert got == KIND.strip()
            assert got == KIND.rstrip()
            assert got == KIND.lstrip()
            assert got == KIND.encode()
            assert got == KIND.encode().decode()
            assert got == KIND.upper()
            assert got == KIND.lower()
        """, [_hit(line, "expected-constant", text) for line, text in enumerate([
            "assert got == str(N)", "assert got == repr(N)", "assert got == bytes(N)", "assert got == int(N)",
            "assert got == float(N)", "assert got == bool(N)", "assert got == tuple(DEVICES)", "assert got == list(DEVICES)",
            "assert got == set(DEVICES)", "assert got == frozenset(DEVICES)", "assert got == sorted(DEVICES)",
            "assert got == dict(PAIRS)", "assert typed(got) == typed(N)", 'assert got == "{}".format(KIND)',
            'assert got == ",".join(DEVICES)', 'assert got == "x".replace("x", KIND)', "assert got == KIND.strip()",
            "assert got == KIND.rstrip()", "assert got == KIND.lstrip()", "assert got == KIND.encode()",
            "assert got == KIND.encode().decode()", "assert got == KIND.upper()", "assert got == KIND.lower()"], 9)],
        id="expected-constant-through-each-wrapper-of-the-expected-side"),
    pytest.param("""\
        from _exits import AwsRequest as aws_request
        from _exits import CallExit as call_exit_of
        from _exits import Dir as dir_entry
        from _exits import Exit as exit_of
        from _exits import File as file_entry
        from _exits import FileOp as file_op
        from _exits import LambdaExit as lambda_exit_of
        from _exits import Link as link_entry
        from _exits import Logged as logged
        from _exits import Other as other_entry
        from _exits import Raised as raised
        from _exits import Spawn as spawn
        from _exits import Table as table
        from _exits import Tree as tree_of
        from _exits import WorkerExit as worker_exit_of
        from _exits import matching as by_rule
        from _exits import matching_text as by_pattern
        from gherkai_core.model import MAX_ID_BYTES as N
        from gherkai_core.model import Target


        def test_a(got):
            assert got == exit_of(N, "", "")
            assert got == raised(ValueError, f"上限是 {N} 字节")
            assert got == call_exit_of(N, "", "")
            assert got == logged("ERROR", f"{N}", None)
            assert got == lambda_exit_of(N, [], [], [])
            assert got == worker_exit_of(N, "", "")
            assert got == aws_request("ssm", "GetParameter", {"Name": N})
            assert got == file_op("open", "a.json", str(N))
            assert got == spawn("popen", None, [str(N)])
            assert got == {"a.json": file_entry(bytes(N))}
            assert got == {".": dir_entry(N)}
            assert got == {"link": link_entry(str(N))}
            assert got == {"fifo": other_entry("fifo", N)}
            assert got == table([str(N)], [])
            assert got == tree_of([(0, str(N))])
            assert got == by_rule(f"不超过 {N}", lambda value: value <= 255)
            assert got == by_pattern(f"上限是 {N} 字节")
            assert got == raised.of(ValueError(N))
            assert got == {"a.json": file_entry(Target("phone"))}
        """, [*(_hit(line, "expected-constant", text) for line, text in enumerate([
            'assert got == exit_of(N, "", "")', 'assert got == raised(ValueError, f"上限是 {N} 字节")',
            'assert got == call_exit_of(N, "", "")', 'assert got == logged("ERROR", f"{N}", None)',
            "assert got == lambda_exit_of(N, [], [], [])", 'assert got == worker_exit_of(N, "", "")',
            'assert got == aws_request("ssm", "GetParameter", {"Name": N})', 'assert got == file_op("open", "a.json", str(N))',
            'assert got == spawn("popen", None, [str(N)])', 'assert got == {"a.json": file_entry(bytes(N))}',
            'assert got == {".": dir_entry(N)}', 'assert got == {"link": link_entry(str(N))}',
            'assert got == {"fifo": other_entry("fifo", N)}', "assert got == table([str(N)], [])",
            "assert got == tree_of([(0, str(N))])", 'assert got == by_rule(f"不超过 {N}", lambda value: value <= 255)',
            'assert got == by_pattern(f"上限是 {N} 字节")', "assert got == raised.of(ValueError(N))"], 23)),
            _hit(41, "expected-dataclass", 'assert got == {"a.json": file_entry(Target("phone"))}')],
        id="expected-constants-and-dataclasses-inside-each-shared-helper-type-and-matcher-under-any-import-name"),
    pytest.param("""\
        class _Fake:
            def read(self, path):
                return path.read_text()


        def test_a(tmp_path):
            def helper():
                return (tmp_path / "x").read_text()

            assert helper() == ""
        """, [_hit(3, "read-text", "return path.read_text()", "_Fake"),
              _hit(8, "read-text", 'return (tmp_path / "x").read_text()')],
        id="scope-is-the-top-level-class-or-function"),
    pytest.param("""\
        import pytest

        from gherkai_cli import __main__ as m


        def _run(argv):
            return m.main(argv)


        def _twice(argv):
            _run(argv)
            return _run(argv)


        class _Rig:
            def __init__(self, capsys):
                self.capsys = capsys

            def go(self, argv):
                return m.main(argv)

            def again(self, argv):
                return self.go(argv)


        class _Starts:
            def __init__(self):
                m.main(["status"])


        @pytest.fixture
        def ran(capsys):
            m.main(["status"])
            return capsys.readouterr()


        @pytest.fixture
        def ran_twice(ran):
            return ran


        def test_a(capsys):
            assert _run(["status"]) == 0
            _twice(["plan"])
            rig = _Rig(capsys)
            rig.go(["run"])
            _Rig(capsys).again(["run"])
            _Rig.go(rig, ["run"])
            _Starts()


        def test_b(ran, ran_twice):
            pass
        """, [_hit(7, "entry-main", "return m.main(argv)", "_run"), _hit(11, "entry-wrapped", "_run(argv)", "_twice"),
              _hit(12, "entry-wrapped", "return _run(argv)", "_twice"), _hit(20, "entry-main", "return m.main(argv)", "_Rig"),
              _hit(23, "entry-wrapped", "return self.go(argv)", "_Rig"),
              _hit(28, "entry-main", 'm.main(["status"])', "_Starts"), _hit(33, "entry-main", 'm.main(["status"])', "ran"),
              _hit(34, "entry-readouterr", "return capsys.readouterr()", "ran"),
              _hit(38, "entry-wrapped", "def ran_twice(ran):", "ran_twice"),
              _hit(43, "entry-wrapped", 'assert _run(["status"]) == 0'), _hit(44, "entry-wrapped", '_twice(["plan"])'),
              _hit(46, "entry-wrapped", 'rig.go(["run"])'), _hit(47, "entry-wrapped", '_Rig(capsys).again(["run"])'),
              _hit(48, "entry-wrapped", '_Rig.go(rig, ["run"])'), _hit(49, "entry-wrapped", "_Starts()"),
              _hit(52, "entry-wrapped", "def test_b(ran, ran_twice):", "test_b"),
              _hit(52, "entry-wrapped", "def test_b(ran, ran_twice):", "test_b")],
        id="entry-wrapped-at-each-call-of-a-local-function-method-constructor-and-fixture-that-takes-an-old-entry"),
    pytest.param("""\
        import pytest

        import reconciler
        from _exits import Exit, LambdaExit, cli_exit, lambda_exit, outcome
        from gherkai_cli import __main__ as m


        def _plain(argv):
            return list(argv)


        def _given():
            return reconciler.handler({}, None)


        def _passed_on(argv):
            return m.main(argv)


        @pytest.fixture
        def ran():
            return m.main(["status"])


        def _helper(ran):
            return ran


        @pytest.mark.parametrize("ran", ["x"])
        def test_a(ran):
            def inner():
                return m.main([])

            inner()
            assert _plain(["a"]) == ["a"]
            assert lambda_exit(_given) == LambdaExit({}, "", "", [])
            assert outcome(_passed_on, ["status"]) == 0
            assert cli_exit(["status"]) == Exit(0, "", "")
            assert _helper("x") == "x"
        """, [_hit(17, "entry-main", "return m.main(argv)", "_passed_on"), _hit(22, "entry-main", 'return m.main(["status"])', "ran"),
              _hit(32, "entry-main", "return m.main([])")],
        id="entry-wrapped-passes-plain-functions-entries-given-to-shared-helpers-nested-functions-and-parametrized-names"),
    pytest.param("""\
        import subprocess

        import reconciler
        from gherkai_cli import __main__ as m
        from gherkai_worker_novaact import run_scope as rs


        def _nested(capsys):
            def read():
                return capsys.readouterr()

            return read()


        def _in_a_lambda(capfd):
            return (lambda: capfd.readouterr())()


        def _worker(argv):
            return rs.main(argv)


        def _handler():
            return reconciler.handler({}, None)


        def _run(argv):
            return subprocess.run(argv, capture_output=True)


        def _started(argv):
            return subprocess.Popen(argv, stdout=subprocess.PIPE)


        class _Base:
            def go(self):
                return m.main([])


        class _Child(_Base):
            pass


        def _drive(rig: _Base):
            return rig.go()


        def test_a(capsys, capfd, rig: _Child):
            _nested(capsys)
            _in_a_lambda(capfd)
            _worker([])
            _handler()
            _run(["true"])
            _started(["true"])
            _Child().go()
            rig.go()
            _drive(_Base())
        """, [_hit(10, "entry-readouterr", "return capsys.readouterr()", "_nested"),
              _hit(16, "entry-readouterr", "return (lambda: capfd.readouterr())()", "_in_a_lambda"),
              _hit(20, "entry-worker-main", "return rs.main(argv)", "_worker"),
              _hit(24, "entry-lambda", "return reconciler.handler({}, None)", "_handler"),
              _hit(28, "entry-subprocess", "return subprocess.run(argv, capture_output=True)", "_run"),
              _hit(32, "entry-popen", "return subprocess.Popen(argv, stdout=subprocess.PIPE)", "_started"),
              _hit(37, "entry-main", "return m.main([])", "_Base"), _hit(45, "entry-wrapped", "return rig.go()", "_drive"),
              _hit(49, "entry-wrapped", "_nested(capsys)"), _hit(50, "entry-wrapped", "_in_a_lambda(capfd)"),
              _hit(51, "entry-wrapped", "_worker([])"), _hit(52, "entry-wrapped", "_handler()"),
              _hit(53, "entry-wrapped", '_run(["true"])'), _hit(54, "entry-wrapped", '_started(["true"])'),
              _hit(55, "entry-wrapped", "_Child().go()"), _hit(56, "entry-wrapped", "rig.go()"),
              _hit(57, "entry-wrapped", "_drive(_Base())")],
        id="entry-wrapped-by-each-entry-rule-in-nested-functions-lambdas-base-classes-and-annotated-parameters"),
    pytest.param("""\
        import subprocess


        def _nested():
            def read():
                return []

            return read()


        def _run(argv):
            return subprocess.run(argv)


        def _fed(argv):
            return subprocess.Popen(argv, stdin=subprocess.PIPE)


        class _Base:
            def go(self):
                return []


        class _Child(_Base):
            pass


        def _drive(rig: _Base):
            return rig.go()


        def test_a(rig: _Child):
            _nested()
            _run(["true"])
            _fed(["cat"])
            _Child().go()
            rig.go()
            _drive(_Base())
        """, [], id="entry-wrapped-passes-the-same-shapes-without-an-old-entry"),
    pytest.param("""\
        import json

        from _exits import cli_exit, json_doc


        def _status(run_id):
            got = cli_exit(["status", run_id])
            return got.code, got.out, got.err


        def _runs():
            return json_doc(cli_exit(["list-runs", "--json"]).out).value["runs"]


        def _fields():
            got = cli_exit(["status"])
            return {"code": got.code, "out": got.out}


        def _lines():
            got = cli_exit(["status"])
            return [got.out.strip(), got.err]


        def _again():
            return _status("r2")


        class _Runner:
            def status(self):
                return cli_exit(["status"])

            def text(self):
                return self.status().out


        def test_a():
            code, out, err = _status("r1")
            assert "r1" in out
            assert _status("r1")[2].startswith("run")
            assert _runs() == [{"run_id": "r1"}]
            assert "x" in _fields()["out"]
            assert _fields().get("out").count("x") == 1
            first, second = _lines()
            assert first == "x"
            assert "y" in second
            assert _again()[1].endswith("\\n")
            assert json.loads(_status("r1")[1]) == {}
            assert "x" in _Runner().text()
        """, [_hit(39, "exit-partial", 'assert "r1" in out'),
              _hit(40, "exit-partial", 'assert _status("r1")[2].startswith("run")'),
              _hit(41, "exit-partial", 'assert _runs() == [{"run_id": "r1"}]'),
              _hit(42, "exit-partial", 'assert "x" in _fields()["out"]'),
              _hit(43, "exit-partial", 'assert _fields().get("out").count("x") == 1'),
              _hit(44, "exit-partial", "first, second = _lines()"), _hit(46, "exit-partial", 'assert "y" in second'),
              _hit(47, "exit-partial", 'assert _again()[1].endswith("\\n")'),
              _hit(48, "json-loads", 'assert json.loads(_status("r1")[1]) == {}'),
              _hit(49, "exit-partial", 'assert "x" in _Runner().text()')],
        id="exit-partial-through-the-returns-of-local-functions-and-methods-tuples-lists-and-dicts"),
    pytest.param("""\
        from _exits import Exit, cli_exit


        def _mixed(flag):
            got = cli_exit(["status"])
            if flag:
                return got.out
            return "fixed"


        def _whole():
            return cli_exit(["status"])


        def _status():
            got = cli_exit(["status"])
            return got.code, got.out, got.err


        def _inputs():
            return ["status", "--json"]


        def test_a():
            assert "x" in _mixed(True)
            assert _whole() == Exit(0, "", "")
            assert _status() == (0, "", "")
            code, out, err = _status()
            assert (code, out, err) == (0, "", "")
            assert "--json" in _inputs()
        """, [], id="exit-partial-passes-whole-returns-and-returns-of-mixed-sources"),
    pytest.param("""\
        from _exits import cli_exit


        def _assert_ok(got):
            assert "ok" in got.out


        def _assert_first_line(line):
            assert line == "run r1"


        def _assert_keyword(*, text):
            assert text.startswith("run")


        def test_a():
            _assert_ok(cli_exit(["status"]))
            got = cli_exit(["status"])
            _assert_ok(got)
            _assert_first_line(got.out.splitlines()[0])
            _assert_keyword(text=got.err)


        def test_b():
            _assert_first_line(cli_exit(["status"]).err.splitlines()[0])
        """, [_hit(5, "exit-partial", 'assert "ok" in got.out', "_assert_ok"),
              _hit(13, "exit-partial", 'assert text.startswith("run")', "_assert_keyword"),
              _hit(20, "exit-partial", "_assert_first_line(got.out.splitlines()[0])"),
              _hit(25, "exit-partial", '_assert_first_line(cli_exit(["status"]).err.splitlines()[0])', "test_b")],
        id="exit-partial-in-a-local-function-on-the-exit-or-part-every-call-gives-it"),
    pytest.param("""\
        from _exits import cli_exit


        def _check(text):
            assert "ok" in text


        def _given_as_value(got):
            assert "ok" in got.out


        def _with_default(got=None):
            assert "ok" in got.out


        def _splat(got):
            assert "ok" in got.out


        def test_a(handler):
            _check(cli_exit(["status"]).out)
            _check("ok fine")
            handler(_given_as_value)
            _given_as_value(cli_exit(["status"]))
            _with_default()
            _with_default(cli_exit(["status"]))
            args = [cli_exit(["status"])]
            _splat(*args)
        """, [], id="exit-partial-passes-parameters-of-mixed-sources-defaults-splats-and-functions-given-as-values"),
    pytest.param("""\
        from _exits import call_exit, cli_exit, json_doc


        def _check(text):
            assert "ok" in text


        def _key(doc):
            assert doc["k"] == 1


        def _streams(got):
            assert "ok" in got.out


        def _value(doc):
            assert doc.value == {"k": 1}


        def _kept(text):
            return [line for line in text.splitlines() if line]


        def _either(flag):
            got = cli_exit(["status"])
            if flag:
                return got.out
            return got.err


        def test_a():
            got = cli_exit(["status"])
            _check(got.out)
            _check(got.err)
            _key(json_doc(got.out))
            _key(json_doc(got.out)["inner"])
            _streams(got)
            _streams(call_exit(print, "x"))
            _value(json_doc(got.out))
            _value(json_doc(got.err)["inner"])
            assert _kept(got.out) == ["a"]
            assert _kept(got.err) == ["b"]
            assert "x" in _either(True)
            shown = got.out
            shown = got.err
            assert shown.startswith("x")
        """, [_hit(5, "exit-partial", 'assert "ok" in text', "_check"), _hit(9, "exit-partial", 'assert doc["k"] == 1', "_key"),
              _hit(13, "exit-partial", 'assert "ok" in got.out', "_streams"),
              _hit(36, "exit-partial", '_key(json_doc(got.out)["inner"])'),
              _hit(40, "exit-partial", '_value(json_doc(got.err)["inner"])'),
              _hit(41, "exit-partial", 'assert _kept(got.out) == ["a"]'), _hit(42, "exit-partial", 'assert _kept(got.err) == ["b"]'),
              _hit(43, "exit-partial", 'assert "x" in _either(True)'), _hit(46, "exit-partial", 'assert shown.startswith("x")')],
        id="exit-partial-through-names-parameters-and-returns-given-exits-of-different-kinds-and-fields"),
    pytest.param("""\
        from _exits import call_exit, cli_exit, json_doc


        def _check(text):
            assert text == "ok"


        def _key(doc):
            assert doc == {"k": 1}


        def _streams(got):
            assert (got.out, got.err) == ("", "")


        def _either(flag):
            got = cli_exit(["status"])
            if flag:
                return got.out
            return got.err


        def test_a():
            got = cli_exit(["status"])
            _check(got.out)
            _check(got.err)
            _key(json_doc(got.out))
            _key(json_doc(got.err))
            _streams(got)
            _streams(call_exit(print, "x"))
            assert _either(True) == "x"
        """, [], id="exit-partial-passes-whole-exits-of-different-kinds-and-fields"),
    pytest.param("""\
        from _exits import cli_exit, tree


        def _kept(text):
            return [line for line in text.splitlines() if line]


        def test_a(tmp_path):
            got = cli_exit(["status"])
            [line] = got.err.splitlines()
            assert line.startswith("x")
            [only] = _kept(got.out)
            assert only == "a"
            (first,) = got.out.splitlines()
            assert "y" in first
            head, _, rest = got.out.partition("\\n")
            assert rest.endswith("z")
            picked = next(line for line in got.out.splitlines() if line)
            assert picked == "q"
            assert next(iter(got.err.splitlines())) == "w"
            [entry] = tree(tmp_path).values()
            assert entry.data.startswith(b"x")
        """, [_hit(11, "exit-partial", 'assert line.startswith("x")'), _hit(12, "exit-partial", "[only] = _kept(got.out)"),
              _hit(15, "exit-partial", 'assert "y" in first'), _hit(17, "exit-partial", 'assert rest.endswith("z")'),
              _hit(18, "exit-partial", "picked = next(line for line in got.out.splitlines() if line)"),
              _hit(18, "exit-partial", "picked = next(line for line in got.out.splitlines() if line)"),
              _hit(20, "exit-partial", 'assert next(iter(got.err.splitlines())) == "w"'),
              _hit(22, "exit-partial", 'assert entry.data.startswith(b"x")')],
        id="exit-partial-of-the-items-unpacked-from-an-exit-and-the-first-item-taken-with-next"),
    pytest.param("""\
        from _exits import File, cli_exit, tree


        def test_a(tmp_path):
            got = cli_exit(["status"])
            [line] = got.err.splitlines()
            assert line == "x"
            head, _, rest = got.out.partition("\\n")
            assert (head, rest) == ("a", "b\\n")
            [entry] = tree(tmp_path).values()
            assert entry == File(b"x")
        """, [], id="exit-partial-passes-the-items-unpacked-from-an-exit-compared-whole"),
    pytest.param("""\
        import pytest

        from _exits import cli_exit


        @pytest.fixture
        def first_line():
            return cli_exit(["status"]).out.splitlines()[0]


        @pytest.fixture
        def whole():
            return cli_exit(["status"]).out


        def test_a(first_line, whole):
            assert first_line == "run r1"
            assert whole == "run r1\\n"


        def test_b(first_line):
            assert first_line == "run r2"
        """, [_hit(16, "exit-partial", "def test_a(first_line, whole):"), _hit(21, "exit-partial", "def test_b(first_line):", "test_b")],
        id="exit-partial-of-a-part-a-fixture-gives-at-each-function-that-takes-it"),
    pytest.param("""\
        from _exits import File, json_doc, json_lines, tree


        def _assert_logged(entry: File):
            assert entry.data.endswith(b"\\n")


        def test_a(tmp_path):
            path = tmp_path / "run_meta.json"
            assert json_doc(path.read_bytes().decode("utf-8"), end="").value["run_id"] == "r1"
            assert "r1" in path.read_bytes().decode("utf-8")
            assert tree(tmp_path)["a.log"].data.decode("utf-8").splitlines()[0] == "x"
            assert b"x" in tree(tmp_path)["a.log"].data
            with open(path, "rb") as f:
                assert f.read().startswith(b"{")
            assert len(json_lines((tmp_path / "events.jsonl").read_bytes().decode("utf-8"))) == 2
            text = (tmp_path / "out.txt").read_bytes().decode("utf-8")
            assert text.strip() == "x"
        """, [_hit(5, "exit-partial", 'assert entry.data.endswith(b"\\n")', "_assert_logged"),
              _hit(10, "exit-partial", 'assert json_doc(path.read_bytes().decode("utf-8"), end="").value["run_id"] == "r1"'),
              _hit(11, "exit-partial", 'assert "r1" in path.read_bytes().decode("utf-8")'),
              _hit(12, "exit-partial", 'assert tree(tmp_path)["a.log"].data.decode("utf-8").splitlines()[0] == "x"'),
              _hit(13, "exit-partial", 'assert b"x" in tree(tmp_path)["a.log"].data'),
              _hit(15, "exit-partial", 'assert f.read().startswith(b"{")'),
              _hit(16, "exit-partial", 'assert len(json_lines((tmp_path / "events.jsonl").read_bytes().decode("utf-8"))) == 2'),
              _hit(18, "exit-partial", 'assert text.strip() == "x"')],
        id="exit-partial-of-file-contents-read-back"),
    pytest.param("""\
        import json
        from pathlib import Path

        from _exits import File, json_doc, tree

        FIXTURE = Path(__file__).resolve().parent / "fixtures" / "a.json"


        def test_a(tmp_path):
            path = tmp_path / "run_meta.json"
            assert path.read_bytes().decode("utf-8") == "{}"
            assert json_doc(path.read_bytes().decode("utf-8"), end="") == {}
            assert tree(tmp_path)["a.log"] == File(b"x")
            assert "x" in FIXTURE.read_bytes().decode("utf-8")
            assert json_doc(FIXTURE.read_bytes().decode("utf-8"), end="").value["a"] == 1
            doc = json_doc(path.read_bytes().decode("utf-8"), end="").value
            doc["run_id"] = "r2"
            path.write_bytes(json.dumps(doc).encode("utf-8"))
        """, [], id="exit-partial-passes-whole-file-contents-files-in-the-repository-and-contents-read-to-change-them"),
    pytest.param("""\
        from _exits import cli_exit, parse_output, parse_table, parse_tree, written_so_far


        def test_a():
            got = cli_exit(["list-engines"])
            assert parse_output(got.out)[1] == "x"
            assert parse_table(got.out).rows[0] == ["a"]
            assert len(parse_tree(got.err).nodes) == 1
            out, err = written_so_far()
            assert "x" in out
            assert written_so_far()[1].startswith("run")
        """, [_hit(6, "exit-partial", 'assert parse_output(got.out)[1] == "x"'),
              _hit(7, "exit-partial", 'assert parse_table(got.out).rows[0] == ["a"]'),
              _hit(7, "exit-partial", 'assert parse_table(got.out).rows[0] == ["a"]'),
              _hit(8, "exit-partial", "assert len(parse_tree(got.err).nodes) == 1"),
              _hit(8, "exit-partial", "assert len(parse_tree(got.err).nodes) == 1"),
              _hit(10, "exit-partial", 'assert "x" in out'),
              _hit(11, "exit-partial", 'assert written_so_far()[1].startswith("run")')],
        id="exit-partial-of-parsed-output-and-the-streams-written-so-far"),
    pytest.param("""\
        from _exits import Table, Tree, cli_exit, parse_output, parse_table, parse_tree, written_so_far


        def test_a(calls):
            got = cli_exit(["list-engines"])
            assert parse_output(got.out) == ["x"]
            assert parse_table(got.out) == Table(["a"], [])
            assert parse_tree(got.err) == Tree([(0, "a")])
            assert written_so_far() == ("", "")
            calls.append(("schedule", *written_so_far()))
            assert parse_output("a\\n")[0] == "a"
        """, [], id="exit-partial-passes-whole-parsed-output-and-streams-given-as-inputs"),
    pytest.param("""\
        class _Any:
            def __eq__(self, other):
                return True


        class _Never:
            def __ne__(self, other):
                return True


        class _Borrowed:
            __eq__ = _Any.__eq__


        class _Annotated:
            __ne__: object = _Never.__ne__


        def test_a():
            class _Local:
                async def __eq__(self, other):
                    return True

            assert _Local() == 1
        """, [_hit(1, "eq-class", "class _Any:", "_Any"), _hit(6, "eq-class", "class _Never:", "_Never"),
              _hit(11, "eq-class", "class _Borrowed:", "_Borrowed"), _hit(15, "eq-class", "class _Annotated:", "_Annotated"),
              _hit(20, "eq-class", "class _Local:")], id="eq-class"),
    pytest.param("""\
        from dataclasses import dataclass
        from typing import NamedTuple


        @dataclass
        class _Row:
            a: int


        class _Pair(NamedTuple):
            a: int


        class _Hashed:
            def __hash__(self):
                return 0

            def same(self, other):
                return self.__eq__(other)


        class _Declared:
            __eq__: object
        """, [], id="eq-class-passes-generated-comparisons-other-methods-and-declarations"),
    pytest.param("""\
        import inspect
        from pathlib import Path

        import pytest

        from gherkai_cli import __main__ as m
        from gherkai_cli import compose


        def _sources():
            return sorted(Path(m.__file__).parent.glob("*.py"))


        @pytest.mark.parametrize("source", _sources())
        def test_a(source):
            repo = Path(m.__file__).resolve().parents[2]
            sources = [*sorted((repo / "cli" / "gherkai_cli").rglob("*.py")), repo / "deploy_aws" / "gherkai_deploy_aws" / "cli.py"]
            for one in sources:
                assert "x" in one.read_text(encoding="utf-8")
            assert "x" in Path(inspect.getsourcefile(compose)).read_text(encoding="utf-8")
            assert "x" in Path(inspect.getfile(m.compose)).read_text(encoding="utf-8")
            assert "x" in Path(inspect.getsourcefile(m.main)).read_text(encoding="utf-8")
            for path in _sources():
                assert "x" in path.read_text(encoding="utf-8")
            assert "x" in source.read_text(encoding="utf-8")
            assert "x" in [p for p in Path(m.compose.__file__).parent.glob("*.py")][0].read_text(encoding="utf-8")
        """, [], id="read-text-and-exit-partial-pass-sources-found-from-production-modules"),
    pytest.param("""\
        import inspect
        from pathlib import Path


        def test_a(tmp_path, helper):
            for one in [tmp_path / "a.txt", tmp_path / "b.txt"]:
                assert "x" in one.read_text(encoding="utf-8")
            assert "x" in Path(inspect.getsourcefile(helper)).read_text(encoding="utf-8")
        """, [_hit(7, "exit-partial", 'assert "x" in one.read_text(encoding="utf-8")'),
              _hit(7, "read-text", 'assert "x" in one.read_text(encoding="utf-8")'),
              _hit(8, "exit-partial", 'assert "x" in Path(inspect.getsourcefile(helper)).read_text(encoding="utf-8")'),
              _hit(8, "read-text", 'assert "x" in Path(inspect.getsourcefile(helper)).read_text(encoding="utf-8")')],
        id="read-text-and-exit-partial-of-files-listed-from-the-temporary-directory-or-sources-of-other-objects"),
]


@pytest.mark.parametrize("source, expected", _CELLS)
def test_each_rule_reports_its_form_and_passes_the_forms_near_it(source, expected):
    assert _hits(source) == expected


def test_the_line_of_a_hit_is_the_line_the_syntax_tree_counts():
    """换页符与 U+2028 不是语法树的行尾，命中给出的那一行照语法树的行号取。"""
    source = 'import pytest\n\x0c\nTEXT = "a\u2028b"\n\ndef test_a():\n    with pytest.raises(ValueError):\n        int("x")\n'
    assert scan({SAMPLE: source}, {}) == [Hit(SAMPLE, 6, "test_a", "raises", "with pytest.raises(ValueError):")]


_CONSTANTS = """\
    from gherkai_cli import __main__ as m
    from gherkai_core.model import (DEREFERENCED_REF_KINDS, DETAIL_STATUSES, ENGINES, MAX_ACQUIRE_TIMEOUT_S, MAX_ID_BYTES,
                                    MAX_JOBS_PER_RUN, SESSION_ORIGINS, STEP_ARGUMENT_KINDS, TARGET_DEVICES, UI_KINDS,
                                    VALID_TARGETS)


    def test_a(got, status):
        assert got == MAX_ID_BYTES
        assert got.err == f"上限是 {MAX_ID_BYTES} 字节\\n"
        assert status in m.TERMINAL_STATUSES
        assert got == ("phone", *TARGET_DEVICES)
        assert got == m.MAX_JOB_TIMEOUT_S
        assert "desktop" in TARGET_DEVICES
        assert got == str(MAX_ID_BYTES + 1) == f"{len(TARGET_DEVICES)}"
        assert got == (ENGINES, DETAIL_STATUSES)
        assert got == MAX_JOBS_PER_RUN
        assert got == MAX_ACQUIRE_TIMEOUT_S
        assert got == UI_KINDS
        assert got == VALID_TARGETS
        assert got == STEP_ARGUMENT_KINDS
        assert got == SESSION_ORIGINS
        assert got == DEREFERENCED_REF_KINDS
    """
# 钉住常量的各种写法（样例只供语法树读取、不执行，字面量的类型不必与常量相符）
_PINS = """\
    from _exits import typed
    from gherkai_core.model import (DEREFERENCED_REF_KINDS, DETAIL_STATUSES, ENGINES, MAX_ACQUIRE_TIMEOUT_S, MAX_ID_BYTES,
                                    MAX_JOB_TIMEOUT_S, MAX_JOBS_PER_RUN, SESSION_ORIGINS, STEP_ARGUMENT_KINDS, TARGET_DEVICES,
                                    UI_KINDS, VALID_TARGETS)


    def test_pins():
        assert MAX_ACQUIRE_TIMEOUT_S == 3600.0
        assert 500 == MAX_JOBS_PER_RUN
        assert typed(MAX_JOB_TIMEOUT_S) == typed(7200.0)
        assert (MAX_ID_BYTES, TARGET_DEVICES) == (255, ("desktop", "android", "ios"))
        assert [ENGINES, DETAIL_STATUSES] == [("novaact", "midscene"), ("passed", "failed", "error", "skipped")]
        assert UI_KINDS == tuple(["web", "app"])
        assert VALID_TARGETS == frozenset({("android", "app"), ("desktop", "web")})
        assert STEP_ARGUMENT_KINDS == list(("docString", "dataTable"))
        assert SESSION_ORIGINS == set(("created", "discovered", "attempted"))
        assert DEREFERENCED_REF_KINDS == dict([("evidence", 1)])
    """


def test_expected_constants_without_a_literal_pin_anywhere_are_reported():
    assert _hits(_CONSTANTS) == [
        _hit(8, "expected-constant", "assert got == MAX_ID_BYTES"),
        _hit(9, "expected-constant", 'assert got.err == f"上限是 {MAX_ID_BYTES} 字节\\n"'),
        _hit(10, "expected-constant", "assert status in m.TERMINAL_STATUSES"),
        _hit(11, "expected-constant", 'assert got == ("phone", *TARGET_DEVICES)'),
        _hit(12, "expected-constant", "assert got == m.MAX_JOB_TIMEOUT_S"),
        _hit(14, "expected-constant", 'assert got == str(MAX_ID_BYTES + 1) == f"{len(TARGET_DEVICES)}"'),
        _hit(15, "expected-constant", "assert got == (ENGINES, DETAIL_STATUSES)"),
        _hit(15, "expected-constant", "assert got == (ENGINES, DETAIL_STATUSES)"),
        _hit(16, "expected-constant", "assert got == MAX_JOBS_PER_RUN"),
        _hit(17, "expected-constant", "assert got == MAX_ACQUIRE_TIMEOUT_S"),
        _hit(18, "expected-constant", "assert got == UI_KINDS"),
        _hit(19, "expected-constant", "assert got == VALID_TARGETS"),
        _hit(20, "expected-constant", "assert got == STEP_ARGUMENT_KINDS"),
        _hit(21, "expected-constant", "assert got == SESSION_ORIGINS"),
        _hit(22, "expected-constant", "assert got == DEREFERENCED_REF_KINDS"),
    ]


def test_expected_constants_pinned_to_a_literal_in_another_test_file_pass_under_any_import_name():
    assert _hits(_CONSTANTS, corpus={"core/tests/test_pins.py": textwrap.dedent(_PINS)}) == [
        _hit(10, "expected-constant", "assert status in m.TERMINAL_STATUSES")]


# 函数里导入的常量、join 拼出的、取下标与 get 取出的、推导式迭代的，与模块层常量里迭代的（再拼进另一个常量、拼进期望）
_DERIVED_CONSTANTS = """\
    from gherkai_core.adapters.run_store import run_dir
    from gherkai_core.model import TARGET_DEVICES

    _LISTING = "；".join(f"{p} 支持 {'、'.join(kinds)}" for p, kinds in run_dir.ALLOWED_FILESYSTEMS.items())
    _MOVE = f"换到本机磁盘上的目录（{_LISTING}）"


    def test_a(got):
        from gherkai_runtime import names as runtime_names

        assert got == f"索引 {runtime_names.RUNS_STATUS_GROUP_GSI}"
        assert got == ", ".join(TARGET_DEVICES)
        assert got == ", ".join(sorted(TARGET_DEVICES))
        assert got == TARGET_DEVICES[0]
        assert got == f"不支持：{_MOVE}"
        assert got == [device for device in TARGET_DEVICES]
        assert got == run_dir.ALLOWED_FILESYSTEMS.get("linux")
    """
_DERIVED_PINS = """\
    from gherkai_core.adapters.run_store import run_dir
    from gherkai_core.model import TARGET_DEVICES
    from gherkai_runtime import names


    def test_pins():
        assert names.RUNS_STATUS_GROUP_GSI == "status_group-run_id-index"
        assert TARGET_DEVICES == ("desktop", "android", "ios")
        assert run_dir.ALLOWED_FILESYSTEMS == {"linux": ("ext4",)}
    """


def test_expected_constants_reached_through_local_imports_joins_subscripts_and_iterations_are_reported():
    assert _hits(_DERIVED_CONSTANTS) == [
        _hit(4, "expected-constant",
             "_LISTING = \"；\".join(f\"{p} 支持 {'、'.join(kinds)}\" for p, kinds in run_dir.ALLOWED_FILESYSTEMS.items())", ""),
        _hit(11, "expected-constant", 'assert got == f"索引 {runtime_names.RUNS_STATUS_GROUP_GSI}"'),
        _hit(12, "expected-constant", 'assert got == ", ".join(TARGET_DEVICES)'),
        _hit(13, "expected-constant", 'assert got == ", ".join(sorted(TARGET_DEVICES))'),
        _hit(14, "expected-constant", "assert got == TARGET_DEVICES[0]"),
        _hit(16, "expected-constant", "assert got == [device for device in TARGET_DEVICES]"),
        _hit(17, "expected-constant", 'assert got == run_dir.ALLOWED_FILESYSTEMS.get("linux")'),
    ]


def test_expected_constants_reached_the_same_ways_pass_once_pinned_to_a_literal():
    assert _hits(_DERIVED_CONSTANTS, corpus={"core/tests/test_pins.py": textwrap.dedent(_DERIVED_PINS)}) == []


_PINNED_BY_TYPED = """\
    from gherkai_core.model import MAX_ID_BYTES, TARGET_DEVICES, UI_KINDS


    def test_a(got):
        assert got == MAX_ID_BYTES
        assert got == TARGET_DEVICES
        assert got == UI_KINDS
    """
# 一层 typed 包着整个元组或列表，另一边是字面量的元组或列表（也可再包一层 typed）：逐项对应，各项都算钉住
_TYPED_PINS = """\
    from _exits import typed
    from gherkai_core.model import MAX_ID_BYTES, TARGET_DEVICES, UI_KINDS


    def test_pins():
        assert typed((MAX_ID_BYTES, TARGET_DEVICES)) == (255, ("desktop", "android", "ios"))
        assert typed([UI_KINDS]) == typed([("web", "app")])
    """


@pytest.mark.parametrize("corpus, expected", [
    pytest.param({}, [_hit(5, "expected-constant", "assert got == MAX_ID_BYTES"),
                      _hit(6, "expected-constant", "assert got == TARGET_DEVICES"),
                      _hit(7, "expected-constant", "assert got == UI_KINDS")], id="not-pinned"),
    pytest.param({"core/tests/test_pins.py": textwrap.dedent(_TYPED_PINS)}, [], id="pinned-under-a-typed-around-the-whole-tuple"),
])
def test_a_typed_around_a_whole_tuple_or_list_pins_each_constant_in_it(corpus, expected):
    assert _hits(_PINNED_BY_TYPED, corpus=corpus) == expected


def test_module_state_the_module_changes_and_values_that_compare_by_identity_are_not_constants():
    """`deterministic._REGISTRY` 由模块里的 append 与 clear 改动、`compose._CAPABILITIES_CACHE` 由下标赋值改动，是可变的状态；
    `schedule._INPUT_CLOSED` 是哨兵对象，按身份相等，没有字面量能与它相等。三者都不当作期望里的生产常量；MAX_ID_BYTES 照报，
    `config.NO_CONFIG` 是数据类的实例、按值相等，同样照报。"""
    source = """\
        from gherkai_cli.config import NO_CONFIG
        from gherkai_core import schedule as sch
        from gherkai_core.model import MAX_ID_BYTES
        from gherkai_runtime import compose
        from gherkai_worker_novaact import deterministic as d


        def test_a(got):
            assert got == list(d._REGISTRY)
            assert got == dict(compose._CAPABILITIES_CACHE)
            assert got == [sch._INPUT_CLOSED]
            assert got == MAX_ID_BYTES
            assert got == NO_CONFIG
        """
    assert _hits(source) == [_hit(12, "expected-constant", "assert got == MAX_ID_BYTES"),
                             _hit(13, "expected-constant", "assert got == NO_CONFIG")]


# 缩影仓库里自己的生产模块：模块层的名字各经一种写法改动，或是一种哨兵、一种按值相等的类的实例
_STATE_MODULE = """\
import dataclasses
from dataclasses import dataclass as record

REBOUND = 1
COUNTED = 0
COUNTED += 1
KEYED = {"a": 1}
POPPED = [1]
UPDATED = {"a": 1}
MARK = object()
LIMIT = 3


def reset():
    global REBOUND
    REBOUND = 2
    del KEYED["a"]
    POPPED.pop()
    UPDATED.update(b=2)


class _Plain:
    pass


class _Equal:
    def __eq__(self, other):
        return True


class _Derived(int):
    pass


@record(frozen=True)
class _Record:
    a: int = 0


@dataclasses.dataclass(eq=False)
class _Identity:
    a: int = 0


PLAIN = _Plain()
EQUAL = _Equal()
DERIVED = _Derived()
RECORD = _Record()
IDENTITY = _Identity()
"""
_STATE_NAMES = ("REBOUND", "COUNTED", "KEYED", "POPPED", "UPDATED", "MARK", "LIMIT", "PLAIN", "EQUAL", "DERIVED", "RECORD", "IDENTITY")


def test_names_the_module_changes_and_sentinels_are_not_constants_and_values_that_compare_by_value_are(tmp_path):
    """global 改绑、增量赋值、del 下标、pop 与 update 改动过的名字是可变的状态，object() 与没有比较方法、没有基类的类的实例（连同
    eq=False 的数据类的）是哨兵：都不报。类体里有 __eq__ 的、有基类的类与数据类的实例按值相等，与 LIMIT 一样照报。生产模块放在仓库
    缩影自己的 gherkai_core 里。"""
    sample = "from gherkai_core.state import " + ", ".join(_STATE_NAMES) + "\n\n\ndef test_a(got):\n" \
        + "".join(f"    assert got == {name}\n" for name in _STATE_NAMES)
    root = _miniature(tmp_path, {"core/gherkai_core/__init__.py": "", "core/gherkai_core/state.py": _STATE_MODULE,
                                 "cli/tests/test_a.py": sample})
    assert _copied_tool(root, "cli/tests/test_a.py") == WorkerExit(
        1, "cli/tests/test_a.py:11: expected-constant · test_a · assert got == LIMIT\n"
           "cli/tests/test_a.py:13: expected-constant · test_a · assert got == EQUAL\n"
           "cli/tests/test_a.py:14: expected-constant · test_a · assert got == DERIVED\n"
           "cli/tests/test_a.py:15: expected-constant · test_a · assert got == RECORD\n", "")


# ── 登记的例外 ────────────────────────────────────────────────────────────────

_REGISTERED_FILE = """\
    import pytest


    def test_a(capsys):
        assert capsys.readouterr() == ("", "")
        with pytest.raises(KeyError):
            pass
    """


def test_a_registered_file_and_rule_are_not_reported_and_its_other_rules_are():
    assert unregistered(scan({"cli/tests/test_exits.py": textwrap.dedent(_REGISTERED_FILE)}, {})) == [
        Hit("cli/tests/test_exits.py", 6, "test_a", "raises", "with pytest.raises(KeyError):")]


def test_the_same_source_in_a_file_without_registrations_keeps_both_rules():
    assert unregistered(scan({"cli/tests/test_other.py": textwrap.dedent(_REGISTERED_FILE)}, {})) == [
        Hit("cli/tests/test_other.py", 5, "test_a", "entry-readouterr", 'assert capsys.readouterr() == ("", "")'),
        Hit("cli/tests/test_other.py", 6, "test_a", "raises", "with pytest.raises(KeyError):")]


# 本地函数的入口一类的命中登记为例外时，调用它的地方不报 entry-wrapped（它自己的命中照旧由 scan 给出、由登记去掉）
_READS_CAPTURED = """\
    def _read(capsys):
        return capsys.readouterr()


    def test_a(capsys):
        assert _read(capsys) == ("", "")
    """


def test_a_function_whose_entry_hits_are_registered_does_not_wrap_an_entry():
    assert scan({"cli/tests/test_exits.py": textwrap.dedent(_READS_CAPTURED)}, {}) == [
        Hit("cli/tests/test_exits.py", 2, "_read", "entry-readouterr", "return capsys.readouterr()")]


def test_the_same_function_in_a_file_without_registrations_wraps_an_entry():
    assert scan({"cli/tests/test_other.py": textwrap.dedent(_READS_CAPTURED)}, {}) == [
        Hit("cli/tests/test_other.py", 2, "_read", "entry-readouterr", "return capsys.readouterr()"),
        Hit("cli/tests/test_other.py", 6, "test_a", "entry-wrapped", 'assert _read(capsys) == ("", "")')]


_EQUALITY = "class _Any:\n    def __eq__(self, other):\n        return True\n"


def test_the_comparison_objects_of_the_shared_helpers_are_registered():
    assert unregistered(scan({"cli/tests/_exits.py": _EQUALITY}, {})) == []


def test_a_comparison_object_in_another_test_file_is_reported():
    assert unregistered(scan({"cli/tests/_other.py": _EQUALITY}, {})) == [
        Hit("cli/tests/_other.py", 1, "_Any", "eq-class", "class _Any:")]


# ── 别的测试文件里的函数与夹具 ────────────────────────────────────────────────

_WRAPPERS_ELSEWHERE = """\
    import pytest

    from gherkai_cli import __main__ as m


    def _main(argv):
        return m.main(argv)


    @pytest.fixture
    def ran():
        return m.main([])
    """
_CONFTEST_WRAPPER = """\
    import pytest

    from gherkai_cli import __main__ as m


    @pytest.fixture
    def listed():
        return m.main(["list-runs"])
    """
_OTHER_FILES = {"cli/tests/test_tunnel_cli.py": textwrap.dedent(_WRAPPERS_ELSEWHERE),
                "cli/tests/conftest.py": textwrap.dedent(_CONFTEST_WRAPPER)}


def test_entry_wrapped_follows_imports_and_conftest_fixtures_into_other_test_files():
    """导入进来的函数与夹具按导入解析到定义它的文件；没有导入的夹具名按所在目录的 conftest 找；解析不出的模块不报。"""
    source = """\
        import test_tunnel_cli
        from elsewhere import _other
        from test_tunnel_cli import _main
        from test_tunnel_cli import ran  # noqa: F401 —— 夹具


        def test_a(listed, ran):
            _main(["run"])
            test_tunnel_cli._main(["plan"])
            _other(["x"])
        """
    assert scan({"cli/tests/test_new.py": textwrap.dedent(source)}, _OTHER_FILES) == [
        Hit("cli/tests/test_new.py", 7, "test_a", "entry-wrapped", "def test_a(listed, ran):"),
        Hit("cli/tests/test_new.py", 7, "test_a", "entry-wrapped", "def test_a(listed, ran):"),
        Hit("cli/tests/test_new.py", 8, "test_a", "entry-wrapped", '_main(["run"])'),
        Hit("cli/tests/test_new.py", 9, "test_a", "entry-wrapped", 'test_tunnel_cli._main(["plan"])')]


def test_a_test_file_in_another_directory_imports_from_cli_tests_and_does_not_see_its_conftest():
    source = 'from test_tunnel_cli import _main\n\n\ndef test_a(listed):\n    _main(["run"])\n'
    assert scan({"deploy_aws/tests/test_new.py": source}, _OTHER_FILES) == [
        Hit("deploy_aws/tests/test_new.py", 5, "test_a", "entry-wrapped", '_main(["run"])')]


def test_a_plain_function_of_the_same_name_does_not_hide_a_conftest_fixture_and_an_import_from_elsewhere_does():
    """模块层同名的普通函数不是夹具，pytest 照旧取 conftest 里的；从解析不到的模块导入的同名对象可能就是夹具，定不下来，不报。"""
    conftest = _CONFTEST_WRAPPER + '\n\n    @pytest.fixture\n    def ran():\n        return m.main(["run"])\n'
    source = "from elsewhere import ran\n\n\ndef listed():\n    return []\n\n\ndef test_a(listed, ran):\n    pass\n"
    assert scan({"cli/tests/test_new.py": source}, {"cli/tests/conftest.py": textwrap.dedent(conftest)}) == [
        Hit("cli/tests/test_new.py", 8, "test_a", "entry-wrapped", "def test_a(listed, ran):")]


def test_a_module_in_the_same_directory_comes_before_the_one_in_cli_tests():
    source = 'from test_tunnel_cli import _main\n\n\ndef test_a():\n    _main(["run"])\n'
    same_directory = {**_OTHER_FILES, "deploy_aws/tests/test_tunnel_cli.py": "def _main(argv):\n    return list(argv)\n"}
    assert scan({"deploy_aws/tests/test_new.py": source}, same_directory) == []


def test_entry_wrapped_passes_on_through_local_functions_and_through_functions_of_the_other_file():
    """本地函数调用导入的包装、导入的函数再调用它那个文件里经旧入口取出口的函数：两级都传递下去。"""
    elsewhere = "from gherkai_cli import __main__ as m\n\n\ndef _outer(argv):\n    return _inner(argv)\n\n\ndef _inner(argv):\n" \
                "    return m.main(argv)\n"
    source = 'from test_chain import _outer\n\n\ndef _local(argv):\n    return _outer(argv)\n\n\ndef test_a():\n    _local(["status"])\n'
    assert scan({"cli/tests/test_new.py": source}, {"cli/tests/test_chain.py": elsewhere}) == [
        Hit("cli/tests/test_new.py", 5, "_local", "entry-wrapped", "return _outer(argv)"),
        Hit("cli/tests/test_new.py", 9, "test_a", "entry-wrapped", '_local(["status"])')]


_FIXTURE_WRAPS = '\n\n@pytest.fixture\ndef {name}():\n    return m.main([])\n'
_FIXTURE_PLAIN = '\n\n@pytest.fixture\ndef {name}():\n    return []\n'
_FIXTURE_HEAD = "import pytest\n\nfrom gherkai_cli import __main__ as m\n"


def test_conftest_fixtures_are_found_in_the_nearest_directory_that_gives_them_and_through_their_imports():
    """cli/tests/sub 下的测试取用夹具：listed 只在上一层的 conftest 里，ran 在近的一层是普通的、远的一层经旧入口，made 反过来；
    shared 由近的一层的 conftest 从别的测试文件导入；hidden 在近的一层是从解析不到的模块导入的，可能就是夹具，定不下来。"""
    near = _FIXTURE_HEAD + "from _shared_fixtures import shared  # noqa: F401\nfrom elsewhere import hidden  # noqa: F401\n" \
        + _FIXTURE_PLAIN.format(name="ran") + _FIXTURE_WRAPS.format(name="made")
    far = _FIXTURE_HEAD + "".join(_FIXTURE_WRAPS.format(name=n) for n in ("listed", "ran", "hidden")) + _FIXTURE_PLAIN.format(name="made")
    corpus = {"cli/tests/sub/conftest.py": near, "cli/tests/conftest.py": far,
              "cli/tests/_shared_fixtures.py": _FIXTURE_HEAD + _FIXTURE_WRAPS.format(name="shared")}
    source = "".join(f"def test_{n}({names}):\n    pass\n\n\n" for n, names in (("a", "listed, ran"), ("b", "made"), ("c", "shared"),
                                                                          ("d", "hidden")))
    assert scan({"cli/tests/sub/test_new.py": source}, corpus) == [
        Hit("cli/tests/sub/test_new.py", 1, "test_a", "entry-wrapped", "def test_a(listed, ran):"),
        Hit("cli/tests/sub/test_new.py", 5, "test_b", "entry-wrapped", "def test_b(made):"),
        Hit("cli/tests/sub/test_new.py", 9, "test_c", "entry-wrapped", "def test_c(shared):")]


def test_a_fixture_defined_in_the_class_of_a_test_method_comes_before_the_module_and_the_conftest():
    """TestOwn 自己的 listed 与 part 是普通的，遮住 conftest 里经旧入口的 listed 与模块层给出出口的 part；TestWrapped 自己的 made 经旧
    入口，listed 照旧取 conftest 的、part 取模块层的。"""
    source = """\
        import pytest

        from _exits import cli_exit
        from gherkai_cli import __main__ as m


        @pytest.fixture
        def part():
            return cli_exit(["status"]).out


        class TestOwn:
            @pytest.fixture
            def listed(self):
                return []

            @pytest.fixture
            def part(self):
                return "run r1"

            def test_a(self, listed, part):
                assert "r1" in part


        class TestWrapped:
            @pytest.fixture
            def made(self):
                return m.main([])

            def test_b(self, made, listed, part):
                assert "r1" in part
        """
    conftest = _FIXTURE_HEAD + _FIXTURE_WRAPS.format(name="listed")
    assert scan({"cli/tests/test_new.py": textwrap.dedent(source)}, {"cli/tests/conftest.py": conftest}) == [
        Hit("cli/tests/test_new.py", 28, "TestWrapped", "entry-main", "return m.main([])"),
        Hit("cli/tests/test_new.py", 30, "TestWrapped", "entry-wrapped", "def test_b(self, made, listed, part):"),
        Hit("cli/tests/test_new.py", 30, "TestWrapped", "entry-wrapped", "def test_b(self, made, listed, part):"),
        Hit("cli/tests/test_new.py", 31, "TestWrapped", "exit-partial", 'assert "r1" in part')]


def test_a_registration_without_hits_is_stale():
    present = [Hit(r.file, 1, "", r.rule, "") for r in REGISTERED[1:]]
    assert stale_registrations(present) == [
        "cli/tests/test_exits.py 的 entry-readouterr 登记为例外，却已没有这条规则的命中：从 REGISTERED 里删去这一项"]


# ── 登记表 ────────────────────────────────────────────────────────────────────

_TWO_HITS = [Hit("cli/tests/test_a.py", 3, "test_x", "raises", "with pytest.raises(KeyError):"),
             Hit("cli/tests/test_a.py", 9, "", "read-text", 'TEXT = Path("a").read_text()'),
             Hit("cli/tests/test_a.py", 12, "test_y", "raises", "with pytest.raises(OSError):")]


def test_summary_lines_count_each_file_and_rule_in_the_order_of_path_and_rule():
    hits = [Hit("core/tests/test_b.py", 1, "", "read-text", "x"), *_TWO_HITS[::-1]]
    assert summary_lines(hits) == ["cli/tests/test_a.py\traises\t2", "cli/tests/test_a.py\tread-text\t1",
                                   "core/tests/test_b.py\tread-text\t1"]


def test_read_table_skips_the_description_and_blank_lines():
    assert read_table("# 说明\n\ncli/tests/test_a.py\traises\t2\ncore/tests/test_b.py\tread-text\t1\n") == {
        ("cli/tests/test_a.py", "raises"): 2, ("core/tests/test_b.py", "read-text"): 1}


@pytest.mark.parametrize("text, message", [
    pytest.param("cli/tests/test_a.py raises 2\n",
                 "登记表第 1 行不是「路径<TAB>规则<TAB>正整数」，或规则不在 RULES 里：'cli/tests/test_a.py raises 2'", id="spaces"),
    pytest.param("# 说明\ncli/tests/test_a.py\traises\t0\n",
                 "登记表第 2 行不是「路径<TAB>规则<TAB>正整数」，或规则不在 RULES 里：'cli/tests/test_a.py\\traises\\t0'", id="zero"),
    pytest.param("cli/tests/test_a.py\tno-such-rule\t1\n",
                 "登记表第 1 行不是「路径<TAB>规则<TAB>正整数」，或规则不在 RULES 里：'cli/tests/test_a.py\\tno-such-rule\\t1'",
                 id="unknown-rule"),
    pytest.param("cli/tests/test_a.py\traises\t1\ncli/tests/test_a.py\traises\t2\n",
                 "登记表第 2 行重复登记了 cli/tests/test_a.py 的 raises", id="repeated"),
    pytest.param("# 说明\ncli/tests/test_a.py\traises\t²\n",
                 "登记表第 2 行不是「路径<TAB>规则<TAB>正整数」，或规则不在 RULES 里：'cli/tests/test_a.py\\traises\\t²'",
                 id="superscript-digit"),
    pytest.param("cli/tests/test_a.py\traises\t٣\n",
                 "登记表第 1 行不是「路径<TAB>规则<TAB>正整数」，或规则不在 RULES 里：'cli/tests/test_a.py\\traises\\t٣'",
                 id="arabic-indic-digit"),
])
def test_read_table_rejects_lines_out_of_form(text, message):
    assert outcome(read_table, text) == Raised(ValueError, message)


@pytest.mark.parametrize("table, expected", [
    pytest.param({("cli/tests/test_a.py", "raises"): 2, ("cli/tests/test_a.py", "read-text"): 1}, [], id="equal"),
    pytest.param({("cli/tests/test_a.py", "raises"): 3, ("cli/tests/test_a.py", "read-text"): 1},
                 [f"cli/tests/test_a.py 的 raises 现在有 2 处，登记表写的是 3：执行 `{_COMMAND} --update-table`，把登记改成 2"],
                 id="fewer"),
    pytest.param({("cli/tests/test_a.py", "raises"): 2, ("cli/tests/test_a.py", "read-text"): 1,
                  ("cli/tests/test_b.py", "raises"): 4},
                 [f"cli/tests/test_b.py 的 raises 现在有 0 处，登记表写的是 4：执行 `{_COMMAND} --update-table`，把登记改成 0，即删去"
                  "这一行"], id="none-left"),
    pytest.param({("cli/tests/test_a.py", "raises"): 1, ("cli/tests/test_a.py", "read-text"): 1},
                 ["cli/tests/test_a.py 的 raises 现在有 2 处，比登记表写的 1 多出 1 处：登记的数只许降。现在的各处："
                  "\n  cli/tests/test_a.py:3: raises · test_x · with pytest.raises(KeyError):"
                  "\n  cli/tests/test_a.py:12: raises · test_y · with pytest.raises(OSError):"], id="more"),
    pytest.param({("cli/tests/test_a.py", "raises"): 2},
                 ["cli/tests/test_a.py 的 read-text 有 1 处，登记表里没有这个文件的这条规则：新写的用例按用例的形态写。现在的各处："
                  "\n  cli/tests/test_a.py:9: read-text · TEXT = Path(\"a\").read_text()"], id="not-listed"),
])
def test_against_table_tells_how_the_hits_differ_from_the_table(table, expected):
    assert against_table(_TWO_HITS, table) == expected


# ── 命令行 ────────────────────────────────────────────────────────────────────

_ONE_RAISES = """\
import pytest

LIMIT = int("3")


def test_a():
    with pytest.raises(ValueError):
        int("x")


with pytest.raises(KeyError):
    {}["k"]
"""


def _tool(*args: str) -> WorkerExit:
    return process_exit([sys.executable, str(TOOL), *args], cwd=REPO)


def _sample(tmp_path, text: str = _ONE_RAISES, name: str = "test_sample.py") -> Path:
    path = tmp_path / name
    path.write_bytes(text.encode("utf-8"))
    return path.resolve()


def test_the_command_prints_each_hit_and_exits_1(tmp_path):
    sample = _sample(tmp_path)
    assert _tool(str(sample)) == WorkerExit(1, f"{sample}:7: raises · test_a · with pytest.raises(ValueError):\n"
                                               f"{sample}:11: raises · with pytest.raises(KeyError):\n", "")


def test_the_command_gives_counts_by_file_and_rule_with_summary(tmp_path):
    sample = _sample(tmp_path)
    assert _tool("--summary", str(sample)) == WorkerExit(1, f"{sample}\traises\t2\n", "")


def test_the_command_gives_the_list_as_json(tmp_path):
    sample = _sample(tmp_path)
    got = _tool("--json", str(sample))
    assert (got.code, json_doc(got.out), got.err) == (1, [
        {"file": str(sample), "line": 7, "scope": "test_a", "rule": "raises", "text": "with pytest.raises(ValueError):"},
        {"file": str(sample), "line": 11, "scope": "", "rule": "raises", "text": "with pytest.raises(KeyError):"}], "")


def test_the_command_exits_0_without_hits(tmp_path):
    sample = _sample(tmp_path, "def test_a():\n    assert 1 + 1 == 2\n")
    assert _tool(str(sample)) == WorkerExit(0, "", "")


def test_the_command_refuses_a_path_that_does_not_exist(tmp_path):
    missing = (tmp_path / "test_missing.py").resolve()
    assert _tool(str(missing)) == WorkerExit(2, "", f"_case_forms.py: 路径不存在：{missing}\n")


def test_the_command_refuses_a_file_that_is_not_python(tmp_path):
    notes = _sample(tmp_path, "说明\n", "notes.md")
    assert _tool(str(notes)) == WorkerExit(2, "", f"_case_forms.py: 不是 Python 文件：{notes}\n")


def test_the_command_refuses_a_file_that_is_not_utf_8(tmp_path):
    sample = tmp_path / "test_latin.py"
    sample.write_bytes(b"# caf\xe9\n")
    assert _tool(str(sample)) == WorkerExit(2, "", f"_case_forms.py: {sample.resolve()} 不是 UTF-8 文本：第 6 个字节读不出\n")


def test_the_command_refuses_a_file_it_cannot_parse(tmp_path):
    sample = _sample(tmp_path, "def test_a(:\n    pass\n")
    assert _tool(str(sample)) == WorkerExit(
        2, "", f"_case_forms.py: {sample} 第 1 行不是合法的 Python 语法，读不出它的语法树\n")


def test_the_command_refuses_a_directory_outside_the_repository(tmp_path):
    assert _tool(str(tmp_path)) == WorkerExit(
        2, "", f"_case_forms.py: 目录 {tmp_path.resolve()} 不在仓库 {REPO} 里：目录按 git 列出的文件展开，仓库之外的文件请逐个给出\n")


_TOO_DEEP = ("读它的语法树或判定其中的写法时超出了递归深度的上限，原因是表达式嵌套过深，或同一个名字的重新赋值、函数之间的转交连得过长；"
             "把过长的那一处拆开写（分成几个变量或几步）再查")


@pytest.mark.parametrize("text", [
    pytest.param("TOTAL = " + " + ".join(["1"] * 100000) + "\n", id="parsing"),
    pytest.param("TOTAL = " + " + ".join(["1"] * 3000) + "\n", id="binding-the-names"),
    pytest.param("def test_a(got):\n    assert " + " + ".join(["got.out"] * 750) + ' == ""\n', id="judging-an-assertion"),
])
def test_the_command_refuses_a_file_with_an_expression_nested_too_deeply(tmp_path, text):
    """十万项相加的在解析时就超出递归深度；三千项的解析得出、记下各名字的绑定时超出；断言里七百五十项的绑定记得下、判定被核的值时
    超出（判定每一层走的调用比记绑定的多）。三种都作为那个文件的问题报出。"""
    sample = _sample(tmp_path, text)
    assert _tool(str(sample)) == WorkerExit(2, "", f"_case_forms.py: 查不完 {sample}：{_TOO_DEEP}\n")


def test_the_command_names_the_other_file_whose_function_runs_out_of_depth_when_followed(tmp_path):
    """查 test_a.py 时顺着它调用的函数读 _helper.py：那个函数里的表达式在判定它有没有旧入口时超出递归深度，说明里给出 _helper.py。"""
    helper = "import json\n\n\ndef read(got):\n    return json.loads(" + " + ".join(["got.out"] * 750) + ")\n"
    root = _miniature(tmp_path, {"cli/tests/test_a.py": "from _helper import read\n\n\ndef test_a():\n    read(None)\n",
                                 "cli/tests/_helper.py": helper})
    assert _copied_tool(root, "cli/tests/test_a.py") == WorkerExit(2, "", f"_case_forms.py: 查不完 cli/tests/_helper.py：{_TOO_DEEP}\n")


def test_an_unexpected_error_of_the_tool_ends_with_its_traceback_and_exit_code_2(tmp_path, monkeypatch):
    """工具自身的缺陷没有现成的输入能触发：在查文件的那一步换上一个抛出异常的函数，代替一处缺陷。"""
    def broken(sources, corpus):
        raise RuntimeError("工具里的缺陷")

    monkeypatch.setattr(_case_forms, "scan", broken)
    assert typed(main_exit(_case_forms.main, [str(_sample(tmp_path))])) == Exit(
        2, "", matching_text(r"Traceback \(most recent call last\):\n(?s:.*)\nRuntimeError: 工具里的缺陷\n"))


def test_the_command_refuses_to_run_without_git_on_the_path(tmp_path):
    got = process_exit([sys.executable, str(TOOL), str(_sample(tmp_path))], cwd=REPO, env=worker_env(PATH=str(tmp_path)))
    assert got == WorkerExit(2, "", "_case_forms.py: 启动不了 git（没有装 git，或它不在 PATH 上）：目录按 git 列出的文件展开，期望里的生产"
                                    "常量也按 git 列出的测试文件判定；在装有 git 的环境里执行\n")


def test_the_command_gives_what_git_says_and_its_exit_code_when_git_fails(tmp_path):
    """.git 指向不存在的目录：git 以 128 结束，它自己的那一句（随 git 的版本而变，按要素比）在前，工具的说明在后。"""
    root = _miniature(tmp_path, {"cli/tests/test_a.py": _RAISES_SAMPLE, ".git": "gitdir: /nonexistent-git-dir\n"}, git=False)
    assert typed(_copied_tool(root, "--summary", "cli/tests")) == WorkerExit(2, "", matching_text(
        r"fatal: [^\n]*\n" + re.escape("_case_forms.py: git 列不出 cli/tests 下的文件，以退出码 128 结束（原因见上面 git 自己的说明）："
                                       "目录按 git 列出的文件展开，期望里的生产常量也按 git 列出的测试文件判定；在仓库的 git 工作区里执行\n")))


_USAGE = "usage: _case_forms.py [-h] [--summary | --json | --update-table] [文件或目录 ...]\n"


@pytest.mark.parametrize("args, error", [
    pytest.param(("--summary", "--json", "x.py"), "argument --json: not allowed with argument --summary", id="summary-and-json"),
    pytest.param(("--update-table", "cli/tests"), "--update-table 不带路径：它查五个测试目录，更新 cli/tests/case_forms_pending.txt",
                 id="update-table-with-a-path"),
    pytest.param((), "给出要查的文件或目录", id="no-path"),
])
def test_the_command_refuses_arguments_out_of_form(args, error):
    assert _tool(*args) == WorkerExit(2, "", f"{_USAGE}_case_forms.py: error: {error}\n")


def test_the_command_without_hits_prints_nothing_with_summary(tmp_path):
    assert _tool("--summary", str(_sample(tmp_path, "def test_a():\n    assert 1 + 1 == 2\n"))) == WorkerExit(0, "", "")


def test_the_command_without_hits_prints_an_empty_list_with_json(tmp_path):
    assert _tool("--json", str(_sample(tmp_path, "def test_a():\n    assert 1 + 1 == 2\n"))) == WorkerExit(0, "[]\n", "")


def test_scan_takes_back_the_directory_it_added_to_the_import_path_and_keeps_the_modules_it_imported():
    """判定 `pytest.raises(reconciler._TaskNotLocated)` 要按顶层名导入 Lambda 的 handler 源：执行之前 sys.path 里没有 lambdas 目录时，
    scan 返回之后也没有；已经有的留着。导入的 reconciler 留在进程里。在新起的进程里执行，结论不受同一进程里先前的导入影响。"""
    probe = """\
import json, sys
sys.path.insert(0, "cli/tests")
import _case_forms
if sys.argv[1] == "present":
    sys.path.append(str(_case_forms.REPO / _case_forms.LAMBDA_DIR))
before = list(sys.path)
source = "import pytest\\nimport reconciler\\n\\n\\ndef test_a():\\n    with pytest.raises(reconciler._TaskNotLocated):\\n        pass\\n"
hits = _case_forms.scan({"cli/tests/test_a.py": source}, {})
print(json.dumps({"rules": [h.rule for h in hits], "added": [p for p in sys.path if p not in before],
                  "removed": [p for p in before if p not in sys.path], "imported": "reconciler" in sys.modules}))
"""
    absent = process_exit([sys.executable, "-c", probe, "absent"], cwd=REPO)
    present = process_exit([sys.executable, "-c", probe, "present"], cwd=REPO)
    assert ((absent.code, json_doc(absent.out), absent.err), (present.code, json_doc(present.out), present.err)) == (
        (0, {"rules": ["raises"], "added": [], "removed": [], "imported": True}, ""),
        (0, {"rules": ["raises"], "added": [], "removed": [], "imported": True}, ""))


def _miniature(tmp_path: Path, files: dict[str, str], *, tracked: tuple[str, ...] = (), git: bool = True) -> Path:
    """在 tmp_path 下搭一个仓库的缩影，给出它的根目录：工具的副本放在 cli/tests 下（工具按自己所在的位置定仓库的根目录），生产包的
    目录以符号链接指回本仓库（files 里有落在某个生产包之下的文件时，那个包是缩影自己的目录，只有给出的文件），files 是相对路径到
    文本。git 为真时建 git 工作区，tracked 列出的文件加进索引，其余是还没有跟踪的。"""
    root = (tmp_path / "repo").resolve()
    (root / "cli" / "tests").mkdir(parents=True)
    (root / "cli" / "tests" / "_case_forms.py").write_bytes(TOOL.read_bytes())
    for base in PRODUCTION_PACKAGES.values():
        if any(rel.startswith(f"{base}/") for rel in files):
            continue
        (root / base).parent.mkdir(parents=True, exist_ok=True)
        (root / base).symlink_to(REPO / base, target_is_directory=True)
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(text.encode("utf-8"))
    if git:
        subprocess.run(["git", "init", "-q", str(root)], check=True, stdin=subprocess.DEVNULL)
        subprocess.run(["git", "-C", str(root), "add", "--", *tracked], check=True, stdin=subprocess.DEVNULL)
    return root


def _copied_tool(root: Path, *args: str) -> WorkerExit:
    return process_exit([sys.executable, str(root / "cli" / "tests" / "_case_forms.py"), *args], cwd=root)


_REGISTERED_SAMPLE = """\
import pytest
from gherkai_core.model import MAX_ID_BYTES, MAX_JOBS_PER_RUN


def test_a(capsys, got):
    assert capsys.readouterr() == ("", "")
    with pytest.raises(KeyError):
        {}["k"]
    assert got == MAX_ID_BYTES
    assert got == MAX_JOBS_PER_RUN
"""
_PIN_SAMPLE = """\
from gherkai_core.model import MAX_ID_BYTES


def test_pin():
    assert MAX_ID_BYTES == 255
"""


def test_the_command_on_a_file_in_the_repository_shows_its_path_from_the_root_and_applies_registrations_and_pins(tmp_path):
    """仓库里的 cli/tests/test_exits.py 登记了 entry-readouterr；MAX_ID_BYTES 在另一个测试文件里钉住，MAX_JOBS_PER_RUN 没有。"""
    root = _miniature(tmp_path, {"cli/tests/test_exits.py": _REGISTERED_SAMPLE, "core/tests/test_pins.py": _PIN_SAMPLE},
                      tracked=("cli/tests/test_exits.py", "core/tests/test_pins.py"))
    assert _copied_tool(root, "cli/tests/test_exits.py") == WorkerExit(
        1, "cli/tests/test_exits.py:7: raises · test_a · with pytest.raises(KeyError):\n"
           "cli/tests/test_exits.py:10: expected-constant · test_a · assert got == MAX_JOBS_PER_RUN\n", "")


_RAISES_SAMPLE = "import pytest\n\n\ndef test_a():\n    with pytest.raises(KeyError):\n        pass\n"


def test_a_directory_expands_to_the_python_files_git_lists_tracked_or_new_and_still_present(tmp_path):
    """test_new.py 还没有跟踪，test_ignored.py 被 .gitignore 忽略，test_gone.py 跟踪之后删掉了；不叫 test_*.py 的辅助模块与 conftest
    同样要查，notes.md 不是 Python 文件。"""
    names = ("test_tracked.py", "test_new.py", "test_ignored.py", "_helper.py", "conftest.py", "test_gone.py", "notes.md")
    root = _miniature(tmp_path, {".gitignore": "cli/tests/test_ignored.py\n",
                                 **{f"cli/tests/{name}": _RAISES_SAMPLE for name in names}},
                      tracked=("cli/tests/test_tracked.py", "cli/tests/_helper.py", "cli/tests/test_gone.py",
                               "cli/tests/notes.md"))
    (root / "cli" / "tests" / "test_gone.py").unlink()
    assert _copied_tool(root, "--summary", "cli/tests") == WorkerExit(
        1, "cli/tests/_helper.py\traises\t1\ncli/tests/conftest.py\traises\t1\ncli/tests/test_new.py\traises\t1\n"
           "cli/tests/test_tracked.py\traises\t1\n", "")


def test_the_command_refuses_a_repository_that_is_not_a_git_work_tree(tmp_path):
    root = _miniature(tmp_path, {"cli/tests/test_a.py": _RAISES_SAMPLE}, git=False)
    assert _copied_tool(root, "--summary", "cli/tests") == WorkerExit(
        2, "", f"_case_forms.py: {root} 不是 git 工作区（没有 .git）：目录按 git 列出的文件展开，期望里的生产常量也按 git 列出的"
               "测试文件判定；在仓库的 git 工作区里执行\n")


def test_the_table_description_names_the_command_that_updates_it():
    """表开头的说明里反引号括起的命令只有更新登记表的那一条；它的三种结局由下面在仓库缩影上执行的几条用例核对。"""
    commands = [c for line in TABLE.read_bytes().decode("utf-8").split("\n") if line.startswith("#")
                for c in re.findall(r"`([^`]+)`", line)]
    assert commands == ["uv run python cli/tests/_case_forms.py --update-table"]


_TWO_RAISES = "import pytest\n\n\ndef test_a():\n    with pytest.raises(KeyError):\n        pass\n    with pytest.raises(OSError):\n" \
              "        pass\n"
_MINIATURE_TABLE = "cli/tests/case_forms_pending.txt"
_EARLIER = 1_000_000_000_000_000_000   # 执行之前把登记表的修改时间设成的值：之后还是它，表就没有被写过


def _update_table(tmp_path: Path, files: dict[str, str], table: str, *, read_only: bool = False) -> tuple[WorkerExit, str, bool]:
    """在仓库缩影里放下 files 与登记表 table，执行 `--update-table`：给出整份出口、执行之后登记表的全文与表有没有被写过（修改时间
    照旧即没有）。read_only 为真时登记表所在的目录在执行期间不可写。"""
    root = _miniature(tmp_path, {**files, _MINIATURE_TABLE: table})
    os.utime(root / _MINIATURE_TABLE, ns=(_EARLIER, _EARLIER))
    directory = (root / _MINIATURE_TABLE).parent
    if read_only:
        directory.chmod(0o555)
    try:
        got = _copied_tool(root, "--update-table")
    finally:
        directory.chmod(0o755)
    after = root / _MINIATURE_TABLE
    return got, after.read_bytes().decode("utf-8"), after.stat().st_mtime_ns == _EARLIER


def _command(root: Path) -> str:
    """缩影里的工具副本在说明里给出的照抄命令的开头：执行它的解释器与它的绝对路径。"""
    return shlex.join([sys.executable, str(root / "cli" / "tests" / "_case_forms.py")])


def test_update_table_refuses_counts_higher_than_the_table_and_leaves_it_as_it_was(tmp_path):
    """test_a 比表里多、test_b 表里没有；test_c 比表里少，但有一项升高就整份不改。"""
    table = "# 说明：只许降\ncli/tests/test_a.py\traises\t1\ncli/tests/test_c.py\traises\t3\n"
    files = {"cli/tests/test_a.py": _TWO_RAISES, "cli/tests/test_b.py": _RAISES_SAMPLE, "cli/tests/test_c.py": _RAISES_SAMPLE}
    got, after, untouched = _update_table(tmp_path, files, table)
    assert (got, after, untouched) == (
        WorkerExit(1, "", "_case_forms.py: 没有改动登记表 cli/tests/case_forms_pending.txt：下面各项现在的命中比表里的多（表里没有的行按 "
                          "0 算），登记的数只许降。新写的用例按用例的形态写；工具新增了规则或扩大了追踪面、确要让某一行升高时，由人手工改表里的"
                          f"那一行。逐条的命中用 `{_command(tmp_path.resolve() / 'repo')} <文件>` 列出\n"
                          "  cli/tests/test_a.py 的 raises：表里 1 处，现在 2 处\n"
                          "  cli/tests/test_b.py 的 raises：表里 0 处，现在 1 处\n"), table, True)


def test_update_table_lowers_the_counts_and_drops_the_lines_that_reach_zero(tmp_path):
    table = "# 说明：只许降\ncli/tests/test_a.py\traises\t3\n# 中间的说明\ncli/tests/test_b.py\traises\t3\n" \
            "cli/tests/test_gone.py\tread-text\t2\n"
    assert _update_table(tmp_path, {"cli/tests/test_a.py": _TWO_RAISES, "cli/tests/test_b.py": _RAISES_SAMPLE}, table) == (
        WorkerExit(0, "", "_case_forms.py: 登记表 cli/tests/case_forms_pending.txt 已换成现在的命中数：改小了 2 行，删去了 1 行（降到 0 的行）"
                          "\n"), "# 说明：只许降\ncli/tests/test_a.py\traises\t2\n# 中间的说明\ncli/tests/test_b.py\traises\t1\n", False)


def test_update_table_leaves_a_table_that_already_has_the_counts(tmp_path):
    table = "# 说明：只许降\ncli/tests/test_a.py\traises\t2\n"
    assert _update_table(tmp_path, {"cli/tests/test_a.py": _TWO_RAISES}, table) == (
        WorkerExit(0, "", "_case_forms.py: 登记表 cli/tests/case_forms_pending.txt 与现在的命中数相同，没有改动\n"), table, True)


def test_update_table_refuses_a_table_out_of_form(tmp_path):
    table = "# 说明：只许降\ncli/tests/test_a.py raises 2\n"
    assert _update_table(tmp_path, {"cli/tests/test_a.py": _TWO_RAISES}, table) == (
        WorkerExit(2, "", "_case_forms.py: cli/tests/case_forms_pending.txt：登记表第 2 行不是「路径<TAB>规则<TAB>正整数」，或规则不在 RULES "
                          "里：'cli/tests/test_a.py raises 2'\n"), table, True)


def test_update_table_that_cannot_write_the_table_says_so_and_leaves_it_as_it_was(tmp_path):
    """登记表所在的目录不可写：先写的临时文件建不出来，表照旧。"""
    if os.geteuid() == 0:
        pytest.skip("root 不受目录权限约束，构造不出不可写的目录")
    table = "# 说明：只许降\ncli/tests/test_a.py\traises\t3\n"
    directory = tmp_path.resolve() / "repo" / "cli" / "tests"
    assert _update_table(tmp_path, {"cli/tests/test_a.py": _TWO_RAISES}, table, read_only=True) == (
        WorkerExit(2, "", "_case_forms.py: 写不了登记表 cli/tests/case_forms_pending.txt（Permission denied），表没有改动；它所在的目录 "
                          f"{directory} 可写之后再执行\n"), table, True)


# 全仓护栏在仓库缩影里的那一句比对：与下面 test_the_old_forms_left_in_each_test_file_are_the_ones_the_table_lists 是同一个函数，由缩影
# 里的工具副本执行（工具按自己所在的位置定仓库的根目录）
_GUARD = ("import json, sys\nsys.path.insert(0, 'cli/tests')\nimport _case_forms as t\n"
          "print(json.dumps(t.table_problems(t.repository_hits()), ensure_ascii=False))\n")


def test_the_guard_on_a_repository_with_a_new_old_form_names_the_file_and_its_hits(tmp_path):
    root = _miniature(tmp_path, {"cli/tests/test_a.py": _RAISES_SAMPLE, "cli/tests/test_new.py": _RAISES_SAMPLE,
                                 _MINIATURE_TABLE: "# 说明\ncli/tests/test_a.py\traises\t1\n"}, tracked=("cli/tests/test_a.py",))
    got = process_exit([sys.executable, "-c", _GUARD], cwd=root)
    assert (got.code, json_doc(got.out), got.err) == (0, [
        "cli/tests/test_new.py 的 raises 有 1 处，登记表里没有这个文件的这条规则：新写的用例按用例的形态写。现在的各处：\n"
        "  cli/tests/test_new.py:5: raises · test_a · with pytest.raises(KeyError):"], "")


def test_the_guard_on_a_repository_with_a_form_cleared_and_the_table_unchanged_asks_to_lower_it(tmp_path):
    root = _miniature(tmp_path, {"cli/tests/test_a.py": _RAISES_SAMPLE, _MINIATURE_TABLE: "# 说明\ncli/tests/test_a.py\traises\t2\n"},
                      tracked=("cli/tests/test_a.py",))
    got = process_exit([sys.executable, "-c", _GUARD], cwd=root)
    assert (got.code, json_doc(got.out), got.err) == (0, [
        f"cli/tests/test_a.py 的 raises 现在有 1 处，登记表写的是 2：执行 `{_command(root)} --update-table`，把登记改成 1"], "")


# ── 全仓 ──────────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def hits_in_the_repository() -> list[Hit]:
    """五个测试目录里每个 Python 文件的全部命中（连同登记过例外的命中）。"""
    return repository_hits()


def test_the_old_forms_left_in_each_test_file_are_the_ones_the_table_lists(hits_in_the_repository):
    assert table_problems(hits_in_the_repository) == []


def test_every_registered_exception_still_has_hits(hits_in_the_repository):
    assert stale_registrations(hits_in_the_repository) == []


# ── 起真实子进程的入口：process_bytes 与 running_process 的句柄 ──────────────────

def test_the_shared_handles_table():
    assert (SHARED_HANDLES, SHARED_PARTS) == ({"_exits.running_process": "_exits.RunningProcess"},
                                              frozenset({"_exits.RunningProcess.wait_line"}))


def test_the_handle_class_is_the_one_the_helper_gives():
    """表里句柄的类就是 `running_process` 交回的那个，它上面的方法（交回出口的与交回出口里一项的）都在那个类上。"""
    with _exits.running_process([sys.executable, "-c", "pass"]) as proc:
        proc.wait()
    methods = [name for name in [*SHARED_ENTRIES, *SHARED_PARTS] if name.startswith("_exits.RunningProcess.")]
    assert (f"_exits.{type(proc).__name__}", [callable(getattr(type(proc), name.rsplit(".", 1)[1], None)) for name in methods]) == (
        SHARED_HANDLES["_exits.running_process"], [True, True])


_PROCESS_CELLS = [
    pytest.param("""\
        import contextlib

        from _exits import process_bytes, running_process


        def test_a():
            got = process_bytes(["x"])
            assert b"x" in got.out
            with running_process(["x"]) as proc:
                line = proc.wait_line("stdout")
                assert "ready" in line
                assert line.strip() == "ready"
                assert proc.wait_line("stderr").startswith("w")
                done = proc.wait()
            assert "done" in done.out
            with contextlib.ExitStack() as stack:
                other = stack.enter_context(running_process(["y"]))
                assert other.wait().code in (0, 1)
        """, [_hit(8, "exit-partial", 'assert b"x" in got.out'), _hit(11, "exit-partial", 'assert "ready" in line'),
              _hit(12, "exit-partial", 'assert line.strip() == "ready"'),
              _hit(13, "exit-partial", 'assert proc.wait_line("stderr").startswith("w")'),
              _hit(15, "exit-partial", 'assert "done" in done.out'),
              _hit(18, "exit-partial", "assert other.wait().code in (0, 1)")],
        id="exit-partial-of-process-bytes-the-handle-s-exit-and-the-line-it-waited-for"),
    pytest.param("""\
        from _exits import KEEP_OPEN, WorkerExit, process_bytes, running_process, wait_for_path


        def test_a(tmp_path):
            with running_process(["x"], stdin=KEEP_OPEN) as proc:
                proc.wait_line("stdout", "ready\\n")
                assert proc.wait_line("stdout") == "next\\n"
                wait_for_path(tmp_path / "ready")
                proc.write("go\\n")
                proc.close_stdin()
                got = proc.wait()
            assert (got, proc.running) == (WorkerExit(0, "ready\\nnext\\n", ""), False)
            assert process_bytes(["x"]) == WorkerExit(0, b"", b"")
        """, [], id="exit-partial-passes-a-line-only-waited-for-or-compared-whole-and-whole-exits-of-the-handle"),
]


@pytest.mark.parametrize("source, expected", _PROCESS_CELLS)
def test_the_tool_follows_the_exits_of_the_subprocess_entries(source, expected):
    assert _hits(source) == expected


# 进程内的入口

_IN_PROCESS_CELLS = [
    pytest.param("""\
        from gherkai_cli import __main__ as m
        from _exits import logged_exit, raised_exit


        def test_a():
            got = raised_exit(m.main, ["run", "x.feature"])
            assert "plan" in got.err
            assert got.value.message == "not about the record"
            stopped = raised_exit(m.main, ["run"], interrupt=True)
            assert stopped.out.startswith("{")
            seen = logged_exit(print, "x")
            assert seen.logged[0] == ("WARNING", "gherkai_core.retrying", "重试", None)
            assert len(logged_exit(print, "x").logged) == 1
        """, [_hit(7, "exit-partial", 'assert "plan" in got.err'),
              _hit(8, "exit-partial", 'assert got.value.message == "not about the record"'),
              _hit(10, "exit-partial", 'assert stopped.out.startswith("{")'),
              _hit(12, "exit-partial", 'assert seen.logged[0] == ("WARNING", "gherkai_core.retrying", "重试", None)'),
              _hit(13, "exit-partial", 'assert len(logged_exit(print, "x").logged) == 1')],
        id="exit-partial-of-the-exits-of-raised-exit-and-logged-exit"),
    pytest.param("""\
        from gherkai_cli import __main__ as m
        from gherkai_worker_novaact import run_scope as rs
        from _exits import CallExit, LoggedBy, LoggedExit, Raised, json_doc, logged_exit, raised_exit


        def test_a(job_line):
            assert raised_exit(m.main, ["run", "x.feature"]) == CallExit(Raised(ValueError, "x"), "", "plan\\n")
            got = raised_exit(m.main, ["run", "--json"], interrupt=True)
            assert (got.value, json_doc(got.out), got.err) == (Raised(KeyboardInterrupt, ""), {"status": "passed"}, "")
            assert raised_exit(rs.main, [], stdin=job_line) == CallExit(0, "", "")
            seen = logged_exit(print, "x")
            assert seen == LoggedExit(None, "x\\n", "", [LoggedBy("WARNING", "gherkai_core.retrying", "重试", None)])
            assert (seen.value, seen.out, seen.err, seen.logged) == (None, "x\\n", "", [])
            assert seen.value.error.__cause__ is None
        """, [], id="entry-main-and-exit-partial-pass-mains-handed-to-raised-exit-and-whole-exits-of-both"),
    pytest.param("""\
        from _exits import call_exit, cli_exit, fields_of, frames_elided, lambda_exit


        def test_a(handler, load):
            got = cli_exit(["status"])
            assert frames_elided(got.err).startswith("Traceback")
            assert "ValueError: x" in frames_elided(got.err)
            assert frames_elided(lambda_exit(handler, {}, None).out)[0] == "skip"
            state = call_exit(load).value
            assert fields_of(state)["status"] == "passed"
        """, [_hit(6, "exit-partial", 'assert frames_elided(got.err).startswith("Traceback")'),
              _hit(7, "exit-partial", 'assert "ValueError: x" in frames_elided(got.err)'),
              _hit(8, "exit-partial", 'assert frames_elided(lambda_exit(handler, {}, None).out)[0] == "skip"'),
              _hit(10, "exit-partial", 'assert fields_of(state)["status"] == "passed"')],
        id="exit-partial-of-what-frames-elided-and-fields-of-read"),
    pytest.param("""\
        from _exits import call_exit, cli_exit, fields_of, frames_elided, lambda_exit, typed


        def test_a(handler, load):
            got = cli_exit(["status"])
            assert (got.code, got.out, frames_elided(got.err)) == (
                1, "", "Traceback (most recent call last):\\n  <各帧>\\nValueError: x\\n")
            run = lambda_exit(handler, {}, None)
            assert (run.value, frames_elided(run.out), run.err, run.logged) == (None, ["skip"], [], [])
            assert typed(fields_of(call_exit(load).value)) == {"ui_kind": "web", "platform": None}
            assert frames_elided("Traceback (most recent call last):")[0] == "T"
        """, [], id="exit-partial-and-expected-dataclass-pass-whole-reads-of-frames-elided-and-fields-of"),
    pytest.param("""\
        from _exits import call_exit, fields_of as fields, typed
        from gherkai_core.model import Target


        def test_a(load):
            assert typed(fields(call_exit(load).value)) == typed(fields(Target("phone")))
            assert typed(fields(call_exit(load).value)) == {"inner": fields(Target(device="phone"))}
            assert typed(fields(call_exit(load).value)) == fields(Target(device="phone", ui_kind="app", app=None))
        """, [_hit(6, "expected-dataclass", 'assert typed(fields(call_exit(load).value)) == typed(fields(Target("phone")))'),
              _hit(7, "expected-dataclass",
                   'assert typed(fields(call_exit(load).value)) == {"inner": fields(Target(device="phone"))}')],
        id="expected-dataclass-sees-the-construction-fields-of-reads-on-the-expected-side"),
]


@pytest.mark.parametrize("source, expected", _IN_PROCESS_CELLS)
def test_the_in_process_entries_and_readers_are_traced_like_the_other_shared_helpers(source, expected):
    """`raised_exit`、`logged_exit` 的出口与 `frames_elided`、`fields_of` 读出的值同别的共用入口与读法一样追踪：只比一部分的报出，整份比
    的放行；交给 `raised_exit` 的 main 不是调用，不报 entry-main；`fields_of` 读出的字典对着字面量，期望里没有生产数据类；期望一侧写成
    `fields_of(生产数据类(…))` 时经过它看到里面的构造，照 expected-dataclass 的规则报出。"""
    assert _hits(source) == expected
