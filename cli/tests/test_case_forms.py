"""查用例写法的工具（cli/tests/_case_forms.py）的用例与它在全仓上的护栏。

工具自己的用例：每条规则各有报出的样例与放行的样例（相近而合乎形态的写法、不是 Exception 子类的类、输入一侧的同名写法），每格一条，
期望是整份命中清单的字面量；样例逐个用到工具里各张名单的每一项（取一部分的方法与函数、改写与切开的写法、共用入口与它们的字段、
读出口的共用辅助、记下调用与文件操作的共用辅助、夹具、子进程的写法、打开方式、期望一侧经过的包装、钉住常量的写法）。工具里的几张表
（共用入口、读出口与读文件的共用辅助、记下调用与文件操作的共用辅助、worker 的入口函数、仓库路径常量、测试目录、Lambda 的入口、规则）
与字面量整份相等；共用入口的各字段另与辅助返回的出口类型的字段对照，各表点名的 `_exits` 辅助都在它的 `__all__` 里。命令行经真实
子进程（`process_exit`）执行，出口整份比对：仓库之外的文件直接给出；仓库里的文件、目录的展开、登记的例外与别的测试文件里的钉法，在临时目录里搭一个仓库的
缩影（工具的副本、指回本仓库的生产包、git 工作区）执行，样例的内容由用例写定。

全仓一条：五个 Python 测试目录里 git 列出的每个 Python 文件（测试文件、辅助模块、conftest 与交给子进程执行的脚本），命中数与「尚有
旧写法」的登记表 cli/tests/case_forms_pending.txt 逐文件、逐规则相等（不看登记的例外）。不在表里的文件与规则必须没有命中；表里的数只许降：少于登记时失败，说明里写把登记改成多少，多于登记时
失败，说明里列出这个文件这条规则现在的各处命中。表由工具的 `--summary` 生成，生成的命令写在表开头的说明里，有一条用例照原样执行它。
清理期间这张表是工作面，清到一行不剩时把表连同这一段说明删去，这一条改为全部测试文件零命中。登记的例外各自还要有命中，没有了即
失败：理由已不成立的登记要删去。
"""
from __future__ import annotations

import ast
import re
import shlex
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import _exits
from _case_forms import (LAMBDA_HANDLERS, PRODUCTION_PACKAGES, REGISTERED, REPO_PATHS, RULES, SHARED_ENTRIES, SHARED_READERS,
                         SHARED_RECORDERS, TEST_DIRS, WORKER_MAINS, _TRANSPARENT_CALLS, Hit, against_table, files_to_check,
                         read_sources, read_table, repo_python_files, scan, stale_registrations, summary_lines, unregistered)
from _exits import Raised, WorkerExit, json_doc, outcome, process_exit

REPO = Path(__file__).resolve().parents[2]
TOOL = REPO / "cli" / "tests" / "_case_forms.py"
TABLE = REPO / "cli" / "tests" / "case_forms_pending.txt"
SAMPLE = "sample/test_sample.py"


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
        "_exits.process_exit": ("code", "out", "err"),
        "_exits.novaact_worker_exit": ("code", "out", "err"),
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
    """工具各张表里点名的 `_exits` 辅助（共用入口、读出口与读文件的、记下调用与文件操作的、期望一侧经过的）都在它的 `__all__` 里：
    辅助改名或删去时表跟着改。"""
    named = [*SHARED_ENTRIES, *SHARED_READERS, *SHARED_RECORDERS, *_TRANSPARENT_CALLS]
    assert [name for name in named if name.startswith("_exits.") and name.split(".")[1] not in _exits.__all__] == []


def test_the_shared_readers_table():
    assert SHARED_READERS == {"_exits.json_doc": "json", "_exits.json_lines": "json", "_exits.tree": "snapshot"}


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
        "entry-main": "直接调用命令行的 main（gherkai_cli.__main__.main），不经 cli_exit",
        "entry-worker-main": "直接调用 Nova Act worker 的入口函数（gherkai_worker_novaact 的 main），不经 main_exit 或 "
                             "novaact_worker_exit",
        "entry-lambda": "直接调用 Lambda 的 handler，不经 lambda_exit",
        "entry-readouterr": "读 capsys、capfd 的 readouterr()，不经共用入口取两条流",
        "entry-subprocess": "用 subprocess.run、check_output 自己取子进程的输出，不经 process_exit",
        "entry-popen": "用 subprocess.Popen 经管道取子进程的输出",
        "exit-partial": "共用入口的出口或记下的调用与文件操作只比了一部分：in、startswith、count、len、re、取下标、切片或属性、"
                        "筛选、strip 之后再比",
        "raises": "用 pytest.raises 核 Exception 的子类，不经 outcome(...) == Raised(确切的类型, 整句)",
        "json-loads": "用 json.loads、json.load 读共用入口的输出或读回的文件，不经 json_doc（读回的文件给 end=\"\"）、json_lines",
        "read-text": "以文本方式读文件（read_text、文本方式的 open），不取字节按 UTF-8 严格解码（read_bytes().decode(\"utf-8\")，"
                     "或 tree 的条目的 data）",
        "expected-dataclass": "期望里构造的生产数据类带位置参数，或没有按关键字列全 init 的各字段",
        "expected-constant": "期望里用到的生产常量，全部测试里没有一条断言拿它与字面量整份相等",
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
              _hit(16, "entry-lambda", 'observe({"detail": {}}, None)')],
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
])
def test_read_table_rejects_lines_out_of_form(text, message):
    assert outcome(read_table, text) == Raised(ValueError, message)


@pytest.mark.parametrize("table, expected", [
    pytest.param({("cli/tests/test_a.py", "raises"): 2, ("cli/tests/test_a.py", "read-text"): 1}, [], id="equal"),
    pytest.param({("cli/tests/test_a.py", "raises"): 3, ("cli/tests/test_a.py", "read-text"): 1},
                 ["cli/tests/test_a.py 的 raises 现在有 2 处，登记表写的是 3：把登记改成 2"], id="fewer"),
    pytest.param({("cli/tests/test_a.py", "raises"): 2, ("cli/tests/test_a.py", "read-text"): 1,
                  ("cli/tests/test_b.py", "raises"): 4},
                 ["cli/tests/test_b.py 的 raises 现在有 0 处，登记表写的是 4：把登记改成 0，即删去这一行"], id="none-left"),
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


def _miniature(tmp_path: Path, files: dict[str, str], *, tracked: tuple[str, ...] = (), git: bool = True) -> Path:
    """在 tmp_path 下搭一个仓库的缩影，给出它的根目录：工具的副本放在 cli/tests 下（工具按自己所在的位置定仓库的根目录），生产包的
    目录以符号链接指回本仓库，files 是相对路径到文本。git 为真时建 git 工作区，tracked 列出的文件加进索引，其余是还没有跟踪的。"""
    root = (tmp_path / "repo").resolve()
    (root / "cli" / "tests").mkdir(parents=True)
    (root / "cli" / "tests" / "_case_forms.py").write_bytes(TOOL.read_bytes())
    for base in PRODUCTION_PACKAGES.values():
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


def test_the_generation_command_in_the_table_description_gives_the_lines_of_the_table():
    """表开头的说明里反引号括起的生成命令照原样执行（开头的 `uv run python` 换成执行测试的解释器），标准输出即表的各行。"""
    table = TABLE.read_bytes().decode("utf-8")
    lines = table.split("\n")
    commands = [c for line in lines if line.startswith("#") for c in re.findall(r"`([^`]+)`", line)]
    assert commands == ["uv run python cli/tests/_case_forms.py --summary cli/tests core/tests runtime/tests deploy_aws/tests "
                        "engines/novaact/tests"]
    listed = "".join(f"{line}\n" for line in lines if line and not line.startswith("#"))
    assert process_exit([sys.executable, *shlex.split(commands[0])[3:]], cwd=REPO) == WorkerExit(
        1 if listed else 0, listed, "")


# ── 全仓 ──────────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def repository_hits() -> list[Hit]:
    """五个测试目录里每个 Python 文件的全部命中（不看登记的例外）。"""
    return scan(read_sources(files_to_check([str(REPO / d) for d in TEST_DIRS])), read_sources(repo_python_files()))


def test_the_old_forms_left_in_each_test_file_are_the_ones_the_table_lists(repository_hits):
    table = read_table(TABLE.read_bytes().decode("utf-8"))
    assert against_table(unregistered(repository_hits), table) == []


def test_every_registered_exception_still_has_hits(repository_hits):
    assert stale_registrations(repository_hits) == []
