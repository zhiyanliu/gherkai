"""输出里的本机路径一律是解析之后的绝对路径（ADR 0041 决策六「输出里的本机路径」）：给使用者照抄执行的整条命令（查进度、列出 run、把
run 记为已结束）带的 `--report-dir`，以及输出里出现的报告目录、run 目录与文件的位置，都取入口（`_local_report_root`）解析之后的那一个，
不回显使用者原样给的写法。

两种写法各核一遍：相对路径（相对当前工作目录），与经符号链接的路径（链接指向另一处）。照抄的命令换到另一个工作目录下执行仍找到这个
run：进程内的用例在另一个工作目录下以同一个入口执行它；另有两条真实进程的用例（本机 submit 之后照提示执行 status；记录写下之后准备执行
用的文件失败时照提示执行 settle-runs），工作目录与执行命令的进程都是真实的。机读输出的 `report_dir` 字段本来就取解析之后的绝对路径，
它的用例在 `test_settle_runs.py` 与 `test_main.py`，这里不重复。

每条用例比退出码、整个标准输出与整个标准错误。建 run 的、输出里带时刻或版本的进程内用例由 `_fixed_clock_and_tokens` 固定墙钟、随机串
与本机的发行版本，输出里的 run 标识与时刻因此是确定的（预先建好的 run 用同一个标识）；真实进程的用例里它们取自真实的墙钟与随机数，
按要素比。
"""
from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path

import pytest

import gherkai_cli.__main__ as m
from gherkai_core.adapters.run_store.local import LocalRunStore
from gherkai_core.model import Status
from gherkai_runtime import handoff

from _exits import Exit, Raised, Table, WorkerExit, cli_exit, json_doc, matching_text, parse_output, process_exit, typed
from _inline_children import inline_children  # noqa: F401 —— 夹具：本机 submit 启动的后台推进进程在线程里执行
from test_definition_schema import _fixed_clock_and_tokens
from test_main import _disk_full, _fake_schedule_factory, _no_wait_save_retry, _write_feature, advanced  # noqa: F401
from test_settle_runs import _create, _lock_state, _signal_inside_end_run, holders  # noqa: F401 —— holders 是夹具
from test_tunnel_cli import FIXED_RUN_ID, _fix_run_id, _isolated_child_env, _raise_signal_at

# `_fixed_clock_and_tokens` 之下新建的 run 的标识（墙钟 2030-01-01T00:00:00Z、随机串全是 a）；预先建好的 run 也用这个标识
RUN_ID = "20300101T000000Z-aaaaaa"
# 同一墙钟之下记录里的时刻
AT = "2030-01-01T00:00:00+00:00"
# status 人读形态里各 job 那张表的表头
JOBS_HEADER = ["scope_id", "状态", "session"]


@pytest.fixture(params=["relative", "symlink"])
def given(request, tmp_path, monkeypatch) -> tuple[str, Path]:
    """`--report-dir` 的一种写法与它解析之后的绝对路径。当前工作目录换成 tmp_path/work：相对路径的那种是 `reports`；经符号链接的那种
    是 work/link/reports，link 指向 tmp_path/elsewhere。"""
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    if request.param == "relative":
        return "reports", (work / "reports").resolve()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (work / "link").symlink_to(elsewhere)
    return str(work / "link" / "reports"), (elsewhere / "reports").resolve()


@pytest.fixture
def another_dir(tmp_path) -> Path:
    other = tmp_path / "another"
    other.mkdir()
    return other


def _status_command(run_id: str, reports: Path) -> str:
    """说明里给使用者照抄的查看命令：带 `--backend local` 与解析之后的报告目录。"""
    return f"gherkai status {run_id} --backend local --report-dir {reports}"


def _artifact_lines(run_dir: Path) -> str:
    """status 显示已结束的 run 时标准错误上的内容：一个空行，接报告、记录与判定明细的位置。"""
    return (f"\n报告: file://{run_dir}/index.html\n"
            f"运行元信息: file://{run_dir}/run_meta.json、file://{run_dir}/run_state.json\n"
            f"判定明细: file://{run_dir}/jobs\n")


def _run_here(monkeypatch, where: Path, command: str) -> Exit:
    """在 where 这个工作目录下以同一个入口执行照抄来的整条命令（去掉开头的 gherkai），返回它的整份出口。"""
    monkeypatch.chdir(where)
    return cli_exit(shlex.split(command)[1:])


# ---- submit ----

def test_submit_progress_hint_gives_the_resolved_report_dir_and_works_elsewhere(given, another_dir, tmp_path, monkeypatch,
                                                                              inline_children, advanced):
    """本机 submit 的查进度命令带解析之后的报告目录：换一个工作目录照抄执行找到这个 run；经符号链接给出的，链接随后改指向一个空目录，
    照抄的命令仍找到它。"""
    written, resolved = given
    _fixed_clock_and_tokens(monkeypatch)
    feature = _write_feature(tmp_path)
    got = cli_exit(["submit", str(feature), "--report-dir", written])
    inline_children.settle()
    hint = _status_command(RUN_ID, resolved)
    assert got == Exit(0, f"{RUN_ID}\n", f"plan: 1 job(s)  (default_engine=novaact)\n已提交（本机后台推进中）。查进度：{hint}\n")
    link = tmp_path / "work" / "link"
    if link.is_symlink():
        (tmp_path / "empty").mkdir()
        link.unlink()
        link.symlink_to(tmp_path / "empty")
    got = _run_here(monkeypatch, another_dir, hint)
    assert (got.code, parse_output(got.out), got.err) == (
        0, [f"run {RUN_ID}: pending", Table(JOBS_HEADER, [[f"{feature}:2", "pending", "-"]])], "")


def _interrupt_on_the_first_line_after_the_report(monkeypatch) -> None:
    real_progress = m._progress

    def progress(*a, **k):
        if a and str(a[0]).startswith("已提交（本机后台推进中）"):
            raise KeyboardInterrupt
        real_progress(*a, **k)

    monkeypatch.setattr(m, "_progress", progress)


def _interrupt_right_after_reading_the_report(monkeypatch) -> None:
    import threading

    real_read_line = handoff.read_line

    def read_line(fd):
        line = real_read_line(fd)
        if threading.current_thread() is threading.main_thread():  # 提交进程读回报的那一次；线程里的后台推进进程照常读输入
            raise KeyboardInterrupt  # 回报已经读到，run 已经建成；中断落在记下它之前
        return line

    monkeypatch.setattr(handoff, "read_line", read_line)


def _crash_before_reporting(monkeypatch, inline_children) -> None:
    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(m, "_build_run_meta", boom)
    inline_children.expect_crash_before_report()


@pytest.mark.parametrize("case", ["interrupted-after-the-report", "interrupted-before-recording-the-report",
                                  "advancer-exited-before-reporting"])
def test_submit_failure_hints_give_the_resolved_report_dir(case, given, another_dir, tmp_path, monkeypatch,
                                                           inline_children, advanced):
    """本机 submit 没有正常给出结果的三种出口：收到回报之后被打断（查进度的 status 命令）、读到回报还没有记下就被打断（确认用的 list-runs
    命令）、后台推进进程在回报之前退出（不带 run 标识的 settle-runs 命令）。三条命令带的都是解析之后的报告目录，换一个工作目录照抄执行
    看到的是同一个报告目录。"""
    written, resolved = given
    _fixed_clock_and_tokens(monkeypatch)
    if case == "interrupted-after-the-report":
        _interrupt_on_the_first_line_after_the_report(monkeypatch)
    elif case == "interrupted-before-recording-the-report":
        _interrupt_right_after_reading_the_report(monkeypatch)
    else:
        _crash_before_reporting(monkeypatch, inline_children)
    feature = _write_feature(tmp_path)
    got = cli_exit(["submit", str(feature), "--report-dir", written])
    inline_children.settle()
    plan = "plan: 1 job(s)  (default_engine=novaact)\n"
    if case == "advancer-exited-before-reporting":
        # 后台推进进程的回溯是它在改接输出之前崩溃时写到 submit 的标准错误上的（真实进程里由解释器写出），取自替身记下的那个异常
        child = inline_children.only()
        assert (Raised.of(child.expect_error(RuntimeError)), child.returncode) == (Raised(RuntimeError, "boom"), 1)
        command = f"gherkai settle-runs --backend local --report-dir {resolved}"
        assert got == Exit(2, "", plan + child.traceback_text()
                           + "后台推进进程在给出提交结果之前退出了，提交没有完成；它退出之前如果有输出，原因在上面。它退出之前可能已经建立了这个 run："
                           f"可以用 {command} 把执行它的进程已不在的 run 记为已结束，同时清理建立 run 时中断留下的暂存目录。"
                           "处理好原因之后请重新提交。\n")
        got = _run_here(monkeypatch, another_dir, command + " --json")
        assert (got.code, json_doc(got.out), got.err) == (
            0, {"backend": "local", "report_dir": str(resolved), "dry_run": False, "runs": [], "staging_dirs": []}, "")
        return
    assert os.listdir(resolved) == [RUN_ID]
    if case == "interrupted-after-the-report":
        command = _status_command(RUN_ID, resolved)
        assert got == Exit(130, "", f"{plan}run {RUN_ID} 已经提交，提交命令随后被中断。查进度：{command}\n")
        got = _run_here(monkeypatch, another_dir, command)
        assert (got.code, parse_output(got.out), got.err) == (
            0, [f"run {RUN_ID}: pending", Table(JOBS_HEADER, [[f"{feature}:2", "pending", "-"]])], "")
    else:
        command = f"gherkai list-runs --backend local --report-dir {resolved}"
        assert got == Exit(130, "", f"{plan}已停止等待提交结果。这次提交可能仍会建立 run 并执行：后台推进进程在建立 run 之前查到提交命令已经"
                                    f"退出时不建立、自行退出，查过之后照常建立并执行。请先用 {command} 确认，再决定是否重新提交。\n")
        got = _run_here(monkeypatch, another_dir, command + " --json")
        assert (got.code, json_doc(got.out), got.err) == (0, {
            "backend": "local", "report_dir": str(resolved), "cli_version": "1.5.0", "run_record_format_version": 2,
            "runs": [{"run_id": RUN_ID, "status": "pending", "started_at": AT, "job_counts": {"pending": 1},
                      "deadline_at": "2030-01-01T00:25:10+00:00", "detached": True, "cli_version": "1.5.0",
                      "run_record_format_version": 2}]}, "")


# ---- status、status --wait ----

def test_status_wait_interrupted_after_settling_gives_the_resolved_report_dir(given, another_dir, holders, monkeypatch):
    """等待中的 status --wait 处置之后被 Ctrl-C 打断：给出的查看命令带解析之后的报告目录，换一个工作目录照抄执行看到被记为已结束的 run。"""
    written, resolved = given
    _fixed_clock_and_tokens(monkeypatch)
    _create(resolved, RUN_ID, holders).release()
    _signal_inside_end_run(monkeypatch)
    command = _status_command(RUN_ID, resolved)
    assert cli_exit(["status", RUN_ID, "--report-dir", written, "--wait"]) == Exit(
        130, "", f"已停止：本命令已把 run {RUN_ID} 记为已结束，可用 {command} 查看。\n")
    got = _run_here(monkeypatch, another_dir, command)
    assert (got.code, parse_output(got.out), got.err) == (
        1, [f"run {RUN_ID}: aborted", "message=执行这个 run 的 gherkai 进程已退出（已记为已结束）",
            Table(JOBS_HEADER, [["f.feature:0", "aborted", "-"], ["f.feature:1", "skipped", "-"]]), f"ended_at={AT}"],
        _artifact_lines(resolved / RUN_ID))


@pytest.mark.parametrize("wait", [False, True], ids=["status", "status-wait"])
def test_status_failure_notices_name_the_resolved_run_dir(wait, given, holders):
    """运行态读不出时 status 与 status --wait 同一句，点名解析之后的 run 目录。"""
    written, resolved = given
    _create(resolved, RUN_ID, holders).release()
    (resolved / RUN_ID / "run_state.json").write_text("{broken", encoding="utf-8")
    assert cli_exit(["status", RUN_ID, "--report-dir", written, *(["--wait"] if wait else [])]) == Exit(
        2, "", f"run {RUN_ID} 的运行状态记录读不出（运行态不是合法的 JSON），本命令不能显示它：settle-runs 与 status --wait 不改动这个 run "
               f"的记录，确认不需要之后可以手工移走 run 目录 {resolved / RUN_ID}。\n")


def test_status_wait_that_cannot_decide_names_the_resolved_paths(given, holders, monkeypatch):
    """锁不可用、提交记录也读不出时以 2 结束的那一句：点名的 run 目录与给出的查看命令都用解析之后的路径。"""
    import errno
    import fcntl

    real_flock = fcntl.flock

    def flock(fd, op):
        if op & fcntl.LOCK_NB:
            raise OSError(errno.ENOLCK, os.strerror(errno.ENOLCK))
        return real_flock(fd, op)

    written, resolved = given
    _create(resolved, RUN_ID, holders).release()
    (resolved / RUN_ID / "run_meta.json").unlink()
    monkeypatch.setattr(fcntl, "flock", flock)
    assert cli_exit(["status", RUN_ID, "--report-dir", written, "--wait"]) == Exit(
        2, "", f"无法确认执行 run {RUN_ID} 的 gherkai 进程是否还在（在 run 目录上加锁失败：{os.strerror(errno.ENOLCK)}），它的提交记录也"
               "不存在，不知道它允许运行到什么时候。本命令既不能凭锁判断执行它的进程是否已退出，也不知道该等到什么时刻，所以不等待，也没有"
               f"改动它的记录。请检查 run 目录 {resolved / RUN_ID} 所在的文件系统与访问权限后重新执行；只查看它现在的状态可用 "
               f"{_status_command(RUN_ID, resolved)}。\n")


# ---- explain、list-runs、settle-runs ----

def test_explain_wait_hint_gives_the_resolved_report_dir(given, another_dir, holders, monkeypatch):
    written, resolved = given
    _create(resolved, RUN_ID, holders)
    command = _status_command(RUN_ID, resolved)
    assert cli_exit(["explain", RUN_ID, "--report-dir", written]) == Exit(
        0, "", f"判定明细尚未落地，可先用 {command} --wait 等到终态\n")
    got = _run_here(monkeypatch, another_dir, command)
    assert (got.code, parse_output(got.out), got.err) == (
        0, [f"run {RUN_ID}: running", Table(JOBS_HEADER, [["f.feature:0", "running", "-"], ["f.feature:1", "pending", "-"]])], "")


def test_list_runs_and_settle_runs_name_the_resolved_report_dir(given):
    """报告目录还不存在时两个命令的那一句都点名解析之后的报告目录。"""
    written, resolved = given
    assert cli_exit(["list-runs", "--report-dir", written]) == Exit(
        0, f"本机后端的报告目录 {resolved} 不存在，这里还没有 run。请核对 --report-dir 是否与执行 run 或 submit 时所用的一致。\n", "")
    assert cli_exit(["settle-runs", "--report-dir", written]) == Exit(0, f"报告目录 {resolved} 不存在，这里还没有 run。\n", "")


# ---- 前台 run 的几种出口 ----

def test_run_interrupted_before_starting_gives_the_resolved_report_dir(given, another_dir, tmp_path, monkeypatch):
    """前台 run 建 run 之后、开始执行之前被中断：自己记为已结束，给出的查看命令带解析之后的报告目录。"""
    written, resolved = given
    _fixed_clock_and_tokens(monkeypatch)
    _fix_run_id(monkeypatch)
    _raise_signal_at("after-the-call", monkeypatch)
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("建 run 被中断时不该开始执行"))
    feature = _write_feature(tmp_path)
    command = _status_command(FIXED_RUN_ID, resolved)
    assert cli_exit(["run", str(feature), "--report-dir", written]) == Exit(
        130, "", f"plan: 1 job(s)  (default_engine=novaact)\n  - scope='{feature}:2' engine=novaact target=desktop/web scenarios=1\n"
                 f"已停止：run {FIXED_RUN_ID} 已因中断记为已结束，没有 job 开始执行；可用 {command} 查看。\n")
    got = _run_here(monkeypatch, another_dir, command)
    assert (got.code, parse_output(got.out), got.err) == (
        1, [f"run {FIXED_RUN_ID}: aborted", "message=收到中断信号，余下的 job 不再启动",
            Table(JOBS_HEADER, [[f"{feature}:2", "skipped", "-"]]), f"ended_at={AT}"],
        _artifact_lines(resolved / FIXED_RUN_ID))


def test_run_storage_failure_notice_gives_the_resolved_paths(given, another_dir, tmp_path, monkeypatch, lock_holder):
    """运行期读写记录失败：说明里的记录位置、查看命令与 settle-runs 命令都用解析之后的路径；照抄的 settle-runs 在另一个工作目录下把它
    记为已结束（本用例里持锁的是测试进程的持有者，放开之后即管它的进程已不在）。"""
    from gherkai_core.adapters.result_store.local import LocalResultStore

    written, resolved = given
    _fixed_clock_and_tokens(monkeypatch)
    _no_wait_save_retry(monkeypatch)
    monkeypatch.setattr(LocalResultStore, "save_job_result", lambda self, run_id, result_id, job: _disk_full())
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    feature = _write_feature(tmp_path)
    scope = f"{feature}:2"
    settle = f"gherkai settle-runs {RUN_ID} --backend local --report-dir {resolved}"
    assert cli_exit(["run", str(feature), "--report-dir", written]) == Exit(1, "", (
        "plan: 1 job(s)  (default_engine=novaact)\n"
        f"  - scope='{scope}' engine=novaact target=desktop/web scenarios=1\n"
        f"run_id={RUN_ID}  开始运行：启动 worker 建立AgentCore 云端浏览器会话（将产生 AWS 费用）  max_concurrency=4 "
        "default_job_timeout=按目标缺省 ...\n"
        f"[core {scope}:event] scope_started\n"
        f"job {scope} 的判定明细没有存下（[Errno 28] No space left on device），1 秒后重试\n"
        f"job {scope} 的判定明细没有存下（[Errno 28] No space left on device），2 秒后重试\n"
        f"job {scope} 的判定明细没有存下（[Errno 28] No space left on device），4 秒后重试\n"
        f"run {RUN_ID} 读写本机的运行记录失败，执行已停止，没有输出汇总：[Errno 28] No space left on device。记录在 {resolved / RUN_ID}，"
        f"其中的状态可用 {_status_command(RUN_ID, resolved)} 查看，出错时执行中的 job 在记录里仍为 running。请检查这个目录所在磁盘的剩余"
        f"空间与读写权限，再用 {settle} 把这个 run 记为已结束，然后重新执行。\n"))
    assert os.listdir(resolved) == [RUN_ID]
    lock_holder.close_all()
    got = _run_here(monkeypatch, another_dir, settle + " --json")
    assert (got.code, json_doc(got.out), got.err) == (0, {
        "backend": "local", "report_dir": str(resolved), "dry_run": False,
        "runs": [{"run_id": RUN_ID, "outcome": "settled", "reason": "advancer_exited", "report_written": True}]}, "")


# ---- 真实进程：照抄提示里的命令，在另一个工作目录下执行 ----

# 真实进程里的 run 标识（创建时刻到秒加 6 位随机的十六进制串）与记录里的时刻取自真实的墙钟与随机数，用例固定不了，按要素比
_REAL_RUN_ID = matching_text(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}")
_REAL_INSTANT = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{6})?\+00:00"


def _gherkai(*argv) -> list[str]:
    return [sys.executable, "-P", "-m", "gherkai_cli", *argv]


# 执行 scope 时停住的假 worker（只用 ASCII）：参数依次是能力自述文件、ready、release，其后是动作参数。能力自述与步骤匹配同
# test_tunnel_cli 的 `_FAKE_WORKER`；执行 scope（没有动作参数，job 从标准输入读）时先建出 ready，等到 release 出现再以 3 结束，60 秒内
# 没有等到同样结束
_HELD_WORKER = """\
import json, os, sys, time
caps, ready, release = sys.argv[1:4]
flag = sys.argv[4] if len(sys.argv) > 4 else None
if flag == "--capabilities":
    print(open(caps, encoding="utf-8").read())
elif flag == "--match-steps":
    print(json.dumps([None for _ in json.load(sys.stdin)]))
else:
    open(ready, "w").close()
    deadline = time.monotonic() + 60
    while not os.path.exists(release) and time.monotonic() < deadline:
        time.sleep(0.02)
    sys.exit(3)
"""


def _wait_until_exists(path: Path, timeout: float = 60.0) -> None:
    """等到 path 出现为止（由后台推进进程起的假 worker 建出）。"""
    import time

    deadline = time.monotonic() + timeout
    while not path.exists():
        assert time.monotonic() < deadline, f"{path.name} 没有在时限内出现"
        time.sleep(0.02)


@pytest.mark.real_filesystem
def test_a_real_submit_progress_hint_finds_the_run_from_another_directory(tmp_path):
    """真实进程：在 work 下以相对的 --report-dir 执行本机 submit（后台推进进程真实启动），照它给出的查进度命令在另一个工作目录下执行
    status，找到的是同一个 run。查两次：一次在 worker 停在 scope 里、后台推进进程持着这个 run 时，看到它在执行；一次在放行 worker、
    run 以出错结束、后台推进进程放开锁退出之后，看到它已结束。"""
    work, other = tmp_path / "work", tmp_path / "another"
    work.mkdir()
    other.mkdir()
    env = _isolated_child_env(tmp_path)
    ready, release = tmp_path / "worker-ready", tmp_path / "worker-release"
    (tmp_path / "held_worker.py").write_text(_HELD_WORKER, encoding="utf-8")
    env["GHERKAI_WORKER_NOVAACT_CMD"] = shlex.join(
        [sys.executable, str(tmp_path / "held_worker.py"), str(tmp_path / "caps-novaact.json"), str(ready), str(release)])
    feature = _write_feature(tmp_path)
    submitted = process_exit(_gherkai("submit", str(feature), "--report-dir", "reports", "--region", "us-east-1"), cwd=work, env=env)
    run_id = submitted.out.removesuffix("\n")
    resolved = (work / "reports").resolve()
    hint = _status_command(run_id, resolved)
    assert typed((submitted, run_id)) == (WorkerExit(
        0, f"{run_id}\n", f"plan: 1 job(s)  (default_engine=novaact)\n已提交（本机后台推进中）。查进度：{hint}\n"), _REAL_RUN_ID)
    try:
        _wait_until_exists(ready)
        running = process_exit(_gherkai(*shlex.split(hint)[1:]), cwd=other, env=env)
        assert (running.code, parse_output(running.out), running.err) == (
            0, [f"run {run_id}: running", Table(JOBS_HEADER, [[f"{feature}:2", "running", "-"]])], "")
    finally:
        release.touch()
        _wait_for_the_advancer_to_leave(resolved / run_id)
    shown = process_exit(_gherkai(*shlex.split(hint)[1:]), cwd=other, env=env)
    assert typed((shown.code, parse_output(shown.out), shown.err)) == (
        1, [f"run {run_id}: error", Table(JOBS_HEADER, [[f"{feature}:2", "error", "-"]]), matching_text("ended_at=" + _REAL_INSTANT)],
        _artifact_lines(resolved / run_id))


def _wait_for_the_advancer_to_leave(run_path: Path, timeout: float = 60.0) -> None:
    """后台推进进程在 run 结束之后放开锁、退出：等到 run 是终态且锁拿得到为止。"""
    import time

    from gherkai_core.adapters.run_store import run_dir

    deadline = time.monotonic() + timeout
    while True:
        state = LocalRunStore(run_path.parent).load_run_state(run_path.name)
        if state is not None and state.status not in (Status.PENDING, Status.RUNNING) \
                and _lock_state(run_path) is run_dir.LockState.ACQUIRED:
            return
        assert time.monotonic() < deadline, "后台推进进程没有在时限内结束"
        time.sleep(0.05)


# 前台 run 的子进程里把事件库换成建不出的那一种：记录写下之后准备执行用的文件失败（只用 ASCII）
_BROKEN_EVENT_LOG = """\
import sqlite3
from gherkai_core.adapters import event_log


def _broken(path):
    raise sqlite3.OperationalError("unable to open database file")


event_log.SqliteEventLog = _broken
"""


@pytest.mark.real_filesystem
def test_a_real_settle_runs_hint_finds_the_run_from_another_directory(tmp_path):
    """真实进程：在 work 下以相对的 --report-dir 执行 run，记录写下之后建事件库失败（子进程里的 sitecustomize 换掉事件库），以 2 结束、
    run 停在 pending；照说明里的 settle-runs 命令在另一个工作目录下执行（另一个不带替换的真实进程）：找到这个 run，执行它的进程已退出，
    把它记为已结束。"""
    work, other, hook = tmp_path / "work", tmp_path / "another", tmp_path / "hook"
    for d in (work, other, hook):
        d.mkdir()
    (hook / "sitecustomize.py").write_text(_BROKEN_EVENT_LOG, encoding="utf-8")
    env = _isolated_child_env(tmp_path)
    broken_env = {**env, "PYTHONPATH": os.pathsep.join(p for p in (str(hook), env.get("PYTHONPATH")) if p)}
    feature = _write_feature(tmp_path)
    failed = process_exit(_gherkai("run", str(feature), "--report-dir", "reports"), cwd=work, env=broken_env)
    resolved = (work / "reports").resolve()
    [run_id] = os.listdir(resolved)
    hint = f"gherkai settle-runs {run_id} --backend local --report-dir {resolved}"
    assert typed((failed, run_id)) == (WorkerExit(2, "", (
        f"plan: 1 job(s)  (default_engine=novaact)\n  - scope='{feature}:2' engine=novaact target=desktop/web scenarios=1\n"
        f"run {run_id} 的记录已经写下，但在报告目录 {resolved} 里准备执行用的文件失败：unable to open database file。还没有开始执行，这个"
        f" run 在记录里停在 pending。请检查这个目录所在磁盘的剩余空间与读写权限，再用 {hint} 把这个 run 记为已结束，然后重新执行。\n")),
        _REAL_RUN_ID)
    settled = process_exit(_gherkai(*shlex.split(hint)[1:], "--json"), cwd=other, env=env)
    assert (settled.code, json_doc(settled.out), settled.err) == (0, {
        "backend": "local", "report_dir": str(resolved), "dry_run": False,
        "runs": [{"run_id": run_id, "outcome": "settled", "reason": "advancer_exited", "report_written": True}]}, "")
    assert json_doc((resolved / run_id / "run_state.json").read_bytes().decode("utf-8"), end="") == {
        "run_id": run_id, "status": "aborted", "started_at": matching_text(_REAL_INSTANT), "ended_at": matching_text(_REAL_INSTANT),
        "message": "执行这个 run 的 gherkai 进程已退出（已记为已结束）", "claim_count": 0,
        "jobs": [{"scope_id": f"{feature}:2", "status": "skipped", "session_id": None,
                  "message": "执行这个 run 的 gherkai 进程已退出，job 没有启动（已记为已结束）"}]}
