"""报告目录路径长度的入口检查在命令行一侧的测试（ADR 0030 决定四「报告目录的路径长度」条）：凡用本机报告目录的命令在第一次访问报告
目录之前检查，不过即以一句说明、退出码 2 结束，什么都不建；云端后端与 `run --no-report` 不查。判据与上限的推导在 runtime 的 compose，
它的用例在 runtime/tests；这里核六个命令都经同一处检查、同一句说明，以及恰在上限上的报告目录真的能用（事件库真实建成、报告写成）。

路径都建在真实文件系统上（系统临时目录之下），长度按解析之后的绝对路径、按文件系统编码计。超长那一次用真实进程执行六个命令：说明、
退出码与「什么都没建、没有回溯」都是进程对外的表现。

文末一组核同一决定里「报告目录的路径能按 UTF-8 编码」条在命令行一侧的生效范围：只有 run 与本机 submit 在前置检查里查。不是 UTF-8
的字节经命令行参数进来时由解释器解码，那一步属于真实进程的行为，所以用字节传参的真实进程核。"""
from __future__ import annotations

import errno
import itertools
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import gherkai_cli.__main__ as m
from gherkai_runtime import compose

from _exits import Dir, Exit, File, Raised, Table, Tree, WorkerExit, cli_exit, installed_as, matching_text, outcome, parse_output, \
    process_exit, tree, typed
from test_main import _fake_schedule_factory, _write_feature
from test_tunnel_cli import _isolated_child_env

LIMIT = 470  # ADR 0030 决定四「报告目录的路径长度」条的现值
HOW = "请换一个路径较短的报告目录（--report-dir 选项，或配置文件里的 report-dir）。"
# `_write_feature` 写下的 demo.feature 在目录快照里的样子
FEATURE = File('Feature: demo\n  Scenario: s\n    When "做点啥"\n'.encode("utf-8"))
# run 标识：建立时刻（UTC，到秒）接 6 位十六进制，每次执行都不同
RUN_ID = r"\d{8}T\d{6}Z-[0-9a-f]{6}"


def _ticking_clock(t0: datetime = datetime(2030, 1, 1, tzinfo=timezone.utc)):
    """`compose.now` 的替身：从 t0 起，每读一次前进一秒。"""
    readings = itertools.count()
    return lambda: t0 + timedelta(seconds=next(readings))


def _path_of(base: Path, total: int) -> Path:
    """base 之下一条解析之后恰好 total 字节的路径（各层是 ASCII、每层不超过 200 字节），一层都不建。"""
    path = base.resolve()
    while (rest := total - len(os.fsencode(str(path)))) > 201:
        path = path / ("d" * 150)
    assert rest >= 2, rest
    path = path / ("e" * (rest - 1))
    assert len(os.fsencode(str(path))) == total
    return path


def _too_long(path: Path, total: int) -> str:
    return (f"报告目录 {path} 的路径太长（解析之后共 {total} 字节）：本机后端只使用路径不超过 {LIMIT} 字节的报告目录，每个 run 的记录、"
            f"事件库与产物都放在它下面，路径再长就建不出或打不开。{HOW}")


def _not_found(rid: str) -> str:
    """查看类命令在报告目录里找不到这个 run 时标准错误上的那一句（含行尾）。"""
    return f"未找到 run：{rid}（--report-dir 是否与产生这个 run 的 run 或 submit 一致？）\n"


def _run_progress(feature: str, run_id: str) -> str:
    """前台 run 执行 demo.feature 时标准错误上的进度：plan 的两行、开始执行的一行与假 schedule 发出的那条事件。"""
    return ("plan: 1 job(s)  (default_engine=novaact)\n"
            f"  - scope='{feature}:2' engine=novaact target=desktop/web scenarios=1\n"
            f"run_id={run_id}  开始运行：启动 worker 建立AgentCore 云端浏览器会话（将产生 AWS 费用）  max_concurrency=4 "
            "default_job_timeout=按目标缺省 ...\n"
            f"[core {feature}:2:event] scope_started\n")


def _passed_tree(feature: str) -> list:
    """前台 run 在标准输出上的结果（经 `parse_output`）：一个 job 通过；假 schedule 交回的墙钟时长是 0。"""
    return ["", Tree([(0, "运行结果  总状态: passed"), (1, "总墙钟时长: 0.0s"), (1, f"job '{feature}:2': passed")])]


def _run_progress_of_some_run(feature: str):
    """不写报告的 run 的进度：run 标识每次执行都不同、目录里也找不到，按要素比，其余逐字。"""
    return matching_text(RUN_ID.join(re.escape(part) for part in _run_progress(feature, "<run_id>").split("<run_id>")))


def _six_commands(feature: Path, report_dir: Path) -> dict[str, list[str]]:
    rid = "20300101T000000Z-aaaaaa"
    loc = ["--report-dir", str(report_dir)]
    return {"run": ["run", str(feature), *loc], "submit": ["submit", str(feature), *loc], "status": ["status", rid, *loc],
            "explain": ["explain", rid, *loc], "list-runs": ["list-runs", *loc], "settle-runs": ["settle-runs", *loc]}


def test_six_commands_refuse_a_report_dir_one_byte_over_the_limit_in_real_processes(tmp_path):
    """真实进程：报告目录解析之后 471 字节时，run、submit、status、explain、list-runs、settle-runs 都以退出码 2 与同一句结束，标准输出
    为空、没有回溯，什么目录都没建；run 与 submit 在前置检查里就停下，没有输出「plan:」那一行之后的任何进度。"""
    work = tmp_path / "work"
    work.mkdir()
    feature = _write_feature(work)
    report_dir = _path_of(tmp_path / "long", LIMIT + 1)
    env = _isolated_child_env(work)
    before = tree(tmp_path)
    for name, argv in _six_commands(feature, report_dir).items():
        got = process_exit([sys.executable, "-P", "-m", "gherkai_cli", *argv], env=env, cwd=work)
        assert (got, tree(tmp_path)) == (WorkerExit(2, "", _too_long(report_dir, LIMIT + 1) + "\n"), before), name
    assert not (tmp_path / "long").exists()


@pytest.mark.parametrize("under", ["existing", "missing"])
@pytest.mark.parametrize("command", ["run", "submit", "status", "explain", "list-runs", "settle-runs"])
def test_a_name_too_long_for_the_filesystem_is_refused(command, under, tmp_path):
    """路径总长没有超过上限，但其中一层名字（256 个 ASCII 字符）文件系统不接受：紧接在已存在的目录之下（打开整条路径即得到「名字太长」，
    run 与 submit 先查长度、再做边界检查，所以不会被报成写记录失败），或在一层还不存在的上级之下（打开整条路径只得到「不存在」）。六个
    命令都以说明这一层名字太长的那一句、退出码 2 结束，什么都不建。"""
    work = tmp_path / "work"
    work.mkdir()
    name = "n" * 256
    report_dir = ((tmp_path / "missing") if under == "missing" else tmp_path).resolve() / name / "reports"
    assert len(os.fsencode(str(report_dir))) <= LIMIT
    # 前提：这个文件系统确实不接受这样长的一层名字（说明是平台的原文，按错误号取）
    assert outcome(os.mkdir, tmp_path / name) == Raised(
        OSError, f"[Errno {errno.ENAMETOOLONG}] {os.strerror(errno.ENAMETOOLONG)}: {str(tmp_path / name)!r}")
    got = cli_exit(_six_commands(_write_feature(work), report_dir)[command])
    assert (got, tree(tmp_path)) == (
        Exit(2, "", f"报告目录 {report_dir} 的路径里有一层名字太长（{name}）：所在的文件系统不接受这样长的名字，这个报告目录建不出来。"
                    f"{HOW}\n"),
        {".": Dir(), "work": Dir(), "work/demo.feature": FEATURE})


@pytest.mark.skipif(sys.platform != "darwin", reason="APFS 按 UTF-16 代码单元计一层名字的长度；Linux 的 ext4 按字节计、会拒绝它")
def test_a_layer_of_one_hundred_hanzi_passes_on_apfs(tmp_path):
    """一层 100 个汉字（300 字节）的名字：APFS 接受，所以长度检查放行，status 照常往下走、说未找到 run（报告目录不存在）。"""
    report_dir = (tmp_path / ("汉" * 100) / "reports").resolve()
    assert cli_exit(["status", "20300101T000000Z-aaaaaa", "--report-dir", str(report_dir)]) == Exit(
        2, "", _not_found("20300101T000000Z-aaaaaa"))


def test_a_report_dir_exactly_at_the_limit_works_end_to_end(tmp_path, monkeypatch, request):
    """报告目录解析之后恰好 470 字节：run 照常建 run，事件库（SQLite）真实建成、报告写成，status 与 list-runs 读得到它。墙钟每读一次
    前进一秒、本机时区是东八区，各时刻与时长因此是定值；run 标识的随机尾每次执行都不同，取自报告目录里建出的那一层。"""
    installed_as(monkeypatch, "1.5.0")
    monkeypatch.setattr(compose, "now", _ticking_clock())
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    time.tzset()
    request.addfinalizer(lambda: (monkeypatch.undo(), time.tzset()))
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    report_dir = _path_of(tmp_path / "long", LIMIT)
    feature = str(_write_feature(tmp_path))
    got = cli_exit(["run", feature, "--report-dir", str(report_dir)])
    [run_id] = [n for n in os.listdir(report_dir) if not n.startswith(".")]
    run_dir = report_dir / run_id
    where = (f"报告: {(run_dir / 'index.html').as_uri()}\n"
             f"运行元信息: {(run_dir / 'run_meta.json').as_uri()}、{(run_dir / 'run_state.json').as_uri()}\n"
             f"判定明细: {(run_dir / 'jobs').as_uri()}\n")
    # 建立时刻是钟的第一次读数
    assert typed((run_id, got.code, parse_output(got.out), got.err)) == (
        matching_text(r"20300101T000000Z-[0-9a-f]{6}"), 0, _passed_tree(feature), _run_progress(feature, run_id) + "\n" + where)
    assert (run_dir / "events.db").is_file() and (run_dir / "index.html").is_file()
    assert len(os.fsencode(str(run_dir / "events.db"))) == LIMIT + 34
    got = cli_exit(["status", run_id, "--report-dir", str(report_dir)])
    assert (got.code, parse_output(got.out), got.err) == (
        0, [f"run {run_id}: passed", Table(["scope_id", "状态", "session"], [[f"{feature}:2", "passed", "-"]]),
            "ended_at=2030-01-01T00:00:02+00:00"],
        "\n" + where)
    # 开始与结束是钟的第二、三次读数；期限是建立时刻之后 1510 秒：一次性余量 900 秒，加上这个 job 的预算 300 秒与它的尾段 310 秒。
    # 三列都换算到东八区
    got = cli_exit(["list-runs", "--report-dir", str(report_dir)])
    assert (got.code, parse_output(got.out), got.err) == (
        0, [Table(["run_id", "状态", "开始（本地）", "结束（本地）", "已运行", "允许运行至（本地）", "job", "版本"],
                  [[run_id, "passed", "2030-01-01 08:00:01", "2030-01-01 08:00:02", "1s", "2030-01-01 08:25:10", "1", "1.5.0"]])],
        "")


def test_cloud_backend_and_no_report_are_not_checked(tmp_path, monkeypatch):
    """云端后端（报告落点是键前缀）与 run --no-report 不查：同一个超长的值下，前者照常走到云端那一侧（这里是 settle-runs 在云端开头比
    云端后端接口版本的那一步，替身让它以 2 结束、不连 AWS），后者照常执行完。"""
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    long = _path_of(tmp_path / "long", LIMIT + 1)
    feature = str(_write_feature(tmp_path))
    got = cli_exit(["run", feature, "--report-dir", str(long), "--no-report"])
    assert typed((got.code, parse_output(got.out), got.err)) == (0, _passed_tree(feature), _run_progress_of_some_run(feature))
    reached: list = []

    def data_versions_gate(target):
        reached.append(target.prefix)
        return 2

    monkeypatch.setattr(m, "_cloud_data_versions_gate", data_versions_gate)
    got = cli_exit(["settle-runs", "--backend", "cloud", "--region", "us-east-1", "--report-dir", str(long)])
    assert (got, reached) == (Exit(2, "", ""), ["gherkai-"])
    assert not (tmp_path / "long").exists()


# ---- 报告目录的路径能按 UTF-8 编码（ADR 0030 决定四「报告目录的路径能按 UTF-8 编码」条）：只有会起 worker 的 run 与本机 submit 在前置
# 检查里查，查看类命令、云端后端与 run --no-report 不查 ----


def _not_utf8(shown: str) -> str:
    return (f"报告目录 {shown} 的路径里有不能按 UTF-8 编码的字符：执行时引擎 worker 报告的产物位置由这个路径拼成，必须能按 UTF-8 写出。"
            "请换一个各层名字都按 UTF-8 编码的报告目录（--report-dir 选项，或配置文件里的 report-dir）。")


def test_run_and_submit_refuse_a_report_dir_that_is_not_utf8_given_as_bytes_in_real_processes(tmp_path):
    """真实进程、以字节传参：报告目录里有一层名字是 b'\\xff'（不是 UTF-8），解释器按 surrogateescape 把它解码成孤立的代理码元，macOS 与
    Linux 相同。run 与 submit 以退出码 2 结束，标准输出为空，没有回溯，没有「plan:」那一行之后的进度，标准错误的末行是这一句，回显的
    路径把那个字节写成 `\\xff`；什么都不建。status 与 explain 不查这一项，照常说未找到 run。"""
    work = tmp_path / "work"
    work.mkdir()
    feature = _write_feature(work)
    report_dir = os.fsencode(str(tmp_path.resolve())) + b"/\xff/reports"
    shown = f"{tmp_path.resolve()}/\\xff/reports"
    env = _isolated_child_env(work)
    before = tree(tmp_path)
    rid = "20300101T000000Z-aaaaaa"
    refused = WorkerExit(2, "", _not_utf8(shown) + "\n")
    not_found = WorkerExit(2, "", _not_found(rid))
    for argv, want in ((["run", str(feature)], refused), (["submit", str(feature)], refused), (["status", rid], not_found),
                       (["explain", rid], not_found)):
        got = process_exit([sys.executable, "-P", "-m", "gherkai_cli", *argv, "--report-dir", report_dir], env=env, cwd=work)
        assert (got, tree(tmp_path)) == (want, before), argv


def test_viewing_commands_no_report_and_the_cloud_backend_do_not_check_utf8(tmp_path, monkeypatch):
    """同一个不能按 UTF-8 编码的值（进程内直接给带代理码元的字符串）：查看类的 status、explain 照常往下走、说未找到 run，不出现这一句；
    run --no-report 照常执行完；云端 submit 照常走到云端那一侧（比云端后端接口版本的那一步，替身让它以 2 结束、不连 AWS）。"""
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    bad = str(tmp_path.resolve() / "\udcff" / "reports")
    feature = str(_write_feature(tmp_path))
    rid = "20300101T000000Z-aaaaaa"
    assert cli_exit(["status", rid, "--report-dir", bad]) == Exit(2, "", _not_found(rid))
    assert cli_exit(["explain", rid, "--report-dir", bad]) == Exit(2, "", _not_found(rid))
    got = cli_exit(["run", feature, "--no-report", "--report-dir", bad])
    assert typed((got.code, parse_output(got.out), got.err)) == (0, _passed_tree(feature), _run_progress_of_some_run(feature))
    reached: list = []

    def data_versions_gate(target):
        reached.append(target.prefix)
        return 2

    monkeypatch.setattr(m, "_cloud_data_versions_gate", data_versions_gate)
    got = cli_exit(["submit", feature, "--backend", "cloud", "--region", "us-east-1", "--report-dir", bad])
    assert (got, reached, tree(tmp_path)) == (Exit(2, "", "plan: 1 job(s)  (default_engine=novaact)\n"), ["gherkai-"],
                                             {".": Dir(), "demo.feature": FEATURE})
