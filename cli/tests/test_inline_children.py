"""`_inline_children.py`（submit 启动的两种后台进程的线程替身）自身的用例：从 `inline_children` 夹具或直接构造的 `InlineChildren`
进入，本机或云端 submit 经 `cli_exit` 执行，整份比对 submit 的出口、后台进程的退出码与写下的日志的全部字节、让用例失败时的整句。

本机 submit 的用例都用同一份输入：demo.feature（一个场景、一步），定位链给出 novaact 与 midscene；推进或后台推进进程的主体由用例换掉，
不起 worker。让用例失败的几种情形不经 `inline_children` 夹具（它在收尾时失败，用例取不到那一句）：用例经这里的 `children` 夹具直接
构造 `InlineChildren`，自己调用收尾的检查，夹具在用例结束时关闭它。
"""
from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import gherkai_cli.__main__ as cli_main
from gherkai_cli import console
from gherkai_runtime import detached

from _exits import (CallExit, Exit, File, Raised, Spawn, call_exit, cli_exit, matching, matching_text, outcome, spawns, tree,
                    typed)
from _inline_children import InlineChildren, background_entry, daemon_logs, inline_children  # noqa: F401 —— 夹具

_PLAN = "plan: 1 job(s)  (default_engine=novaact)\n"
# 云端 submit 在计划之后给出的 variant 一行（`test_backend_cloud._patch_cloud_handles` 的替身解析出的那一个）
_CLOUD_PLAN = _PLAN + ("novaact: variant base · digest sha256:abababababab · revision arn:aws:ecs:us-east-1:111122223333:"
                       "task-definition/gherkai-novaact-worker:7\n")
# 后台推进进程在回报之前退出时 submit 的那一句（报告目录取解析之后的绝对路径）
_ADVANCER_EXITED = ("后台推进进程在给出提交结果之前退出了，提交没有完成；它退出之前如果有输出，原因在上面。它退出之前可能已经建立了这个 run："
                    "可以用 gherkai settle-runs --backend local --report-dir {reports} 把执行它的进程已不在的 run 记为已结束，同时清理建立 run "
                    "时中断留下的暂存目录。处理好原因之后请重新提交。\n")
_WORKER_REFUSED = "替身不起 worker：请把推进换成记录调用的函数（收到 {argv!r}）"


def _local_submit(tmp_path: Path, monkeypatch) -> tuple[Exit, Path]:
    """本机 submit demo.feature（报告目录在 tmp_path/reports），返回 submit 的出口与报告目录。"""
    from test_backend_cloud import _write_feature
    from test_main import _fake_locator

    _fake_locator(monkeypatch, available=("novaact", "midscene"))
    reports = tmp_path / "reports"
    return cli_exit(["submit", str(_write_feature(tmp_path)), "--report-dir", str(reports)]), reports


# run 标识：建立时刻接 6 位十六进制，每次不同，按要素比
_RUN_ID = r"\d{8}T\d{6}Z-[0-9a-f]{6}"
# 建成的云端 submit 的标准输出只有 run 标识一行。用例从这一行取 run 标识（去掉换行）代入其余的期望，标准错误与日志里的 run 标识与它是
# 同一个
_RUN_ID_LINE = matching_text(_RUN_ID + r"\n")


def _submitted_exit(run_id: str, reports: Path) -> Exit:
    return Exit(0, f"{run_id}\n", f"{_PLAN}已提交（本机后台推进中）。查进度：gherkai status {run_id} --backend local --report-dir "
                                  f"{reports.resolve()}\n")


def _submitted_run(got: Exit, reports: Path) -> str:
    """本机 submit 建成了 run：报告目录里只有这个 run 的目录，submit 的整份出口点名它。核过这两样之后交回 run 标识（取自报告目录），
    用例拿它读 run 目录里的文件。没有建成时，失败说明里是 submit 的整份出口与报告目录里的各项。"""
    listed = os.listdir(reports) if reports.is_dir() else []
    run_id = listed[0] if len(listed) == 1 else ""
    assert typed((got, listed)) == (_submitted_exit(run_id, reports), [matching_text(_RUN_ID)])
    return run_id


def _not_reporting(returned):
    """后台推进进程的主体：不回报、直接以 returned 结束（returned 是异常时抛出它）。"""
    def body(inp, *, report_fd, input_fd):
        if isinstance(returned, BaseException):
            raise returned
        return returned
    return body


def _in_a_thread(target) -> None:
    """在当前线程里起一个线程执行 target，等它结束。"""
    thread = threading.Thread(target=target)
    thread.start()
    thread.join()


def _failure(call, *args) -> str:
    """调用一次，它须以 `pytest.fail` 结束；返回那一句说明。"""
    with pytest.raises(pytest.fail.Exception) as failed:
        call(*args)
    return failed.value.msg


@pytest.fixture
def children(monkeypatch):
    """直接构造的 `InlineChildren`（不经夹具，收尾的检查由用例自己调用），用例结束时关闭。"""
    made = InlineChildren(monkeypatch)
    try:
        yield made
    finally:
        made.close()


# ── 改接之后写进日志的文字 ─────────────────────────────────────────────────────

def test_the_log_escapes_characters_the_background_process_cannot_write_and_advancing_goes_on(tmp_path, monkeypatch,
                                                                                            inline_children):
    """改接输出之后，推进往标准错误写 `x\\udcffy`、往标准输出写 `p\\udcffq`（不成对的代理项写不出）：替身照命令行入口进门的那一步把两条流
    设成写成转义，reconcile.log 里是两句的转义，推进照常结束，后台推进进程以 0 结束。"""
    def advance(advancer, meta, **kw):
        sys.stderr.write("x\udcffy\n")
        sys.stdout.write("p\udcffq\n")

    monkeypatch.setattr(detached, "advance_local_run", advance)
    got, reports = _local_submit(tmp_path, monkeypatch)
    inline_children.settle()
    run_id = _submitted_run(got, reports)
    child = inline_children.only()
    assert (child.returncode, child.error, tree(reports / run_id)["reconcile.log"]) == (0, None, File(b"x\\udcffy\np\\udcffq\n"))


def test_threads_the_advancer_starts_layer_by_layer_write_into_its_log(tmp_path, monkeypatch, inline_children):
    """改接输出之后，推进往标准错误写一句，再起一个线程；这个线程写一句，再起一个线程，后者写一句（带一个写不出的字符），各自等起的线程
    结束：三句都进 reconcile.log，最后一句照这个后台进程的流的设置写成转义；submit 的出口里没有它们。"""
    def started_by_the_advancer():
        sys.stderr.write("推进起的线程写的\n")
        _in_a_thread(lambda: sys.stderr.write("那个线程再起的线程写的\udcff\n"))

    def advance(advancer, meta, **kw):
        sys.stderr.write("推进线程自己写的\n")
        _in_a_thread(started_by_the_advancer)

    monkeypatch.setattr(detached, "advance_local_run", advance)
    got, reports = _local_submit(tmp_path, monkeypatch)
    inline_children.settle()
    run_id = _submitted_run(got, reports)
    assert (inline_children.only().returncode, tree(reports / run_id)["reconcile.log"]) == (
        0, File("推进线程自己写的\n推进起的线程写的\n那个线程再起的线程写的\\udcff\n".encode("utf-8")))


def test_a_thread_two_layers_below_the_advancer_reconfigures_the_streams_of_the_background_process(tmp_path, monkeypatch,
                                                                                                  inline_children):
    """推进起的线程再起一个线程，后者把标准输出改成把写不出的字符写成问号（`reconfigure(errors="replace")`）再写一句：改的是这个后台进程
    的标准输出，推进自己此后写的也照它写；reconcile.log 里两句都是问号。"""
    def advance(advancer, meta, **kw):
        def reconfigured():
            sys.stdout.reconfigure(errors="replace")
            sys.stdout.write("r\udcffs\n")
        _in_a_thread(lambda: _in_a_thread(reconfigured))
        sys.stdout.write("t\udcffu\n")

    monkeypatch.setattr(detached, "advance_local_run", advance)
    got, reports = _local_submit(tmp_path, monkeypatch)
    inline_children.settle()
    run_id = _submitted_run(got, reports)
    assert (inline_children.only().returncode, tree(reports / run_id)["reconcile.log"]) == (0, File(b"r?s\nt?u\n"))


def test_a_thread_still_running_after_the_entry_returns_writes_like_other_threads(tmp_path, monkeypatch, inline_children):
    """推进起一个守护线程，它等到后台推进进程的入口返回之后才往标准输出写一句：这时它照其余线程处理，那一句写到原来的流（这里是
    `call_exit` 的标准输出），不进已经关闭的 reconcile.log。"""
    go, wrote = threading.Event(), threading.Event()

    def late():
        go.wait(10)
        sys.stdout.write("入口返回之后写的\n")
        wrote.set()

    def advance(advancer, meta, **kw):
        threading.Thread(target=late, daemon=True).start()

    monkeypatch.setattr(detached, "advance_local_run", advance)
    got, reports = _local_submit(tmp_path, monkeypatch)
    inline_children.settle()
    run_id = _submitted_run(got, reports)
    late_exit = call_exit(lambda: (go.set(), wrote.wait(10))[1])
    assert (late_exit, tree(reports / run_id)["reconcile.log"]) == (CallExit(True, "入口返回之后写的\n", ""), File(b""))


def test_a_thread_outside_a_running_background_process_writes_and_reconfigures_its_own_streams(tmp_path, monkeypatch,
                                                                                               inline_children):
    """推进改接输出之后停住。用例经 `call_exit` 执行的函数先让推进把它自己的标准错误改成把写不出的字符写成问号（推进随后再次停住），
    再从自己起的线程（不属于任何后台进程）往标准错误写一句带写不出的字符的话，接着在这个线程里调用命令行入口进门的那一步、往标准输出
    写一句同样的话。两句都写到 `call_exit` 的流上：前一句照 `call_exit` 标准错误原来的设置写成转义（推进改的只是它自己的流），后一句
    照这个线程改过的标准输出写成转义。最后放行推进，它往标准错误写的一句照它自己的设置写成问号进 reconcile.log（用例的线程改的不作用
    在它上面）。"""
    reconfigure, reconfigured, go = threading.Event(), threading.Event(), threading.Event()

    def advance(advancer, meta, **kw):
        reconfigure.wait(10)
        sys.stderr.reconfigure(errors="replace")
        reconfigured.set()
        go.wait(10)
        sys.stderr.write("推进写的\udcff\n")

    def outside():
        sys.stderr.write("用例的线程写到标准错误的\udcff\n")
        console.escape_unencodable_output()
        sys.stdout.write("用例的线程写到标准输出的\udcff\n")

    def during():
        reconfigure.set()
        reached = reconfigured.wait(10)
        _in_a_thread(outside)
        return reached

    monkeypatch.setattr(detached, "advance_local_run", advance)
    got, reports = _local_submit(tmp_path, monkeypatch)
    during_exit = call_exit(during)
    go.set()
    inline_children.settle()
    run_id = _submitted_run(got, reports)
    assert (during_exit, inline_children.only().returncode, tree(reports / run_id)["reconcile.log"]) == (
        CallExit(True, "用例的线程写到标准输出的\\udcff\n", "用例的线程写到标准错误的\\udcff\n"), 0, File("推进写的?\n".encode("utf-8")))


# ── 改接之前写的字 ────────────────────────────────────────────────────────────

def test_a_thread_two_layers_below_the_background_process_writes_before_reporting_into_the_stderr_of_submit(
        tmp_path, monkeypatch, children):
    """后台推进进程线程在入口之前起一个线程，它再起一个线程 print 一句，各自等起的线程结束；主体随后不回报、以 0 结束：那一句进 submit 的
    标准错误，记作这个后台进程改接输出之前写的字，收尾的检查让用例失败。"""
    children.before_child = lambda child: _in_a_thread(lambda: _in_a_thread(lambda: print("后台进程起的线程再起的线程写的")))
    monkeypatch.setattr(cli_main, "_advance_submitted", _not_reporting(0))
    got, reports = _local_submit(tmp_path, monkeypatch)
    children.settle()
    child = children.only()
    assert (got, child.returncode, child.output_before_redirect, _failure(children.check_output_before_redirect)) == (
        Exit(2, "", f"{_PLAN}后台进程起的线程再起的线程写的\n" + _ADVANCER_EXITED.format(reports=reports.resolve())), 0,
        ["后台进程起的线程再起的线程写的", "\n"], "后台进程 _reconcile 在改接输出之前写了字：'后台进程起的线程再起的线程写的\\n'")


def test_writing_before_reporting_fails_the_case(tmp_path, monkeypatch, children):
    """后台推进进程线程在入口之前 print 一句，主体随后不回报、以 0 结束：那一句进 submit 的标准错误，收尾的检查让用例失败。"""
    children.before_child = lambda child: print("回报之前写的")
    monkeypatch.setattr(cli_main, "_advance_submitted", _not_reporting(0))
    got, reports = _local_submit(tmp_path, monkeypatch)
    children.settle()
    assert (got, children.only().returncode, _failure(children.check_output_before_redirect)) == (
        Exit(2, "", f"{_PLAN}回报之前写的\n" + _ADVANCER_EXITED.format(reports=reports.resolve())), 0,
        "后台进程 _reconcile 在改接输出之前写了字：'回报之前写的\\n'")


def test_an_entry_ending_with_system_exit_text_writes_the_text_before_reporting(tmp_path, monkeypatch, children):
    """主体以 `SystemExit("bye")` 结束：照 `sys.exit` 的规则退出码是 1，那段文字写到这个线程的标准错误（这时是 submit 的标准错误）；这是
    改接输出之前写的字，收尾的检查让用例失败。"""
    monkeypatch.setattr(cli_main, "_advance_submitted", _not_reporting(SystemExit("bye")))
    got, reports = _local_submit(tmp_path, monkeypatch)
    children.settle()
    child = children.only()
    assert (got, child.returncode, child.error, child.output_before_redirect,
            _failure(children.check_output_before_redirect)) == (
        Exit(2, "", f"{_PLAN}bye\n" + _ADVANCER_EXITED.format(reports=reports.resolve())), 1, None, ["bye\n"],
        "后台进程 _reconcile 在改接输出之前写了字：'bye\\n'")


# ── 退出码 ────────────────────────────────────────────────────────────────────

def test_the_exit_code_of_the_background_process_is_the_integer_its_entry_returns(tmp_path, monkeypatch, inline_children):
    """主体不回报、返回 3：后台推进进程的退出码是 3（照 `sys.exit` 的规则取入口的返回值），submit 说明后台推进进程在给出提交结果之前
    退出了。"""
    monkeypatch.setattr(cli_main, "_advance_submitted", _not_reporting(3))
    got, reports = _local_submit(tmp_path, monkeypatch)
    inline_children.settle()
    assert (got, inline_children.only().returncode) == (
        Exit(2, "", _PLAN + _ADVANCER_EXITED.format(reports=reports.resolve())), 3)


# ── 崩溃 ──────────────────────────────────────────────────────────────────────

def _crashing_before_reporting(children) -> None:
    def before_child(child):
        raise RuntimeError("回报之前崩溃")
    children.before_child = before_child


def test_a_crash_nobody_claims_fails_the_case(tmp_path, monkeypatch, children):
    """后台推进进程在回报之前崩溃，用例声明了回报之前的崩溃、没有认领这个异常：收尾时让用例失败，说明点名后台进程与异常。"""
    _crashing_before_reporting(children)
    children.expect_crash_before_report()
    got, reports = _local_submit(tmp_path, monkeypatch)
    children.settle()
    child = children.only()
    assert (got, child.returncode, _failure(children.check_unclaimed_errors)) == (
        Exit(2, "", _PLAN + child.traceback_text() + _ADVANCER_EXITED.format(reports=reports.resolve())), 1,
        "后台进程 _reconcile 意外崩溃：RuntimeError('回报之前崩溃')")


def test_a_claimed_crash_not_declared_as_before_reporting_fails_the_case(tmp_path, monkeypatch, children):
    """同一个崩溃，用例认领了异常、没有声明回报之前的崩溃：写在 submit 标准错误上的回溯算改接输出之前写的字，收尾时让用例失败。"""
    _crashing_before_reporting(children)
    got, reports = _local_submit(tmp_path, monkeypatch)
    children.settle()
    child = children.only()
    error = child.expect_error(RuntimeError)
    assert (got, Raised(type(error), str(error)), _failure(children.check_output_before_redirect)) == (
        Exit(2, "", _PLAN + child.traceback_text() + _ADVANCER_EXITED.format(reports=reports.resolve())),
        Raised(RuntimeError, "回报之前崩溃"), f"后台进程 _reconcile 在改接输出之前写了字：{child.traceback_text()!r}")


# ── 起进程 ────────────────────────────────────────────────────────────────────

def test_starting_a_worker_in_the_background_process_thread_fails_the_case(tmp_path, monkeypatch, children):
    """主体在后台推进进程线程里经 subprocess.Popen 起一个进程：替身拒绝，这次调用以 AssertionError 结束、进程没有起；它从入口冲出，回溯写在
    submit 的标准错误上，收尾时让用例失败（后台进程意外崩溃）。"""
    marker = tmp_path / "started"
    argv = [sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"]

    def body(inp, *, report_fd, input_fd):
        subprocess.Popen(argv)

    monkeypatch.setattr(cli_main, "_advance_submitted", body)
    got, reports = _local_submit(tmp_path, monkeypatch)
    children.settle()
    child = children.only()
    assert (got, child.returncode, Raised.of(child.error), marker.exists(), _failure(children.check_unclaimed_errors)) == (
        Exit(2, "", _PLAN + child.traceback_text() + _ADVANCER_EXITED.format(reports=reports.resolve())), 1,
        Raised(AssertionError, _WORKER_REFUSED.format(argv=argv)), False,
        f"后台进程 _reconcile 意外崩溃：{AssertionError(_WORKER_REFUSED.format(argv=argv))!r}")


def test_starting_a_process_in_a_thread_two_layers_below_the_advancer_is_refused(tmp_path, monkeypatch, inline_children):
    """推进起一个线程，它再起一个线程，后者经 subprocess.Popen 起一个进程：替身同样拒绝，那次调用以 AssertionError 结束、进程没有起；推进
    照常结束。"""
    marker = tmp_path / "started"
    argv = [sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"]
    box: dict = {}

    def advance(advancer, meta, **kw):
        _in_a_thread(lambda: _in_a_thread(lambda: box.update(started=outcome(subprocess.Popen, argv))))

    monkeypatch.setattr(detached, "advance_local_run", advance)
    got, reports = _local_submit(tmp_path, monkeypatch)
    inline_children.settle()
    _submitted_run(got, reports)
    assert (inline_children.only().returncode, box, marker.exists()) == (
        0, {"started": Raised(AssertionError, _WORKER_REFUSED.format(argv=argv))}, False)


def test_a_thread_outside_a_running_background_process_starts_processes_as_usual(tmp_path, monkeypatch, inline_children):
    """推进改接输出之后停住；这期间用例经 `call_exit` 从自己起的线程（不是主线程，也不属于任何后台进程）经 subprocess.run 起一个写标记
    文件的进程：照常起，进程写下了标记文件，起进程的记录里有它。放行之后后台推进进程以 0 结束，reconcile.log 为空。"""
    marker = tmp_path / "started"
    argv = [sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"]
    paused, go = threading.Event(), threading.Event()

    def advance(advancer, meta, **kw):
        paused.set()
        go.wait(10)

    def during():
        reached = paused.wait(10)
        _in_a_thread(lambda: subprocess.run(argv, env={}, check=True))
        return reached

    monkeypatch.setattr(detached, "advance_local_run", advance)
    got, reports = _local_submit(tmp_path, monkeypatch)
    with spawns() as spawned:
        during_exit = call_exit(during)
        recorded = list(spawned)
    go.set()
    inline_children.settle()
    run_id = _submitted_run(got, reports)
    assert (during_exit, recorded, marker.exists(), inline_children.only().returncode, tree(reports / run_id)["reconcile.log"]) == (
        CallExit(True, "", ""), [Spawn("popen", sys.executable, argv, None, {})], True, 0, File(b""))


def test_popen_error_stands_for_a_background_process_that_cannot_start(tmp_path, monkeypatch, inline_children):
    """给了 `popen_error`：起后台进程的审计事件照常发出（起进程的记录里有那一次），随后 Popen 抛出它，submit 说明起不来、没有提交；没有
    后台进程。"""
    inline_children.popen_error = OSError("Cannot allocate memory")
    with spawns() as spawned:
        got, _reports = _local_submit(tmp_path, monkeypatch)
        recorded = list(spawned)
        environ = dict(os.environ)
    assert (got, typed(recorded), inline_children.children) == (
        Exit(2, "", f"{_PLAN}无法启动后台推进进程：Cannot allocate memory。没有提交。\n"),
        typed([Spawn("popen", sys.executable, [sys.executable, "-P", "-m", "gherkai_cli", "_reconcile", "--report-fd",
                                               matching_text(r"\d+")], None, environ)]), [])


def test_on_spawn_runs_in_the_calling_thread_after_the_audit_event(tmp_path, monkeypatch, inline_children):
    """`on_spawn` 在 submit 调用 Popen 的线程（主线程）里、起后台进程的线程之前被调用，收到 submit 交给 Popen 的命令行与关键字参数，这时
    起进程的记录里已有这一次（描述符的号每次不同，按要素比）。"""
    seen: list = []
    with spawns() as spawned:
        inline_children.on_spawn = lambda argv, kwargs: seen.append(
            (threading.current_thread().name, len(spawned), argv, kwargs, len(inline_children.children)))
        monkeypatch.setattr(cli_main, "_advance_submitted", _not_reporting(0))
        got, reports = _local_submit(tmp_path, monkeypatch)
        inline_children.settle()
    descriptor = matching("<描述符的号>", lambda fd: type(fd) is int and fd > 2)
    assert (got, typed(seen)) == (
        Exit(2, "", _PLAN + _ADVANCER_EXITED.format(reports=reports.resolve())),
        [("MainThread", 1, [sys.executable, "-P", "-m", "gherkai_cli", "_reconcile", "--report-fd", matching_text(r"\d+")],
          {"stdin": descriptor, "stdout": 2, "stderr": 2, "pass_fds": (descriptor,), "start_new_session": True}, 0)])


# ── 信号处置 ──────────────────────────────────────────────────────────────────

def _noted(signum, frame):  # 用例自己设的处置：认得出、不是缺省
    pass


def test_the_stand_in_leaves_the_signal_dispositions_of_the_test_process_alone(tmp_path, monkeypatch, inline_children):
    """入口进门把 SIGTERM、SIGHUP 与 SIGINT 设成缺省处置：替身记下这三次，测试进程的处置（用例自己在 submit 之前设下的）在后台进程结束
    之后不变。"""
    signal.signal(signal.SIGTERM, _noted)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.default_int_handler)
    monkeypatch.setattr(cli_main, "_advance_submitted", _not_reporting(0))
    got, reports = _local_submit(tmp_path, monkeypatch)
    inline_children.settle()
    after = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)}
    assert (got, inline_children.only().signal_calls, after) == (
        Exit(2, "", _PLAN + _ADVANCER_EXITED.format(reports=reports.resolve())),
        [(signal.SIGTERM, signal.SIG_DFL), (signal.SIGHUP, signal.SIG_DFL), (signal.SIGINT, signal.SIG_DFL)],
        {signal.SIGTERM: _noted, signal.SIGHUP: signal.SIG_IGN, signal.SIGINT: signal.default_int_handler})


# ── 云端隧道守护进程 ──────────────────────────────────────────────────────────

def test_the_tunnel_watch_daemon_gives_the_exit_code_of_its_entry_and_writes_its_log(tmp_path, monkeypatch, inline_children):
    """云端 submit 带 --expose-local：守护进程线程执行 `_cmd_tunnel_watch`，起隧道、回报，收到 run 标识之后第一次轮询（`TerminalStore`）
    就读到 passed，关闭隧道、以 0 结束。`daemon_logs()` 是它的整份日志（到点时刻每次不同，按要素比）。"""
    from test_backend_cloud import ORIGIN, _cloud_submit_argv, _install_fake_tunnel, _patch_cloud_handles

    _patch_cloud_handles(monkeypatch, [])
    service = _install_fake_tunnel(monkeypatch)
    got = cli_exit(_cloud_submit_argv(tmp_path, "--expose-local", ORIGIN))
    inline_children.settle()
    run_id = got.out[:-1]
    child = inline_children.only()
    log = f"gherkai-tunnel-watch-{run_id}.log"
    assert typed((got, child.entry, child.returncode, service.closed, daemon_logs())) == (
        Exit(0, _RUN_ID_LINE,
             f"{_CLOUD_PLAN}隧道已建立：http://localhost:3000 → https://t.ngrok-free.app（访问受本次运行专用的会话保护；持有隧道的 "
             "gherkai 进程退出时隧道随之关闭）\n"
             f"隧道由本机的后台进程持有（日志 {tmp_path / log}），它在 run 结束时关闭隧道。注意：本机需保持开机联网直到 run 终态——"
             "关机或断网会断开隧道，之后要访问被测应用的 job 将以导航失败告终。\n"
             f"已提交到云端（提交记录已落库，云端已接管推进）。查进度：gherkai status {run_id} --backend cloud --prefix gherkai- "
             "--region us-east-1 --report-dir reports\n"),
        "_tunnel_watch", 0, True,
        {log: matching_text(re.escape(f"tunnel-watch: 隧道已建立，等待 run {run_id} 结束（最晚到 ")
                            + r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}"
                            + re.escape(f" 关闭）\ntunnel-watch: run {run_id} 已结束（passed），隧道已关闭\n"))})


def test_the_tunnel_watch_daemon_gives_exit_code_2_of_its_entry_when_the_tunnel_does_not_start(tmp_path, monkeypatch,
                                                                                               inline_children):
    """云端 submit 带 --expose-local，隧道起不来：守护进程线程里的 `_cmd_tunnel_watch` 回报原因、返回 2，它的退出码是 2；submit 原样打出
    那一句、以 2 结束，没有收到 run 标识的守护进程不写日志。"""
    from test_backend_cloud import ORIGIN, _cloud_submit_argv, _install_fake_tunnel, _patch_cloud_handles
    from gherkai_runtime import tunnel

    _patch_cloud_handles(monkeypatch, [])
    service = _install_fake_tunnel(monkeypatch)
    sentence = "隧道没有建成：authentication failed（ERR_NGROK_105）。"
    service.start_error = tunnel.TunnelError(sentence)
    got = cli_exit(_cloud_submit_argv(tmp_path, "--expose-local", ORIGIN))
    inline_children.settle()
    child = inline_children.only()
    assert (got, child.entry, child.returncode, service.closed, daemon_logs()) == (
        Exit(2, "", f"{_CLOUD_PLAN}{sentence}\n"), "_tunnel_watch", 2, False, {})


# ── 认出后台进程的启动命令 ────────────────────────────────────────────────────

@pytest.mark.parametrize(("args", "entry"), [
    ([sys.executable, "-P", "-m", "gherkai_cli", "_reconcile", "--report-fd", "5"], "_reconcile"),
    ([sys.executable, "-P", "-m", "gherkai_cli", "_tunnel_watch", "--report-fd", "5"], "_tunnel_watch"),
    ([sys.executable, "-m", "gherkai_cli", "run", "demo.feature"], None),
    ([sys.executable, "-m", "gherkai_worker_novaact", "_reconcile"], None),
    ([sys.executable, "-m"], None),
    ([sys.executable, "-c", "pass"], None),
    (None, None),
], ids=["reconcile", "tunnel_watch", "other_command", "other_module", "no_module", "no_m", "none"])
def test_background_entry_names_the_two_background_processes_and_nothing_else(args, entry):
    """一次起进程的参数是 submit 起的两种后台进程之一时给出入口名，别的命令、别的模块、参数不全与没有参数都是 None。"""
    assert outcome(background_entry, args) == entry
