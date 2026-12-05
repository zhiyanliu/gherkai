"""`_exits.py` 里各个辅助自身的用例：每个辅助取回的是整份出口，少取一个输出流、丢掉或筛掉一行、合并两格、弄错层级，这里的用例都会失败。
表格与树用 `textui` 实际渲染出的文字来解析（各种宽度、折行列、全角字符、空表、多行标签）。"""
from __future__ import annotations

import logging
import os
import sys

import pytest

import gherkai_cli.__main__ as cli_main
from gherkai_runtime import textui
from gherkai_runtime.textui import TreeNode, render_table, render_tree

from _exits import (AwsRequest, Exit, FileOpen, LambdaExit, Logged, Raised, Table, Tree, WorkerExit, aws_requests, cli_exit,
                    installed_as, json_doc, json_lines, lambda_exit, novaact_worker_exit, opened_files, outcome, parse_output,
                    parse_table, parse_tree, process_exit, worker_env)


# ── 导入 ──────────────────────────────────────────────────────────────────────

def test_importing_the_helpers_does_not_import_any_gherkai_package():
    """core 与 runtime 的测试也经 sys.path 导入这个文件：导入它本身不连带导入 CLI 或别的包，各包在用到它的函数里才导入。"""
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import _exits; "
            "print(sorted(m for m in sys.modules if m.split('.')[0] in ('gherkai_cli', 'gherkai_core', 'gherkai_runtime', 'rich')))")
    tests_dir = os.path.dirname(os.path.abspath(__file__))
    assert process_exit([sys.executable, "-c", code, tests_dir]) == WorkerExit(0, "[]\n", "")


# ── 命令行 ────────────────────────────────────────────────────────────────────

def _fake_main(monkeypatch, body):
    monkeypatch.setattr(cli_main, "main", body)


def test_cli_exit_takes_the_code_and_both_streams_of_this_call_only(monkeypatch, capsys):
    """退出码、整个标准输出与整个标准错误各自取回；调用之前已捕获的输出不计入。"""
    def main(argv):
        print("第一行")
        print("")
        sys.stderr.write("说明一\n说明二\n")
        print(" ".join(argv))
        return 3

    _fake_main(monkeypatch, main)
    print("准备阶段的输出")
    sys.stderr.write("准备阶段的说明\n")
    assert cli_exit(capsys, ["status", "r1"]) == Exit(3, "第一行\n\nstatus r1\n", "说明一\n说明二\n")


@pytest.mark.parametrize("raised, expected", [
    (SystemExit(2), Exit(2, "", "usage: gherkai\n")),
    (SystemExit(0), Exit(0, "", "usage: gherkai\n")),
    (SystemExit(None), Exit(0, "", "usage: gherkai\n")),
    (SystemExit("没有这个命令"), Exit(1, "", "usage: gherkai\n没有这个命令\n")),
], ids=["code-2", "code-0", "code-none", "code-text"])
def test_cli_exit_turns_system_exit_into_the_exit_code_of_a_real_process(monkeypatch, capsys, raised, expected):
    """argparse 以 SystemExit 结束：按真实进程的规则折成退出码，文字形态的退出值写到标准错误、退出码 1。"""
    def main(argv):
        sys.stderr.write("usage: gherkai\n")
        raise raised

    _fake_main(monkeypatch, main)
    assert cli_exit(capsys, ["--bad"]) == expected


def test_cli_exit_treats_a_none_return_like_sys_exit(monkeypatch, capsys):
    _fake_main(monkeypatch, lambda argv: None)
    assert cli_exit(capsys, []) == Exit(0, "", "")


def test_cli_exit_lets_other_exceptions_fail_the_test(monkeypatch, capsys):
    def main(argv):
        raise KeyError("x")

    _fake_main(monkeypatch, main)
    with pytest.raises(KeyError):
        cli_exit(capsys, [])


def test_cli_exit_writes_warning_records_to_stderr_as_a_real_cli_process_does(monkeypatch, capsys):
    """真实的 CLI 进程不配置日志：WARNING 及以上、沿 logger 链找不到处理器的记录写到标准错误（只写消息），INFO 不写；链上有处理器的
    logger（botocore 自己挂空处理器）在真实进程里不写，这里同样不写。"""
    noisy = logging.getLogger("test_exits.with_handler")
    monkeypatch.setattr(noisy, "handlers", [logging.NullHandler()])

    def main(argv):
        logging.getLogger("gherkai_core.test_exits").warning("重试第 %d 次", 1)
        logging.getLogger("gherkai_core.test_exits").info("不写")
        noisy.warning("也不写")
        print("结果")
        return 0

    _fake_main(monkeypatch, main)
    assert cli_exit(capsys, []) == Exit(0, "结果\n", "重试第 1 次\n")


def test_installed_as_sets_the_release_in_the_package_metadata_and_leaves_other_packages_alone(monkeypatch):
    """定下的发行版本在包元数据这一层生效：查 gherkai 得到它，为 None 时查 gherkai 抛出 PackageNotFoundError；查别的包仍是真实的版本。"""
    import importlib.metadata as metadata

    real_pytest = metadata.version("pytest")
    installed_as(monkeypatch, "1.5.0")
    assert (metadata.version("gherkai"), metadata.version("pytest")) == ("1.5.0", real_pytest)
    installed_as(monkeypatch, None)
    assert (outcome(metadata.version, "gherkai"), metadata.version("pytest")) == (
        Raised(metadata.PackageNotFoundError, "No package metadata was found for gherkai"), real_pytest)


def test_cli_exit_enters_the_real_main(capsys):
    """从真实的 main 进入：run 在命令行上给出云端后端时以退出码 2 结束、只在标准错误说一句。"""
    assert cli_exit(capsys, ["run", "x.feature", "--backend", "cloud"]) == Exit(
        2, "", "gherkai run 只在本机执行，不支持云端后端（--backend 给出的是 cloud）：要在云端后端执行，请用 gherkai submit --backend cloud "
               "提交（按要提交到的后端给出 --prefix、--region 与 --profile），再用提交成功时给出的 status 命令查看进度。\n")


# ── 公开函数与 Lambda ────────────────────────────────────────────────────────

class _Narrower(ValueError):
    pass


def _raise(exc):
    raise exc


def test_outcome_gives_the_value_or_the_exact_exception_and_its_sentence():
    assert outcome(lambda a, b=1: a + b, 2, b=3) == 5
    assert outcome(_raise, ValueError("协议版本 2.0 不是整数")) == Raised(ValueError, "协议版本 2.0 不是整数")
    assert outcome(_raise, _Narrower("同一句")) != Raised(ValueError, "同一句")  # 子类不算同一种异常
    with pytest.raises(KeyboardInterrupt):
        outcome(_raise, KeyboardInterrupt())


def test_lambda_exit_keeps_every_line_of_both_streams_and_the_return_value(capsys):
    """标准输出与标准错误的每一行都留下（含空行），只按 \\n 切行；调用之前的输出不计入。"""
    def handler(event, context):
        print(f"skip: run {event['run_id']} 读不出")
        print("")
        print("第三行\r仍是第三行 也是")
        print("告警", file=sys.stderr)
        return {"ok": True, "runs": [event["run_id"]]}

    print("准备阶段")
    assert lambda_exit(capsys, handler, {"run_id": "run-1"}, None) == LambdaExit(
        {"ok": True, "runs": ["run-1"]}, ["skip: run run-1 读不出", "", "第三行\r仍是第三行 也是"], ["告警"], [])


def test_lambda_exit_records_a_raised_exception_and_the_lines_before_it(capsys):
    def handler(event, context):
        print("开始")
        raise RuntimeError("这条记录处理失败")

    assert lambda_exit(capsys, handler, {}, None) == LambdaExit(Raised(RuntimeError, "这条记录处理失败"), ["开始"], [], [])


def test_lambda_exit_records_warning_log_records_with_their_exception(capsys):
    """到达根 logger 的 WARNING 及以上记录按要素记下（级别、消息、异常）；INFO 不记，与 Lambda 运行时缺省的级别相同。"""
    def handler(event, context):
        log = logging.getLogger("gherkai_core.test_exits")
        log.info("不记")
        try:
            raise OSError("拒绝访问")
        except OSError:
            log.warning("报告没有生成：run=%s", "run-1", exc_info=True)
        log.error("第二条")
        return None

    assert lambda_exit(capsys, handler, {}, None) == LambdaExit(None, [], [], [
        Logged("WARNING", "报告没有生成：run=run-1", Raised(OSError, "拒绝访问")), Logged("ERROR", "第二条", None)])


# ── worker 子进程 ────────────────────────────────────────────────────────────

_ECHO = ("import os, sys; data = sys.stdin.buffer.read(); sys.stdout.buffer.write(data); "
         "sys.stderr.write(repr(os.environ.get('RUN_ID')) + '|' + repr(os.environ.get('AWS_REGION')) + '\\n'); sys.exit(3)")


def test_process_exit_feeds_stdin_and_env_and_takes_both_streams():
    env = worker_env(RUN_ID="run-1")
    assert process_exit([sys.executable, "-c", _ECHO], stdin="第一行\n第二行", env=env) == WorkerExit(
        3, "第一行\n第二行", "'run-1'|None\n")
    assert process_exit([sys.executable, "-c", _ECHO], stdin=b"\xe4\xb8\x80\n", env=env) == WorkerExit(3, "一\n", "'run-1'|None\n")


def test_process_exit_gives_an_empty_stdin_and_only_the_listed_variables_when_none_are_given(monkeypatch):
    """不给 stdin 时子进程读到的是空输入；不给 env 时用 worker_env()，测试进程里设着的 RUN_ID 与 AWS_REGION 不传下去。"""
    monkeypatch.setenv("RUN_ID", "from-the-test-process")
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    assert process_exit([sys.executable, "-c", _ECHO]) == WorkerExit(3, "", "None|None\n")


def test_worker_env_keeps_only_the_listed_variables_and_the_extras(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    monkeypatch.setenv("LANG", "C.UTF-8")
    env = worker_env(RUN_ID="run-1", LANG=None)
    assert "AWS_REGION" not in env and "LANG" not in env
    assert (env["RUN_ID"], env["AWS_EC2_METADATA_DISABLED"], env["PATH"]) == ("run-1", "true", os.environ["PATH"])
    assert set(env) <= {"PATH", "PYTHONPATH", "PYTHONHOME", "HOME", "TMPDIR", "SYSTEMROOT", "VIRTUAL_ENV", "RUN_ID",
                        "AWS_EC2_METADATA_DISABLED"}


_NOT_AN_OBJECT = "交给这个 worker 的 job 不是 JSON 对象，读不出它的 worker 协议版本，这个 worker 是 2，没有执行这个 job。"


def test_novaact_worker_exit_runs_the_real_worker():
    """真实的 Nova Act worker：空的 stdin 得到一条拒绝事件（标准输出）与一行诊断（标准错误）；匹配查询的输入不合形态时以 2 退出、
    标准输出为空。"""
    assert novaact_worker_exit() == WorkerExit(
        0, '{"type": "scope_done", "scopeId": "unknown", "status": "error", "errorType": "precheck_failed", '
           f'"message": "{_NOT_AN_OBJECT}"}}\n', f"worker: precheck failed — {_NOT_AN_OBJECT}\n")
    assert novaact_worker_exit("--match-steps", stdin="{}") == WorkerExit(
        2, "", "worker: 匹配查询的输入不合这个 worker 的 worker 协议版本 2 的形态，没有回答。\n")


def test_json_lines_reads_every_line_and_rejects_what_is_not_one_json_value_per_line():
    assert json_lines("") == []
    assert json_lines('{"a": 1}\n[2]\n') == [{"a": 1}, [2]]
    for text in ('{"a": 1}\n\n[2]\n', '{"a": 1}\nhello\n', '{"a": 1}', '{"a": NaN}\n', '{"a": 1, "b": {"c": 2, "c": 3}}\n'):
        with pytest.raises(ValueError):
            json_lines(text)


_DOC = {"run_id": "r1", "说明": "一句\n第二行", "n": [1, 2.5, None, True, {}], "空": []}
_DOC_TEXT = ('{\n  "run_id": "r1",\n  "说明": "一句\\n第二行",\n  "n": [\n    1,\n    2.5,\n    null,\n    true,\n    {}\n  ],\n'
             '  "空": []\n}\n')


@pytest.mark.parametrize("text", [
    _DOC_TEXT + "\n", "\n" + _DOC_TEXT, _DOC_TEXT[:-1], " " + _DOC_TEXT, _DOC_TEXT + _DOC_TEXT,
    _DOC_TEXT.replace("  ", "    "), _DOC_TEXT.replace("说明", "\\u8bf4\\u660e"), _DOC_TEXT.replace("\n", "\r\n"),
    '{\n  "run_id": "bogus",\n' + _DOC_TEXT[2:], _DOC_TEXT.replace("2.5", "NaN"),
], ids=["blank-line-after", "blank-line-before", "no-final-newline", "space-before", "two-documents", "four-space-indent",
        "escaped-non-ascii", "crlf", "repeated-key", "nan"])
def test_json_doc_rejects_any_other_writing_of_the_document(text):
    """--json 的标准输出须恰是一份标准 JSON 文档、按 CLI 的写法写出：前后多一个空行或空格、少了末尾的换行、两份相接、另一种缩进、把非
    ASCII 字符写成转义、换行写成 CRLF、同一个对象里重复的键、NaN，都抛出 ValueError。"""
    with pytest.raises(ValueError):
        json_doc(text)


def test_json_doc_reads_the_document_written_as_the_cli_writes_it():
    """按 CLI 的写法写出的文档读回原值；对象里键的先后不在比较之内，另一种键序按同样写法写出时读出的值与期望相等。"""
    assert json_doc(_DOC_TEXT) == _DOC
    assert json_doc('{\n  "b": 1,\n  "a": 2\n}\n') == {"a": 2, "b": 1}


# ── 调用的边界 ────────────────────────────────────────────────────────────────

def test_aws_requests_records_every_request_in_order_with_its_parameters(monkeypatch):
    import boto3
    from moto import mock_aws

    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="bkt-1")
        requests = aws_requests(monkeypatch)
        s3.put_object(Bucket="bkt-1", Key="k", Body=b"x")
        s3.get_object(Bucket="bkt-1", Key="k")
        boto3.resource("dynamodb", region_name="us-east-1").Table("t").meta.client.list_tables()
        seen = list(requests)
    assert seen == [AwsRequest("s3", "PutObject", {"Bucket": "bkt-1", "Key": "k", "Body": b"x"}),
                    AwsRequest("s3", "GetObject", {"Bucket": "bkt-1", "Key": "k"}), AwsRequest("dynamodb", "ListTables", {})]


def test_opened_files_records_every_open_under_the_root_with_how_it_was_opened(tmp_path):
    import sqlite3
    import threading

    root, outside = tmp_path / "reports", tmp_path / "elsewhere"
    (root / "r1").mkdir(parents=True)
    outside.mkdir()
    (root / "r1" / "run_meta.json").write_text("{}", encoding="utf-8")
    with opened_files(root) as opens:
        (root / "r1" / "run_meta.json").read_text(encoding="utf-8")
        (root / "r1" / "run_state.json").write_bytes(b"{}")
        os.close(os.open(root / "r1", os.O_RDONLY))
        os.close(os.open(root / "r1" / ".lock", os.O_WRONLY | os.O_CREAT, 0o600))
        open(root / "r1" / "run_state.json", "r+b").close()
        sqlite3.connect(str(root / "r1" / "events.db")).close()
        sqlite3.connect(f"{(root / 'r1' / 'events.db').as_uri()}?mode=ro", uri=True).close()
        (outside / "x").write_text("不在观察的目录里", encoding="utf-8")
        worker = threading.Thread(target=lambda: (root / "r1" / "run_meta.json").read_bytes())
        worker.start()
        worker.join()
    (root / "r1" / "run_meta.json").read_text(encoding="utf-8")  # with 块之后的打开不记
    assert opens == [FileOpen("r1/run_meta.json", "r"), FileOpen("r1/run_state.json", "w"), FileOpen("r1", "r"),
                     FileOpen("r1/.lock", "w"), FileOpen("r1/run_state.json", "r+"),
                     FileOpen("r1/events.db", "sqlite"), FileOpen("r1/events.db", "sqlite?mode=ro"),
                     FileOpen("r1/run_meta.json", "r")]


# ── 表格与树 ──────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _plain_output(monkeypatch):
    monkeypatch.setattr(textui, "use_color", lambda: False)
    monkeypatch.setattr(textui, "output_width", lambda: textui.NO_WRAP_WIDTH)


_HINT = "未定位到 worker。装法：npm i -g @gherkai/worker-midscene（需 Node ≥ 22）；或用 env GHERKAI_WORKER_MIDSCENE_CMD 显式指向它"
_HEADERS = ["引擎", "状态", "拉起命令", "来源", "说明"]
_ROWS = [["novaact", "可用", "/opt/venv/bin/python -m gherkai_worker_novaact", "env", "-"],
         ["midscene", "未定位到", "-", "-", _HINT],
         ["第三个", "不可用", "node bin.mjs", "path", "报出的 worker 协议版本是 1，本 CLI 是 2" * 3]]


@pytest.mark.parametrize("width", [None, 250, 120, 90, 80, 75, 69, 60, 45])
def test_parse_table_gives_back_every_cell_at_any_width(width):
    """同一张表按不同宽度渲染（不折行、刚好放下、说明列与命令列折成几行）：解析出的表头与各格都与渲染的输入相同。"""
    text = render_table(_HEADERS, _ROWS, wrap=[2, 4], width=width)
    folded = (2, 4) if width is not None and width < 200 else ()
    if folded:
        assert len(text.splitlines()) > len(_ROWS) + 3, text  # 确实折了行
    assert parse_table(text, folded=folded) == Table(_HEADERS, _ROWS)


def test_a_folded_cell_equals_the_texts_that_fold_the_same_and_no_other():
    """折过行的格：折出同样各行的写法相等（「npm」恰好占满一行而后接空格，与没有空格的长词折断看不出差别），看得出差别的不等。"""
    text = render_table(["引擎", "说明"], [["midscene", "未定位到 worker。装法：npm i -g x"]], wrap=[1], width=32)
    [[_, cell]] = parse_table(text, folded=(1,)).rows
    assert cell.fragments == ("未定位到", "worker。装法：npm", "i -g x"), text
    assert cell == "未定位到 worker。装法：npm i -g x" and cell == "未定位到 worker。装法：npmi -g x"
    assert cell != "未定位到 worker。装法：npm -g x" and cell != "未定位到 worker。装法：npm i -g y"
    assert cell != "未定位到 worker。装法：npm i-g x" and cell != "未定位到worker。装法：npm i -g x"  # 不在折行处的空格照样要相同


def test_parse_table_folds_back_full_width_text_without_spaces():
    text = render_table(["scope_id", "说明"], [["s1", "很长的说明" * 12], ["s2", "短"]], wrap=[1], width=50)
    assert parse_table(text, folded=(1,)) == Table(["scope_id", "说明"], [["s1", "很长的说明" * 12], ["s2", "短"]])


def test_parse_table_keeps_line_breaks_inside_a_cell_and_shows_none_as_a_dash():
    rows = [["r1", "第一行\n第二行", None], ["r2", "", "x\n\ny"]]
    assert parse_table(render_table(["run_id", "提示", "其它"], rows)) == Table(
        ["run_id", "提示", "其它"], [["r1", "第一行\n第二行", "-"], ["r2", "", "x\n\ny"]])


def test_parse_table_of_an_empty_table_has_no_rows():
    assert parse_table(render_table(["数据版本", "后端", "本次"], [])) == Table(["数据版本", "后端", "本次"], [])


def test_parse_table_tells_cells_apart_that_differ_only_in_one_column():
    one = parse_table(render_table(["a", "b", "c"], [["x", "yz", ""]]))
    assert one == Table(["a", "b", "c"], [["x", "yz", ""]])
    assert one != Table(["a", "b", "c"], [["x", "y", "z"]]) and one != Table(["a", "b"], [["x", "yz"]])


@pytest.mark.parametrize("text", [
    "\x1b[31m╭───╮\x1b[0m",
    "plain text",
    "╭───┬───╮\n│ a │ b │\n├───┼───┤\n│ x   y │\n╰───┴───╯",
    "╭───┬───╮\n│ a │ b │\n├───┼───┤\n│   │ y │\n╰───┴───╯",
])
def test_parse_table_rejects_text_that_is_not_a_plain_table(text):
    with pytest.raises(ValueError):
        parse_table(text)


def _sample_tree() -> TreeNode:
    root = TreeNode("run r1: aborted")
    job = root.add("job a  ✗ aborted")
    scenario = job.add("scenario 登录 (features/a.feature:3)")
    scenario.add("step 1 When 打开首页\n原因：页面没有响应")
    scenario.add("step 2 Then 看到标题")
    job.add("会话 sess-1\n  已停止")
    root.add("job b").add("    以空格开头的标签")
    return root


_SAMPLE_NODES = [(0, "run r1: aborted"), (1, "job a  ✗ aborted"), (2, "scenario 登录 (features/a.feature:3)"),
                 (3, "step 1 When 打开首页\n原因：页面没有响应"), (3, "step 2 Then 看到标题"), (2, "会话 sess-1\n  已停止"),
                 (1, "job b"), (2, "    以空格开头的标签")]


def test_parse_tree_gives_back_every_node_with_its_level():
    assert parse_tree(render_tree(_sample_tree())) == Tree(_SAMPLE_NODES)


def test_parse_tree_tells_a_child_from_a_sibling():
    flat = TreeNode("root")
    flat.add("a")
    flat.add("b")
    nested = TreeNode("root")
    nested.add("a").add("b")
    assert parse_tree(render_tree(flat)) == Tree([(0, "root"), (1, "a"), (1, "b")])
    assert parse_tree(render_tree(nested)) == Tree([(0, "root"), (1, "a"), (2, "b")])


@pytest.mark.parametrize("text", ["├── a", "root\n│       └── too deep", "root\n├── a\nplain"])
def test_parse_tree_rejects_text_that_is_not_a_tree(text):
    with pytest.raises(ValueError):
        parse_tree(text)


def test_parse_output_keeps_every_line_around_tables_and_trees():
    """一段输出里的文字行（含空行）、表格与树各成一段，次序不变；没有子节点的树就是一行文字。"""
    out = ("本机各引擎能否使用：\n" + render_table(["引擎", "状态"], [["novaact", "可用"]]) + "\n\n"
           + render_tree(_sample_tree()) + "\n" + render_tree(TreeNode("只有根")) + "\n末行\n")
    assert parse_output(out) == ["本机各引擎能否使用：", Table(["引擎", "状态"], [["novaact", "可用"]]), "", Tree(_SAMPLE_NODES),
                                 "只有根", "末行"]
    assert parse_output("") == []


def test_parse_output_rejects_output_without_a_final_newline():
    with pytest.raises(ValueError):
        parse_output("末行没有换行")
