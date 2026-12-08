"""--expose-local 与两种 submit 的交接在命令行一侧的测试（ADR 0035 决策 1 到 3）。

证据边界：隧道服务是登记进 `tunnel.PROVIDERS` 的假实现，只模仿口子的外部表面（前置检查的用例改为对 `tunnel._import_sdk` 打桩、走
真实的 `NgrokTunnel`）；云端存储是记录调用的假句柄，不连 AWS、不联网。submit 与后台进程之间用真实的管道与线程
（`_inline_children`）：两端都是生产代码，文件结束、EPIPE、非阻塞读与 Ctrl-C 的 SIGINT 都是真实的。SDK 与 ngrok 服务的真实行为、
跨进程的会话不在这些用例的证据之内（ADR 0035「实测项」）；进程入口的读输入与信号处置、submit 写出 run 标识之后到达的 Ctrl-C、前台 run
与本机后台推进进程建 run 期间到达的 SIGINT 另有用例真的启动子进程（不起隧道）。后台进程对 SIGINT 的缺省处置由进程入口设下：线程
替身在线程里执行生产的入口函数，入口设下的信号处置记在替身上、不改测试进程，所以真实的缺省处置只由真实进程的用例核。

本机建 run 的边界检查与生命期锁（ADR 0054 决策三、四）在这里核前台 run 与本机 submit 两边同一情形同一句、会话先关再回报、推进期间
持锁：取锁、换名、改名都在真实文件系统上执行，文件系统类型经 conftest 的替身取本平台清单的第一项，只在要拒绝的用例里换成清单之外的
类型；起真实子进程、带 `real_filesystem` 标记的用例取宿主真实的类型（含真实内核上被拒的那一种）。
"""
from __future__ import annotations

import atexit
import errno
import json
import os
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import gherkai_cli.__main__ as m
from gherkai_core.adapters.run_store import run_dir
from gherkai_core.adapters.run_store.local import LocalRunStore
from gherkai_core.model import Job, JobResult, Scenario, Status, Step
from gherkai_core.schedule import Execution
from gherkai_core.serialize import instant_to_iso
from gherkai_runtime import compose, detached, handoff
from gherkai_runtime import tunnel as gtunnel

from _backend_data_versions import stub_backend_data_versions, with_interface
from _exits import (
    aws_requests, call_exit, CallExit, cli_exit, Dir, Exit, File, json_doc, KEEP_OPEN, matching, matching_text, parse_output,
    process_exit,
    raised_exit, Raised, running_process, tree, Tree, typed, wait_for_path, WorkerExit,
)
from _inline_children import daemon_logs, inline_children  # noqa: F401 —— 夹具：后台进程在线程里执行
from test_backend_cloud import (
    _PROFILE_CASES, _SUBMIT_PLAN_LINES, _TERMINAL_REMINDER, _arrange_profile_case, _backend_with_report_prefix,
    _isolate_project_config, _patch_cloud_handles,
)

ORIGIN = "http://localhost:3000"
PUBLIC = "https://t.ngrok-free.app"
TOKEN = "a" * 32
WARMUP = gtunnel.warmup_url_for(PUBLIC, TOKEN)
ESTABLISHED = f"隧道已建立：{ORIGIN} → {PUBLIC}（访问受本次运行专用的会话保护；持有隧道的 gherkai 进程退出时隧道随之关闭）"
# 假墙钟的起点：整秒，远离真实时刻，用例若读了真实的钟就对不上
T0 = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
FAR_FUTURE = datetime(2100, 1, 1, tzinfo=timezone.utc)
FIXED_RUN_ID = "20300102T030405Z-abcdef"


def _write_feature(tmp_path: Path) -> Path:
    f = tmp_path / "t.feature"
    f.write_text('Feature: t\n  Scenario: s\n    When "打开 http://localhost:3000/login"\n', encoding="utf-8")
    return f


def _run_dirs(root: Path) -> list[Path]:
    return sorted(d for d in root.iterdir() if d.is_dir()) if root.exists() else []


class FakeTunnel:
    """登记进 `tunnel.PROVIDERS` 的假隧道服务：只模仿口子的外部表面（前置检查、起隧道、返回对象的 close），记下调用与先后。

    `events` 与假墙钟共用：起隧道记 ("start", closes_at)、第一次关闭记 ("close",)。close 照口子的约定可以重复调用、只有第一次动作。"""

    def __init__(self) -> None:
        self.events: list[tuple] = []
        self.made = 0
        self.starts: list[dict] = []
        self.closed = False
        self.start_error: BaseException | None = None
        self.on_start = None  # 起隧道时（在起隧道的那个线程里）、返回之前调用

    def provider(self) -> "FakeTunnel":
        self.made += 1
        return self

    def check_prerequisites(self) -> None:
        self.events.append(("prereq",))

    def start(self, local_origin, *, closes_at, timeout_s=gtunnel.START_TIMEOUT_S):
        self.events.append(("start", closes_at))
        self.starts.append({"local_origin": local_origin, "closes_at": closes_at, "timeout_s": timeout_s})
        if self.on_start is not None:
            self.on_start()
        if self.start_error is not None:
            raise self.start_error
        return gtunnel.TunnelInfo(url=PUBLIC, local_origin=gtunnel.normalize_origin(local_origin), warmup_url=WARMUP,
                                  closer=self._close)

    def _close(self) -> None:
        if not self.closed:
            self.closed = True
            self.events.append(("close",))


class Clock:
    """`compose.now` 的替身：每读一次前进一秒，读数记进与假隧道服务共用的事件表，用来核对先后。"""

    def __init__(self, events: list, t0: datetime = T0) -> None:
        self.events = events
        self.t = t0

    def __call__(self) -> datetime:
        t = self.t
        self.t += timedelta(seconds=1)
        self.events.append(("now", t))
        return t


@pytest.fixture
def tunnel_service(monkeypatch) -> FakeTunnel:
    fake = FakeTunnel()
    monkeypatch.setitem(gtunnel.PROVIDERS, "ngrok", fake.provider)
    return fake


@pytest.fixture
def advanced(monkeypatch) -> list:
    """把后台推进进程的推进换成记录调用的函数：不起 worker，记下它收到的运行定义。"""
    calls: list = []
    monkeypatch.setattr(detached, "advance_local_run", lambda advancer, meta, **kw: calls.append((advancer, meta)))
    return calls


@pytest.fixture
def interrupt_submit(monkeypatch):
    """在后台进程的线程里给主线程（submit）发 SIGINT，等 submit 打出含 `marker` 的那一句之后再返回：Ctrl-C 落在 submit 等待期间。"""
    main_ident = threading.main_thread().ident
    seen: dict[str, threading.Event] = {}
    real_progress = m._progress

    def progress(*a, **k):
        real_progress(*a, **k)
        text = " ".join(str(x) for x in a)
        for marker, ev in seen.items():
            if marker in text:
                ev.set()

    monkeypatch.setattr(m, "_progress", progress)

    def make(marker: str):
        ev = seen.setdefault(marker, threading.Event())

        def interrupt() -> None:
            signal.pthread_kill(main_ident, signal.SIGINT)
            assert ev.wait(5), f"submit 没有在 5 秒内打出「{marker}」"
        return interrupt
    return make


def _local_submit_argv(tmp_path: Path, *extra: str) -> list[str]:
    return ["submit", str(_write_feature(tmp_path)), "--report-dir", str(tmp_path / "reports"),
            "--region", "us-east-1", *extra]


def _cloud_submit_argv(tmp_path: Path, *extra: str) -> list[str]:
    return ["submit", str(_write_feature(tmp_path)), "--backend", "cloud", "--region", "us-east-1", *extra]


def _fake_schedule(box: dict):
    def fake_schedule(run_meta, engines, sink, opts=None, on_job_complete=None, on_event=None):
        box["run_meta"] = run_meta
        return Execution(run_meta=run_meta, stopped_by=None, duration_ms=0.0,
                         results=tuple(JobResult(job=j, status=Status.PASSED) for j in run_meta.jobs))
    return fake_schedule


# ---- 前台 run（ADR 0035 决策 3「前台 `run`」）----

def _foreground_started_line(run_id: str) -> str:
    """`_write_feature` 写的 feature 在前台 run 开始执行时标准错误里的那一行（含行尾）：缺省引擎 novaact、目标 desktop/web。"""
    return (f"run_id={run_id}  开始运行：启动 worker 建立AgentCore 云端浏览器会话（将产生 AWS 费用）  max_concurrency=4 "
            "default_job_timeout=按目标缺省 ...\n")


def _one_passed_job_summary(feat: Path) -> list:
    """`_write_feature` 写的那一个 job 判 passed、总时长为 0 时，前台 run 的标准输出经 `parse_output` 读出的整份内容。"""
    return ["", Tree([(0, "运行结果  总状态: passed"), (1, "总墙钟时长: 0.0s"), (1, f"job '{feat}:2': passed")])]


def _fix_first_run_id(monkeypatch) -> None:
    """建 run 的一方第一次生成的 run_id 固定成 `FIXED_RUN_ID`，之后再生成的各不相同（随机尾依次是 000001、000002……）：输出与记录里的
    标识要是另生成的、不是建成的那一个，就对不上 `FIXED_RUN_ID`。"""
    made = iter(range(1 << 24))

    def new_run_id(at=None):
        n = next(made)
        return FIXED_RUN_ID if n == 0 else f"20300102T030405Z-{n:06x}"

    monkeypatch.setattr(compose, "new_run_id", new_run_id)


def _fix_result_id(monkeypatch) -> None:
    """判定明细的点名标识依次是 0000000000000001、0000000000000002……：标识的随机数换成按次递增，生成标识的仍是生产代码。"""
    from gherkai_core import named_details

    drawn = iter(range(1, 1 << 24))
    monkeypatch.setattr(named_details, "secrets", types.SimpleNamespace(token_hex=lambda nbytes: f"{next(drawn):0{2 * nbytes}x}"))


def _built_run_meta(feat: Path, *, through_tunnel: bool):
    """与 `_written_run_meta` 同样的输入下生成的运行定义本身（前台 run 交给 schedule 的那个 RunMeta）：各层数据类按关键字列全字段。"""
    from gherkai_core.model import RunMeta, Target

    scope = f"{feat}:2"
    address = PUBLIC if through_tunnel else ORIGIN
    step = Step(index=0, keyword="When", text=f'"打开 {address}/login"', argument=None)
    job = Job(scope_id=scope, scope_name="s", engine="novaact", scenarios=(Scenario(id=scope, name="s", steps=(step,)),),
              assertion_votes=1, timeout_s=300.0, target=Target(device="desktop", ui_kind="web", app=None), device_request=None)
    return RunMeta(
        run_id=FIXED_RUN_ID, created_at="2030-01-02T03:04:05+00:00", jobs=(job,), deadline_at="2030-01-02T03:29:15+00:00",
        worker_protocol_version=2, extra_http_headers=(("ngrok-skip-browser-warning", "1"),) if through_tunnel else None,
        max_concurrency=4, steps_dir=None, worker_variant=None, worker_task_defs=None, cli_version="1.5.0",
        session_warmup_url=WARMUP if through_tunnel else None)


def _tunnel_started_once() -> list:
    """钟固定在 T0 时 `_write_feature` 写的 feature 的 run 起一次隧道，假隧道服务记下的整份调用：到点时刻 03:34:15 是运行期限 03:29:15
    加 300 秒，时限是起隧道的缺省值 20 秒。"""
    return [{"local_origin": ORIGIN, "closes_at": datetime(2030, 1, 2, 3, 34, 15, tzinfo=timezone.utc), "timeout_s": 20.0}]


def test_run_expose_local_maps_jobs_and_injects_headers(tmp_path, monkeypatch, tunnel_service):
    """run --expose-local：job 文本中的 origin → 干净的隧道地址；skip 头与会话预热地址一起进 RunMeta（ADR 0035 决策 2/4；0051 决策 13）；
    公网地址那一行是三种组合共用的那一句。"""
    from _exits import installed_as

    _fix_first_run_id(monkeypatch)
    monkeypatch.setattr(compose, "now", lambda: T0)
    installed_as(monkeypatch, "1.5.0")
    box: dict = {}
    monkeypatch.setattr(m, "schedule", _fake_schedule(box))
    feat = _write_feature(tmp_path)
    got = cli_exit(["run", str(feat), "--no-report", "--expose-local", ORIGIN])
    assert (got.code, parse_output(got.out), got.err) == (
        0, _one_passed_job_summary(feat), _plan_lines(feat) + ESTABLISHED + "\n" + _foreground_started_line(FIXED_RUN_ID))
    # step 里换成干净的隧道地址，不内嵌凭据、不附令牌；skip 头与预热地址随 definition 走
    assert typed(box["run_meta"]) == typed(_built_run_meta(feat, through_tunnel=True))
    assert typed(tunnel_service.starts) == typed(_tunnel_started_once())


def _fix_run_id_random_tail(monkeypatch) -> None:
    """run_id 的随机尾第一次取是 abcdef，之后每次各不相同（000001、000002……）；时间前缀照常由生产代码按创建时刻取。创建时刻是 T0 时，
    建 run 的一方生成的第一个 run_id 恰是 `FIXED_RUN_ID`，输出与记录里的标识要是另生成的就对不上。"""
    drawn = iter(range(1 << 24))

    def token_hex(nbytes):
        n = next(drawn)
        return "abcdef" if n == 0 else f"{n:06x}"

    monkeypatch.setattr(compose, "secrets", types.SimpleNamespace(token_hex=token_hex))


def test_run_takes_the_creation_instant_before_starting_the_tunnel_and_closes_it_at_exit(tmp_path, monkeypatch,
                                                                                          tunnel_service):
    """前台 run 的次序（ADR 0035 决策 3「三种组合的宿主与次序」）：先取创建时刻，再起隧道，再生成运行定义；隧道的到点时刻是运行期限加
    300 秒；run_id 的时间前缀取同一次读数。会话经 atexit 关闭：执行期间不关，退出时关（ADR 0035 决策 3「寿命」）。"""
    from _exits import installed_as

    box: dict = {}
    registered: list = []
    monkeypatch.setattr(compose, "now", Clock(tunnel_service.events))
    _fix_run_id_random_tail(monkeypatch)
    installed_as(monkeypatch, "1.5.0")
    monkeypatch.setattr(m, "schedule", _fake_schedule(box))
    monkeypatch.setattr(atexit, "register", lambda fn, *a, **k: registered.append(fn) or fn)
    feat = _write_feature(tmp_path)
    got = cli_exit(["run", str(feat), "--no-report", "--expose-local", ORIGIN])
    assert (got.code, parse_output(got.out), got.err) == (
        0, _one_passed_job_summary(feat), _plan_lines(feat) + ESTABLISHED + "\n" + _foreground_started_line(FIXED_RUN_ID))
    # 钟的第一次读数 T0 是创建时刻，在起隧道之前；到点时刻 03:34:15 是运行期限 03:29:15 加 300 秒
    assert tunnel_service.events == [("prereq",), ("now", T0), ("start", datetime(2030, 1, 2, 3, 34, 15, tzinfo=timezone.utc)),
                                     ("now", T0 + timedelta(seconds=1))]
    assert typed(tunnel_service.starts) == typed(_tunnel_started_once())
    # 运行定义的创建时刻、run_id 的时间前缀与运行期限都取自那一次读数
    assert typed(box["run_meta"]) == typed(_built_run_meta(feat, through_tunnel=True))
    # 登记给 atexit 的只有起隧道得到的那个会话的 close，执行期间没有关
    assert ([(type(getattr(fn, "__self__", None)), getattr(fn, "__name__", None)) for fn in registered],
            tunnel_service.closed) == ([(gtunnel.TunnelInfo, "close")], False)
    registered[0]()
    assert tunnel_service.closed


def test_run_wires_session_warmup_url_into_local_engines(tmp_path, monkeypatch, tunnel_service):
    """同步本机 run：注给 build_engines 的预热地址与写进 definition 的是同一个值（ADR 0051 决策 13）——预热地址四处接线之一；
    丢了它 worker 会按 definition 完整性判 precheck_failed，而单测 fake 掉 schedule 后没有任何事能暴露这一处漏接。"""
    from _exits import installed_as

    installed_as(monkeypatch, "1.5.0")
    box: dict = {}
    real_build = m.compose.build_engines

    def spy_build(**kwargs):
        box["kwargs"] = kwargs
        return real_build(run_id=kwargs["run_id"], cli_version=kwargs["cli_version"])

    monkeypatch.setattr(m.compose, "build_engines", spy_build)
    monkeypatch.setattr(m, "schedule", _fake_schedule(box))
    _fix_first_run_id(monkeypatch)
    monkeypatch.setattr(compose, "now", lambda: T0)
    feat = _write_feature(tmp_path)
    got = cli_exit(["run", str(feat), "--no-report", "--expose-local", ORIGIN])
    assert (got.code, parse_output(got.out), got.err) == (
        0, _one_passed_job_summary(feat), _plan_lines(feat) + ESTABLISHED + "\n" + _foreground_started_line(FIXED_RUN_ID))
    assert typed(box["kwargs"]) == typed({
        "no_artifacts": True, "event_log": None, "nova_logs_dir": None, "midscene_run_dir": None, "region": "us-east-1",
        "profile": None, "extra_http_headers": {"ngrok-skip-browser-warning": "1"}, "session_warmup_url": WARMUP,
        "steps_dir": None, "run_id": FIXED_RUN_ID, "cli_version": "1.5.0", "worker_log": None})
    assert typed(box["run_meta"]) == typed(_built_run_meta(feat, through_tunnel=True))


def test_run_without_expose_local_zero_change(tmp_path, monkeypatch, tunnel_service):
    """不给 --expose-local：隧道服务一次都没有构造（前置检查也不做），meta 无 headers（默认路径零变化，ADR 0035 边界）。"""
    from _exits import installed_as

    box: dict = {}
    monkeypatch.setattr(m, "schedule", _fake_schedule(box))
    _fix_first_run_id(monkeypatch)
    monkeypatch.setattr(compose, "now", lambda: T0)
    installed_as(monkeypatch, "1.5.0")
    feat = _write_feature(tmp_path)
    got = cli_exit(["run", str(feat), "--no-report"])
    assert (got.code, parse_output(got.out), got.err) == (
        0, _one_passed_job_summary(feat), _plan_lines(feat) + _foreground_started_line(FIXED_RUN_ID))
    assert tunnel_service.made == 0
    assert typed(box["run_meta"]) == typed(_built_run_meta(feat, through_tunnel=False))


def test_run_tunnel_failure_prints_the_sentence_as_is_and_exits_2(tmp_path, monkeypatch, tunnel_service):
    """隧道起不来：原样打印隧道给出的那一句（不另加前缀）、退出码 2，不开始执行；会话没有建成，所以没有关闭调用。"""
    sentence = "隧道没有建成：authentication failed（ERR_NGROK_105）。"
    tunnel_service.start_error = gtunnel.TunnelError(sentence)
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("隧道起不来时不该开始执行"))
    feat = _write_feature(tmp_path)
    assert cli_exit(["run", str(feat), "--no-report", "--expose-local", ORIGIN]) == Exit(
        2, "", _plan_lines(feat) + sentence + "\n")
    assert not tunnel_service.closed


def test_ctrl_c_while_starting_the_tunnel_stops_run_with_one_sentence(tmp_path, monkeypatch, tunnel_service):
    """前台 run 在起隧道期间按 Ctrl-C：一句「已停止，没有开始执行。」、退出码 130，不打回溯，不开始执行、不落库；与本机 submit 在同一
    时段被中断时一样只给一句说明。"""
    tunnel_service.start_error = KeyboardInterrupt()
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("起隧道被中断时不该开始执行"))
    monkeypatch.setattr(compose, "now", lambda: T0)
    reports = tmp_path / "reports"
    feat = _write_feature(tmp_path)
    assert cli_exit(["run", str(feat), "--report-dir", str(reports), "--expose-local", ORIGIN]) == Exit(
        130, "", _plan_lines(feat) + "已停止，没有开始执行。\n")
    assert typed(tunnel_service.starts) == typed(_tunnel_started_once()) and not reports.exists()


def _report_dir_is_a_file(tmp_path: Path) -> tuple[Path, int]:
    occupied = tmp_path / "reports"
    occupied.write_text("not a directory", encoding="utf-8")
    return occupied, errno.ENOTDIR


def _report_dir_under_a_closed_directory(tmp_path: Path) -> tuple[Path, int]:
    if os.geteuid() == 0:
        pytest.skip("root 不受目录权限限制")
    closed = tmp_path / "closed"
    closed.mkdir(mode=0o000)
    return closed / "reports", errno.EACCES


def _report_dir_is_a_symlink_loop(tmp_path: Path) -> tuple[Path, int]:
    (tmp_path / "loop-a").symlink_to(tmp_path / "loop-b")
    (tmp_path / "loop-b").symlink_to(tmp_path / "loop-a")
    return tmp_path / "loop-a", errno.ELOOP


@pytest.mark.parametrize("arrange", [_report_dir_is_a_file, _report_dir_under_a_closed_directory,
                                     _report_dir_is_a_symlink_loop], ids=["file", "no-permission", "symlink-loop"])
@pytest.mark.parametrize("command", ["run", "submit"])
def test_report_dir_that_cannot_be_opened_is_reported_before_the_tunnel_as_a_record_write_failure(
        command, arrange, tmp_path, monkeypatch, tunnel_service, inline_children, advanced):
    """报告目录打不开（位置被文件占着、上级没有权限、符号链接成环）：run 与本机 submit 在前置检查里给出写记录失败的同一句，退出码 2、
    不打回溯（ADR 0054 决策四：这类失败按写记录失败报，不当作判断不了）；不补全运行定义、不起隧道，submit 不启动后台推进进程。"""
    target, code = arrange(tmp_path)
    monkeypatch.setattr(m, "_complete_local_definition", _forbid("补全本机运行定义"))
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("写记录失败时不该开始执行"))
    extra = ["--region", "us-east-1"] if command == "submit" else []
    try:
        got = cli_exit([command, str(_write_feature(tmp_path)), "--report-dir", str(target), *extra, "--expose-local", ORIGIN])
    finally:
        if target.parent.name == "closed":
            target.parent.chmod(0o755)
    assert got == Exit(
        2, "", f"在报告目录 {target} 里写这个 run 的记录失败：[Errno {code}] {os.strerror(code)}: '{target}'。"
               "还没有开始执行；请检查这个目录的读写权限与所在磁盘的剩余空间后重新执行。\n")
    assert tunnel_service.starts == [] and inline_children.children == []


def test_run_event_store_failure_after_the_record_exits_2_and_leaves_the_run_pending(tmp_path, monkeypatch):
    """前台 run 的记录已写下、建事件库失败（sqlite3.Error 不是 OSError）：说明记录已写下、停在 pending，给出把它记为已结束的 settle-runs
    整条命令再重新执行（经 submit 报出的那一句说重新提交），退出码 2、不打回溯。起好隧道之后装上的中断处理器在这个出口同样恢复原状。"""
    from gherkai_core.adapters import event_log

    def broken_event_log(path):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(event_log, "SqliteEventLog", broken_event_log)
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("准备执行用的文件失败时不该开始执行"))
    _fix_first_run_id(monkeypatch)
    monkeypatch.setattr(compose, "now", lambda: T0)
    reports = tmp_path / "reports"
    feat = _write_feature(tmp_path)
    before = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))
    got = cli_exit(["run", str(feat), "--report-dir", str(reports)])
    assert got == Exit(2, "", _plan_lines(feat) + (
        f"run {FIXED_RUN_ID} 的记录已经写下，但在报告目录 {reports} 里准备执行用的文件失败：unable to open database file。"
        "还没有开始执行，这个 run 在记录里停在 pending。请检查这个目录所在磁盘的剩余空间与读写权限，再用 "
        f"gherkai settle-runs {FIXED_RUN_ID} --backend local --report-dir {reports} 把这个 run 记为已结束，然后重新执行。\n"))
    assert (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)) == before
    assert _run_dirs(reports) == [reports / FIXED_RUN_ID]
    assert json_doc((reports / FIXED_RUN_ID / "run_state.json").read_bytes().decode("utf-8"), end="") == {
        "run_id": FIXED_RUN_ID, "status": "pending", "started_at": "2030-01-02T03:04:05+00:00", "claim_count": 0,
        "jobs": [{"scope_id": f"{feat}:2", "status": "pending", "session_id": None}]}


def _raise_signal_at(when: str, monkeypatch, signum: int = signal.SIGINT) -> None:
    """在前台 run 起好隧道之后、启动第一个 job 之前的某一步里给本进程发一次真实的信号（`signal.raise_signal`；用例在主线程里执行，命令
    装的只记标志的处理器照常收到）。when：`before-the-call` 在建 run 的 store 装配时（建 run 的调用开始之前）；`before-rename`、
    `after-rename` 在建 run 的调用里，真实的改名之前或之后；`after-the-call` 在建 run 返回之后、建事件库时；`assembling-engines` 在
    建 run 之后、装配引擎时；`finalize` 在前台进程按中断做结束写的那一步的入口（RunPersistence.finalize 被调用、还没有写的时候）。"""
    if when == "before-the-call":
        real_build = compose.build_local_stores
        calls: list = []

        def build(**kw):
            calls.append(kw)
            if len(calls) == 1:  # 说明读运行态时还会再装配一次，那一次不发
                signal.raise_signal(signum)
            return real_build(**kw)

        monkeypatch.setattr(compose, "build_local_stores", build)
    elif when == "after-the-call":
        from gherkai_core.adapters import event_log

        real_event_log = event_log.SqliteEventLog

        def make_event_log(path):
            signal.raise_signal(signum)
            return real_event_log(path)

        monkeypatch.setattr(event_log, "SqliteEventLog", make_event_log)
    elif when == "assembling-engines":
        real_engines = compose.build_engines

        def build_engines(**kw):
            signal.raise_signal(signum)
            return real_engines(**kw)

        monkeypatch.setattr(compose, "build_engines", build_engines)
    elif when == "finalize":
        from gherkai_core.persist import RunPersistence

        real_finalize = RunPersistence.finalize

        def finalize(self, execution):
            signal.raise_signal(signum)
            return real_finalize(self, execution)

        monkeypatch.setattr(RunPersistence, "finalize", finalize)
    else:
        real_rename = os.rename

        def rename(src, dst, *a, **k):
            if not Path(src).name.startswith(run_dir.STAGING_PREFIX):
                return real_rename(src, dst, *a, **k)
            if when == "before-rename":
                signal.raise_signal(signum)
            real_rename(src, dst, *a, **k)
            if when == "after-rename":
                signal.raise_signal(signum)

        monkeypatch.setattr(os, "rename", rename)


def _ended_by_the_interrupt_line(reports) -> str:
    return (f"已停止：run {FIXED_RUN_ID} 已因中断记为已结束，没有 job 开始执行；"
            f"可用 gherkai status {FIXED_RUN_ID} --backend local --report-dir {reports} 查看。")


def _interrupt_end_written(reports: Path) -> tuple:
    """前台进程结束了以 `FIXED_RUN_ID` 建成的 run 之后报告目录里留下的：目录里的各项、run_state.json 的整份内容（按 `json_doc` 读出）、
    报告是否已生成。"""
    run = reports / FIXED_RUN_ID
    return (sorted(os.listdir(reports)), json_doc((run / "run_state.json").read_bytes().decode("utf-8"), end=""),
            (run / "index.html").is_file())


def _ended_by_the_interrupt_written(feat: Path) -> tuple:
    """钟固定在 T0、`_write_feature` 写的 feature 建成的 run 由前台进程按「使用方中断」结束之后，`_interrupt_end_written` 应取回的整份内容：
    run 记 aborted，唯一的 job 记 skipped，各带那一句，报告已生成。"""
    return ([FIXED_RUN_ID], {
        "run_id": FIXED_RUN_ID, "status": "aborted", "started_at": "2030-01-02T03:04:05+00:00",
        "ended_at": "2030-01-02T03:04:05+00:00", "message": "收到中断信号，余下的 job 不再启动", "claim_count": 0,
        "jobs": [{"scope_id": f"{feat}:2", "status": "skipped", "session_id": None, "message": "收到中断信号，本 job 没有启动"}]},
        True)


@pytest.mark.parametrize("when", ["before-the-call", "before-rename", "after-rename", "after-the-call", "assembling-engines"])
def test_ctrl_c_around_creating_the_run_ends_the_run_it_created(when, tmp_path, monkeypatch, lock_holder):
    """前台 run 起好隧道之后收到真实的 SIGINT：只记标志的处理器已装上，信号不打断正在做的一步，退出码 130，标准输出为空、不打回溯，命令
    结束之后信号的处置恢复原状。建 run 之前看到中断（信号在建 run 的调用开始之前到达）：不建 run、什么都没有留下，与起隧道期间被中断是
    同一句。信号在建 run 的调用里（改名之前或之后）、建事件库时或装配引擎时到达：run 照常建成，调用 schedule 之前看到中断，不启动任何
    job，这个进程持着锁、就是推进器，由它自己按「使用方中断」那一行做结束写并生成报告（ADR 0035 决策 3「前台 `run`」一条），末句说这个
    run 已因中断记为已结束；持有者收到的描述符与 run 目录同 inode、进程退出之前另开一次取锁得到「已被持有」。"""
    _fix_first_run_id(monkeypatch)
    monkeypatch.setattr(compose, "now", lambda: T0)
    _raise_signal_at(when, monkeypatch)
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("启动第一个 job 之前已收到中断时不该调用 schedule"))
    reports = tmp_path / "reports"
    feat = _write_feature(tmp_path)
    got = cli_exit(["run", str(feat), "--report-dir", str(reports)])
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler  # 命令装的处理器已恢复
    if when == "before-the-call":
        assert got == Exit(130, "", _plan_lines(feat) + "已停止，没有开始执行。\n")
        assert (os.listdir(reports) if reports.exists() else []) == [] and lock_holder.fds == []
        return
    assert got == Exit(130, "", _plan_lines(feat) + _ended_by_the_interrupt_line(reports) + "\n")
    assert _interrupt_end_written(reports) == _ended_by_the_interrupt_written(feat)
    run = reports / FIXED_RUN_ID
    (fd,) = lock_holder.fds
    assert _same_inode(fd, run)
    another = os.open(run, os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert run_dir.try_lock(another).state is run_dir.LockState.HELD
    finally:
        os.close(another)


@pytest.mark.parametrize("second", ["assembling-engines", "finalize"])
def test_ctrl_c_twice_around_creating_the_run_still_ends_it_by_the_interrupt(second, tmp_path, monkeypatch):
    """建 run 期间按一次 Ctrl-C、之后再按一次（第二次在装配引擎时，或在前台进程开始做那次结束写的入口）：两次都只记下，run 照常建成，
    由前台进程自己按「使用方中断」做结束写、生成报告；说已因中断记为已结束的那一句与记录、报告一致，退出码 130，不打回溯。"""
    _fix_first_run_id(monkeypatch)
    monkeypatch.setattr(compose, "now", lambda: T0)
    _raise_signal_at("after-rename", monkeypatch)
    _raise_signal_at(second, monkeypatch)
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("启动第一个 job 之前已收到中断时不该调用 schedule"))
    reports = tmp_path / "reports"
    feat = _write_feature(tmp_path)
    assert cli_exit(["run", str(feat), "--report-dir", str(reports)]) == Exit(
        130, "", _plan_lines(feat) + _ended_by_the_interrupt_line(reports) + "\n")
    assert _interrupt_end_written(reports) == _ended_by_the_interrupt_written(feat)


def test_sigterm_before_the_first_job_ends_the_run_by_the_interrupt_and_exits_143(tmp_path, monkeypatch):
    """建 run 之后、启动第一个 job 之前收到的 SIGTERM 由同一个处理器记下：与 Ctrl-C 同一个出口（不启动 job，由前台进程自己按「使用方
    中断」做结束写、生成报告，同一句说明），退出码按信号取 143；SIGTERM 的处置随后恢复原状。"""
    _fix_first_run_id(monkeypatch)
    monkeypatch.setattr(compose, "now", lambda: T0)
    _raise_signal_at("assembling-engines", monkeypatch, signum=signal.SIGTERM)
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("启动第一个 job 之前已收到中断时不该调用 schedule"))
    before = signal.getsignal(signal.SIGTERM)
    reports = tmp_path / "reports"
    feat = _write_feature(tmp_path)
    assert cli_exit(["run", str(feat), "--report-dir", str(reports)]) == Exit(
        143, "", _plan_lines(feat) + _ended_by_the_interrupt_line(reports) + "\n")
    assert _interrupt_end_written(reports) == _ended_by_the_interrupt_written(feat)
    assert signal.getsignal(signal.SIGTERM) is before


def test_ctrl_c_before_the_first_job_without_a_record_says_nothing_started(tmp_path, monkeypatch):
    """`--no-report` 没有记录：装配引擎时收到的 Ctrl-C 在调用 schedule 之前看到，不启动任何 job，与建 run 之前被中断同一句，130。"""
    _raise_signal_at("assembling-engines", monkeypatch)
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("启动第一个 job 之前已收到中断时不该调用 schedule"))
    feat = _write_feature(tmp_path)
    assert cli_exit(["run", str(feat), "--no-report"]) == Exit(130, "", _plan_lines(feat) + "已停止，没有开始执行。\n")


def _foreground_report_lines(run: Path) -> str:
    """前台 run 生成报告之后标准错误末尾的几行（含开头的空行与各行行尾）；run 是 run 目录。"""
    return (f"\n报告: file://{run}/index.html\n"
            f"运行元信息: file://{run}/run_meta.json、file://{run}/run_state.json\n"
            f"判定明细: file://{run}/jobs\n")


@pytest.mark.parametrize("record", [True, False], ids=["with-record", "no-report"])
def test_an_interrupt_before_the_first_job_does_not_announce_the_start(record, tmp_path, monkeypatch):
    """启动第一个 job 之前已收到中断（这里在装配引擎时发出真实的 SIGINT）：看标志在打出开场提示之前，标准错误里没有「开始运行：…（将产生
    AWS 费用）」那一行，只有没有 job 开始执行的那一句。对照：没有中断时同一条命令打出这一行。"""
    _fix_first_run_id(monkeypatch)
    reports = tmp_path / "reports"
    feat = _write_feature(tmp_path)
    argv = ["run", str(feat), *(["--report-dir", str(reports)] if record else ["--no-report"])]

    def passing_schedule(run_meta, engines, sink, opts=None, on_job_complete=None, on_event=None):
        results = tuple(JobResult(job=j, status=Status.PASSED) for j in run_meta.jobs)
        for jr in results:
            if on_job_complete is not None:
                on_job_complete(jr)
        return Execution(run_meta=run_meta, results=results, stopped_by=None, duration_ms=0.0)

    monkeypatch.setattr(m, "schedule", passing_schedule)
    got = cli_exit(argv)
    reported = _foreground_report_lines(reports / FIXED_RUN_ID) if record else ""
    assert (got.code, parse_output(got.out), got.err) == (
        0, _one_passed_job_summary(feat), _plan_lines(feat) + _foreground_started_line(FIXED_RUN_ID) + reported)
    if record:
        import shutil

        shutil.rmtree(reports)
    _fix_first_run_id(monkeypatch)  # 第二次执行同样只有第一次生成的是 FIXED_RUN_ID
    _raise_signal_at("assembling-engines", monkeypatch)
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("启动第一个 job 之前已收到中断时不该调用 schedule"))
    stopped = _ended_by_the_interrupt_line(reports) if record else "已停止，没有开始执行。"
    assert cli_exit(argv) == Exit(130, "", _plan_lines(feat) + stopped + "\n")


def _written_run_meta(feat: Path, *, through_tunnel: bool) -> dict:
    """钟固定在 T0、run_id 固定成 `FIXED_RUN_ID`、本机的发行版本定为 1.5.0 时，`_write_feature` 写的 feature 的运行定义（run_meta.json
    的整份内容）。through_tunnel：带 --expose-local，step 里换成干净的隧道地址，另带 skip 头与会话预热地址（令牌是明文）。"""
    scope = f"{feat}:2"
    address = PUBLIC if through_tunnel else ORIGIN
    return {
        "schema_version": 2, "cli_version": "1.5.0", "worker_protocol_version": 2, "run_id": FIXED_RUN_ID,
        "created_at": "2030-01-02T03:04:05+00:00", "deadline_at": "2030-01-02T03:29:15+00:00",
        "jobs": [{
            "scope_id": scope, "scope_name": "s", "engine": "novaact",
            "scenarios": [{"id": scope, "name": "s", "steps": [{"index": 0, "keyword": "When", "text": f'"打开 {address}/login"'}]}],
            "assertion_votes": 1, "timeout_s": 300.0, "target": {"device": "desktop", "ui_kind": "web"}, "device_request": None}],
        "extra_http_headers": {"ngrok-skip-browser-warning": "1"} if through_tunnel else None, "max_concurrency": 4,
        "steps_dir": None, "worker_variant": None, "worker_task_defs": None,
        "session_warmup_url": WARMUP if through_tunnel else None}


def _passed_foreground_run_doc(feat: Path) -> dict:
    """`_write_feature` 写的 feature 由 `_fake_schedule` 判 passed 时前台 `run --no-report --json` 输出的整份文档：钟固定在 T0、run_id
    固定成 `FIXED_RUN_ID`、本机的发行版本定为 1.5.0，不带 --expose-local。"""
    return {
        "run_id": FIXED_RUN_ID, "run_meta": _written_run_meta(feat, through_tunnel=False),
        "status": "passed", "message": None, "duration_ms": 0.0, "total_tokens": None, "total_time_worked_s": None,
        "jobs": [{"scope_id": f"{feat}:2", "status": "passed", "duration_ms": None, "total_tokens": None,
                  "total_time_worked_s": None, "session_id": None, "error_type": None, "message": None, "report_refs": [],
                  "scenarios": []}],
    }


def test_run_keeps_an_ignored_sigint_ignored(tmp_path, monkeypatch):
    """SIGINT 进入命令时已被忽略（像非交互 shell 起的后台作业）：起好隧道之后不为它装处理器，装配引擎时收到的真实 SIGINT 不被记下，照常
    执行、输出汇总，按判定以 0 结束；命令结束之后 SIGINT 仍是忽略。"""
    from _exits import installed_as

    _fix_first_run_id(monkeypatch)
    monkeypatch.setattr(compose, "now", lambda: T0)
    installed_as(monkeypatch, "1.5.0")
    _raise_signal_at("assembling-engines", monkeypatch)
    box: dict = {}
    monkeypatch.setattr(m, "schedule", _fake_schedule(box))
    feat = _write_feature(tmp_path)
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        got = cli_exit(["run", str(feat), "--no-report", "--json"])
        after = signal.getsignal(signal.SIGINT)
    finally:
        signal.signal(signal.SIGINT, previous)
    assert (got.code, json_doc(got.out), got.err) == (
        0, _passed_foreground_run_doc(feat), _plan_lines(feat) + _foreground_started_line(FIXED_RUN_ID))
    assert typed(box["run_meta"]) == typed(_built_run_meta(feat, through_tunnel=False)) and after is signal.SIG_IGN


def test_run_interrupted_right_after_restoring_leaves_no_handler_behind(tmp_path, monkeypatch):
    """前台 `run` 执行结束、恢复处理器时恰在恢复 SIGINT 之后收到真实的 SIGINT：这个中断落在命令的处理之外，以 KeyboardInterrupt 冒出
    main；两个信号的处置都已复原（先恢复 SIGTERM，它不留在只记标志的处理器上）；汇总在恢复之前已经写完。"""
    from _exits import installed_as, raised_exit
    from test_settle_runs import _sigint_right_after_restoring_it

    _fix_first_run_id(monkeypatch)
    monkeypatch.setattr(compose, "now", lambda: T0)
    installed_as(monkeypatch, "1.5.0")
    monkeypatch.setattr(m, "schedule", _fake_schedule({}))
    feat = _write_feature(tmp_path)
    before = signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)
    injected = _sigint_right_after_restoring_it(monkeypatch)
    got = raised_exit(m.main, ["run", str(feat), "--no-report", "--json"], interrupt=True)
    after = signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)
    assert (got.value, json_doc(got.out), got.err, injected, after) == (
        Raised(KeyboardInterrupt, ""), _passed_foreground_run_doc(feat), _plan_lines(feat) + _foreground_started_line(FIXED_RUN_ID),
        [before[0]], before)


def test_ctrl_c_again_while_ending_the_interrupted_run_does_not_cut_the_end_write(tmp_path, monkeypatch):
    """建 run 之后被中断、前台进程正在做那次结束写时又按了一次 Ctrl-C（这里在真实的结束写里发出）：只记下，不打断结束写与生成报告，
    结果与只按一次相同，不打回溯。"""
    _fix_first_run_id(monkeypatch)
    monkeypatch.setattr(compose, "now", lambda: T0)
    _raise_signal_at("after-the-call", monkeypatch)
    real_end_run = LocalRunStore.end_run

    def end_run(self, run_id, ending, *, ended_at):
        signal.raise_signal(signal.SIGINT)
        return real_end_run(self, run_id, ending, ended_at=ended_at)

    monkeypatch.setattr(LocalRunStore, "end_run", end_run)
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("启动第一个 job 之前已收到中断时不该调用 schedule"))
    reports = tmp_path / "reports"
    feat = _write_feature(tmp_path)
    assert cli_exit(["run", str(feat), "--report-dir", str(reports)]) == Exit(
        130, "", _plan_lines(feat) + _ended_by_the_interrupt_line(reports) + "\n")
    assert _interrupt_end_written(reports) == _ended_by_the_interrupt_written(feat)


def test_end_write_failure_after_an_interrupt_before_execution_is_reported_without_a_traceback(tmp_path, monkeypatch):
    """建 run 之后被中断、那次结束写本身失败（磁盘写不进）：不说已记为已结束，也不说有 job 在记录里仍为 running（没有 job 启动过）；
    一句说明发生了什么、记录停在未结束、给出把它记为已结束的 settle-runs 整条命令，退出码仍按信号取 130，不打回溯；run 停在 pending。"""
    _fix_first_run_id(monkeypatch)
    monkeypatch.setattr(compose, "now", lambda: T0)
    _raise_signal_at("after-the-call", monkeypatch)

    def end_run(self, run_id, ending, *, ended_at):
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    monkeypatch.setattr(LocalRunStore, "end_run", end_run)
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("启动第一个 job 之前已收到中断时不该调用 schedule"))
    reports = tmp_path / "reports"
    feat = _write_feature(tmp_path)
    assert cli_exit(["run", str(feat), "--report-dir", str(reports)]) == Exit(130, "", _plan_lines(feat) + (
        f"已停止：run {FIXED_RUN_ID} 没有 job 开始执行，但把它记为已结束时读写本机的运行记录失败：[Errno {errno.ENOSPC}] "
        f"{os.strerror(errno.ENOSPC)}。记录在 {reports / FIXED_RUN_ID}，这个 run 在记录里停在未结束（全部 job 仍为 pending），"
        f"可用 gherkai status {FIXED_RUN_ID} --backend local --report-dir {reports} 查看。请检查这个目录所在磁盘的剩余空间与读写权限，再用 "
        f"gherkai settle-runs {FIXED_RUN_ID} --backend local --report-dir {reports} 把这个 run 记为已结束，然后重新执行。\n"))
    assert json_doc((reports / FIXED_RUN_ID / "run_state.json").read_bytes().decode("utf-8"), end="") == {
        "run_id": FIXED_RUN_ID, "status": "pending", "started_at": "2030-01-02T03:04:05+00:00", "claim_count": 0,
        "jobs": [{"scope_id": f"{feat}:2", "status": "pending", "session_id": None}]}


def _plan_lines(feat: Path) -> str:
    """`_write_feature` 写的 feature 在前台 run 开始执行之前输出的 plan 进度行（一个 job、缺省引擎）。"""
    return f"plan: 1 job(s)  (default_engine=novaact)\n  - scope='{feat}:2' engine=novaact target=desktop/web scenarios=1\n"


def _unreadable_before_execution_line(why: str, reports: Path) -> str:
    """建 run 之后、开始执行之前被中断，做那次结束写时读到未结束而解析不了的运行态的那一句（含行尾）：与执行期间读到同一情形同一句。"""
    return (f"run {FIXED_RUN_ID} 的运行状态记录读不出，执行已停止：{why}。settle-runs 与 status --wait 不改动这个 run 的记录，"
            f"确认不需要之后可以手工移走 run 目录 {(reports / FIXED_RUN_ID).resolve()}。\n")


def test_unreadable_state_at_the_end_write_after_an_interrupt_before_execution_is_said_like_during_execution(
        tmp_path, monkeypatch):
    """建 run 之后被中断（建事件库时收到 SIGINT）、做那次结束写时运行态已是 JSON 损坏（run 未结束）：与执行期间读到同一情形同一句（执行
    已停止、settle-runs 对它的那句怎么办），stderr 在 plan 的进度行之后只有这一句、不打回溯，标准输出为空，退出码仍按信号取 130；记录
    不被改写。"""
    _fix_first_run_id(monkeypatch)
    _raise_signal_at("after-the-call", monkeypatch)
    real_end_run = LocalRunStore.end_run

    def end_run(self, run_id, ending, *, ended_at):
        (tmp_path / "reports" / run_id / "run_state.json").write_text("{broken", encoding="utf-8")
        return real_end_run(self, run_id, ending, ended_at=ended_at)

    monkeypatch.setattr(LocalRunStore, "end_run", end_run)
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("启动第一个 job 之前已收到中断时不该调用 schedule"))
    reports = tmp_path / "reports"
    feat = _write_feature(tmp_path)
    got = cli_exit(["run", str(feat), "--report-dir", str(reports)])
    # 解析器的报错原文不进说明
    assert got == Exit(130, "", _plan_lines(feat) + _unreadable_before_execution_line("运行态不是合法的 JSON", reports))
    assert (reports / FIXED_RUN_ID / "run_state.json").read_bytes().decode("utf-8") == "{broken"


def test_two_faults_at_the_end_write_after_an_interrupt_before_execution_name_the_broken_field_of_the_record(
        tmp_path, monkeypatch):
    """建 run 之后被中断、做那次结束写时同时有两个故障：运行态里某个 job 的会话标识已是数字（run 未结束而读不出），结束写又抛出一个与记录
    无关的值错误。说明里的原错误取确认读不出的那一次读给出的解析错误：那一句点名记录里坏的那个字段（所属的 job、字段名与规则），不说另一个
    故障；stderr 在 plan 的进度行之后只有这一句，标准输出为空，退出码仍按信号取 130，不打回溯，记录不被改写。"""
    _fix_first_run_id(monkeypatch)
    _raise_signal_at("after-the-call", monkeypatch)
    broken: list = []

    def end_run(self, run_id, ending, *, ended_at):
        path = tmp_path / "reports" / run_id / "run_state.json"
        d = json_doc(path.read_bytes().decode("utf-8"), end="").value
        d["jobs"][0]["session_id"] = 7
        path.write_text(json.dumps(d), encoding="utf-8")
        broken.append(path.read_bytes())
        raise ValueError("not about the record")

    monkeypatch.setattr(LocalRunStore, "end_run", end_run)
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("启动第一个 job 之前已收到中断时不该调用 schedule"))
    reports = tmp_path / "reports"
    feat = _write_feature(tmp_path)
    got = cli_exit(["run", str(feat), "--report-dir", str(reports)])
    [written] = broken
    assert got == Exit(130, "", _plan_lines(feat) + _unreadable_before_execution_line(
        f"运行态里 job {feat}:2 的 session_id 须为字符串", reports))
    assert (reports / FIXED_RUN_ID / "run_state.json").read_bytes() == written


def test_a_value_error_at_the_end_write_after_an_interrupt_before_execution_that_is_not_about_the_record_goes_through(
        tmp_path, monkeypatch):
    """建 run 之后被中断、那次结束写抛出值错误，而运行态照样读得出（run 停在 pending）：不是「运行态读不出」，main 原样抛出它，stderr 在
    plan 的进度行之后不打那一句，标准输出为空；是不是这一种按记录里的事实判断，不按异常的类型猜。记录是建 run 时写下的样子：run 与
    唯一的 job 都是 pending，没有认领、没有会话。"""
    _fix_first_run_id(monkeypatch)
    monkeypatch.setattr(compose, "now", lambda: T0)
    _raise_signal_at("after-the-call", monkeypatch)

    def end_run(self, run_id, ending, *, ended_at):
        raise ValueError("not about the record")

    monkeypatch.setattr(LocalRunStore, "end_run", end_run)
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("启动第一个 job 之前已收到中断时不该调用 schedule"))
    reports = tmp_path / "reports"
    feat = _write_feature(tmp_path)
    assert raised_exit(m.main, ["run", str(feat), "--report-dir", str(reports)]) == CallExit(
        Raised(ValueError, "not about the record"), "", _plan_lines(feat))
    assert json_doc((reports / FIXED_RUN_ID / "run_state.json").read_bytes().decode("utf-8"), end="") == {
        "run_id": FIXED_RUN_ID, "status": "pending", "started_at": "2030-01-02T03:04:05+00:00", "claim_count": 0,
        "jobs": [{"scope_id": f"{feat}:2", "status": "pending", "session_id": None}]}


def test_run_json_masks_tunnel_credentials_but_run_meta_keeps_them(tmp_path, monkeypatch, tunnel_service):
    """run --json 的输出脱敏、落盘的 run 定义保留明文（ADR 0035 决策 5）。

    stdout 里预热地址的令牌是 `***`、判定消息里的 userinfo 是 `***@`；run_meta.json 要被推进器读回执行，令牌必须原样在；
    jobs/*.json 只被 status / explain 读、step 文本已不含秘密。"""
    from _exits import installed_as

    def fake_schedule(run_meta, engines, sink, opts=None, on_job_complete=None, on_event=None):
        results = []
        for j in run_meta.jobs:
            jr = JobResult(job=j, status=Status.FAILED, message="页面停在 https://u1:p1@t.ngrok-free.app/login 未跳转")
            results.append(jr)
            if on_job_complete is not None:
                on_job_complete(jr)
        return Execution(run_meta=run_meta, results=tuple(results), stopped_by=None, duration_ms=0.0)

    monkeypatch.setattr(m, "schedule", fake_schedule)
    _fix_first_run_id(monkeypatch)
    _fix_result_id(monkeypatch)
    monkeypatch.setattr(compose, "now", lambda: T0)
    installed_as(monkeypatch, "1.5.0")
    report_dir = tmp_path / "reports"
    feat = _write_feature(tmp_path)
    got = cli_exit(["run", str(feat), "--json", "--report-dir", str(report_dir), "--expose-local", ORIGIN])
    run = report_dir / FIXED_RUN_ID
    scope = f"{feat}:2"
    written = _written_run_meta(feat, through_tunnel=True)  # step 文本本就不含秘密
    [job] = written["jobs"]
    # 预热地址的令牌盖住
    meta = {**written, "session_warmup_url": f"{PUBLIC}/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=***"}
    result = {"status": "failed", "duration_ms": None, "total_tokens": None, "total_time_worked_s": None, "session_id": None,
              "error_type": None, "message": "页面停在 https://***@t.ngrok-free.app/login 未跳转", "report_refs": [], "scenarios": []}
    # 脱敏后仍是单一可解析文档，产物落点照常折进同一文档
    assert (got.code, json_doc(got.out), got.err) == (1, {
        "run_id": FIXED_RUN_ID, "run_meta": meta, "status": "failed", "message": None, "duration_ms": 0.0, "total_tokens": None,
        "total_time_worked_s": None, "jobs": [{"scope_id": scope, **result}],
        "artifacts": {"run_meta": f"file://{run}/run_meta.json", "run_state": f"file://{run}/run_state.json",
                      "jobs_dir": f"file://{run}/jobs", "report_index": f"file://{run}/index.html"},
    }, _plan_lines(feat) + ESTABLISHED + "\n" + _foreground_started_line(FIXED_RUN_ID) + _foreground_report_lines(run))
    # 报告目录里只有这一个 run，判定明细只有被点名的那一份
    assert (sorted(os.listdir(report_dir)), sorted(os.listdir(run)), os.listdir(run / "jobs")) == (
        [FIXED_RUN_ID], [".runstate.lock", "events.db", "index.html", "jobs", "manifest.json", "run_meta.json", "run_state.json"],
        ["0000000000000001.json"])
    # 落盘的 definition 保留明文
    assert json_doc((run / "run_meta.json").read_bytes().decode("utf-8"), end="") == written
    # 判定明细是 JobResult 的原文：这里的消息由替身直接给出，没有经过解码 worker 事件时的脱敏（ADR 0035 决策 5「收口在出口」）
    assert json_doc((run / "jobs" / "0000000000000001.json").read_bytes().decode("utf-8"), end="") == {
        "job": job, **result, "message": "页面停在 https://u1:p1@t.ngrok-free.app/login 未跳转"}


def test_expose_local_rejects_worker_without_session_warmup_before_starting_tunnel(tmp_path, monkeypatch, tunnel_service):
    """本机后端 --expose-local：worker 自述不声明会话预热支持 → 退出码 2，且隧道没有起（拒绝点在起隧道之前，ADR 0051 决策 13）。
    能力不满足不是数据版本不合：说明点名引擎、说没有执行并给出改法，不提发行版本、不加固定话（0051 决策 13「能力与拒绝点」）。"""
    real = compose.query_capabilities
    monkeypatch.setattr(compose, "query_capabilities",
                        lambda engine, **kw: {k: v for k, v in real(engine, **kw).items() if k != compose.SESSION_WARMUP_KEY})
    feat = _write_feature(tmp_path)
    assert cli_exit(["run", str(feat), "--no-report", "--expose-local", ORIGIN]) == Exit(2, "", _plan_lines(feat) + (
        "引擎 novaact 的 worker 不支持本机应用测试需要的会话预热（--expose-local），没有执行。请换用支持它的引擎。\n"))
    assert tunnel_service.starts == []


def test_expose_local_checks_session_warmup_on_every_engine_the_run_uses(tmp_path, monkeypatch, tunnel_service):
    """会话预热的检查逐引擎都做：两个引擎都用到、都不声明会话预热支持时，各给一句、按引擎名的次序，以退出码 2 结束，隧道没有起。"""
    def located(engine, *, version):
        return compose.WorkerCmd(cmd=["python", "-m", f"gherkai_worker_{engine}"], cwd=None, source=f"同 venv 模块 gherkai_worker_{engine}")

    monkeypatch.setattr(compose, "resolve_worker_cmd", located)  # 两个引擎都定位到（开发机上常常没有装 midscene）
    real = compose.query_capabilities
    monkeypatch.setattr(compose, "query_capabilities",
                        lambda engine, **kw: {k: v for k, v in real(engine, **kw).items() if k != compose.SESSION_WARMUP_KEY})
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("执行前预检拒绝时不应起 job"))
    feat = tmp_path / "mixed.feature"
    feat.write_text('Feature: t\n  @engine:midscene\n  Scenario: a\n    When "打开 http://localhost:3000/login"\n'
                    '  @engine:novaact\n  Scenario: b\n    When "打开 http://localhost:3000/login"\n', encoding="utf-8")
    assert cli_exit(["run", str(feat), "--no-report", "--expose-local", ORIGIN]) == Exit(2, "", (
        "plan: 2 job(s)  (default_engine=novaact)\n"
        f"  - scope='{feat}:3' engine=midscene target=desktop/web scenarios=1\n"
        f"  - scope='{feat}:6' engine=novaact target=desktop/web scenarios=1\n"
        "引擎 midscene 的 worker 不支持本机应用测试需要的会话预热（--expose-local），没有执行。请换用支持它的引擎。\n"
        "引擎 novaact 的 worker 不支持本机应用测试需要的会话预热（--expose-local），没有执行。请换用支持它的引擎。\n"))
    assert tunnel_service.starts == []


# ---- plan 与入口校验（ADR 0035 决策 2）----

def _plan_of_written_feature(feat: Path) -> list:
    """`_write_feature` 写的 feature 的 plan 标准输出经 `parse_output` 读出的整份内容：step 里是替换之前的原始地址。"""
    return [Tree([(0, "plan（用例预检，未执行）  1 job(scope)  ·  1 scenario  ·  远程访问会话 0  ·  default_engine=novaact"),
                  (1, f"job scope='{feat}:2' (name='s') engine=novaact target=desktop/web"),
                  (2, f"scenario '{feat}:2'  (1 step)"),
                  (3, '[0] When "打开 http://localhost:3000/login"')])]


_PLAN_TUNNEL_NOTE = "注：http://localhost:3000 将在 run/submit 时经隧道替换为公网 URL（plan 显示原始地址）\n"


def test_plan_expose_local_annotates_not_replaces(tmp_path):
    """plan：显示替换前原始地址 + 标注将映射（零副作用不起隧道，ADR 0035 决策 2）；也不做隧道的前置检查——这里没有登记假的隧道服务，
    导入 SDK 就会被自动夹具判失败。"""
    feat = _write_feature(tmp_path)
    got = cli_exit(["plan", str(feat), "--expose-local", ORIGIN])
    # 原始地址（替换前）在标准输出，标注在标准错误（诊断面）
    assert (got.code, parse_output(got.out), got.err) == (0, _plan_of_written_feature(feat), _PLAN_TUNNEL_NOTE)


@pytest.mark.parametrize("argv", [
    ["plan"],
    ["run", "--no-report"],
    ["submit"],
    ["submit", "--backend", "cloud"],
], ids=["plan", "run", "submit-local", "submit-cloud"])
def test_expose_local_rejects_non_origin_value_at_entry_before_starting_tunnel(argv, tmp_path, monkeypatch, tunnel_service,
                                                                               inline_children):
    """--expose-local 的取值带路径：plan / run / submit 在共享的入口校验阶段以退出码 2 结束，stderr 说明取值不是 origin，
    隧道没有起、submit 没有起后台进程、也没有落库（ADR 0035 决策 2）。"""
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("取值不是 origin 时不该进入执行"))
    reports = tmp_path / "reports"
    extra = ["--report-dir", str(reports)] if argv[0] == "submit" else []
    got = cli_exit([argv[0], str(_write_feature(tmp_path)), *argv[1:], *extra, "--expose-local", f"{ORIGIN}/login"])
    assert got == Exit(2, "", "--expose-local 的取值 'http://localhost:3000/login' 不是 origin：含有路径、查询串或片段 '/login'。"
                              "请只写到端口为止，例如 http://localhost:3000，路径写在 feature 的 step 里。\n")
    assert tunnel_service.starts == [] and inline_children.children == []
    assert not reports.exists()


def test_expose_local_trailing_slash_is_normalized_for_plan_and_tunnel(tmp_path, monkeypatch, tunnel_service):
    """末尾恰好一个斜杠：plan 通过、标注行显示归一化后的 origin；run 起隧道与映射用的是同一个归一化值（ADR 0035 决策 2）。"""
    from _exits import installed_as

    _fix_first_run_id(monkeypatch)
    monkeypatch.setattr(compose, "now", lambda: T0)
    installed_as(monkeypatch, "1.5.0")
    feat = _write_feature(tmp_path)
    got = cli_exit(["plan", str(feat), "--expose-local", f"{ORIGIN}/"])
    assert (got.code, parse_output(got.out), got.err) == (0, _plan_of_written_feature(feat), _PLAN_TUNNEL_NOTE)

    box: dict = {}
    monkeypatch.setattr(m, "schedule", _fake_schedule(box))
    got = cli_exit(["run", str(feat), "--no-report", "--expose-local", f"{ORIGIN}/"])
    assert (got.code, parse_output(got.out), got.err) == (
        0, _one_passed_job_summary(feat), _plan_lines(feat) + ESTABLISHED + "\n" + _foreground_started_line(FIXED_RUN_ID))
    assert typed(tunnel_service.starts) == typed(_tunnel_started_once())
    assert typed(box["run_meta"]) == typed(_built_run_meta(feat, through_tunnel=True))


# ---- 隧道的前置检查（ADR 0035 决策 1「前置条件」）----

def _forbid(what: str):
    def forbidden(*a, **k):
        pytest.fail(f"前置检查不过时不该{what}")
    return forbidden


@pytest.mark.parametrize("missing", ["sdk", "token"])
@pytest.mark.parametrize("argv", [["run", "--no-report"], ["submit"], ["submit", "--backend", "cloud"]],
                         ids=["run", "submit-local", "submit-cloud"])
def test_tunnel_prerequisites_are_checked_before_upload_background_process_and_aws(argv, missing, tmp_path, monkeypatch,
                                                                                    inline_children):
    """缺隧道组件或令牌：run、本机 submit、云端 submit 都在共享的前置里以退出码 2 结束，给出同一句；不补全运行定义（不上传、不比对
    账号）、不解析 AWS 身份、不起后台进程、不落库，云端也没有解析后端。走真实的 NgrokTunnel，只对导入 SDK 那一处打桩。"""
    if missing == "sdk":
        def no_sdk():
            raise ModuleNotFoundError("No module named 'ngrok'", name="ngrok")
        monkeypatch.setattr(gtunnel, "_import_sdk", no_sdk)
        sentence = ("--expose-local 要用的隧道组件没有安装。请在安装 gherkai 时加上 tunnel 组件后重新执行，"
                    "例如 uv tool install 'gherkai[local,tunnel]'（已经装了别的组件的，要一并列出）。")
    else:
        sdk = types.SimpleNamespace(forward=_forbid("起隧道"), disconnect=_forbid("关闭会话"))
        monkeypatch.setattr(gtunnel, "_import_sdk", lambda: sdk)
        sentence = ("--expose-local 需要 ngrok 的令牌，但环境变量 NGROK_AUTHTOKEN 没有设置。"
                    "请在 ngrok 控制台取得令牌，设置 NGROK_AUTHTOKEN 后重新执行。")
    monkeypatch.setattr(m, "_complete_local_definition", _forbid("补全本机运行定义"))
    monkeypatch.setattr(m, "_complete_cloud_definition", _forbid("补全云端运行定义"))
    monkeypatch.setattr(m.compose, "resolve_aws_identity", _forbid("解析 AWS 身份"))
    monkeypatch.setattr(m.compose, "resolve_cloud_target", _forbid("解析云端后端"))
    monkeypatch.setattr(m, "schedule", _forbid("开始执行"))
    reports = tmp_path / "reports"
    got = cli_exit([argv[0], str(_write_feature(tmp_path)), *argv[1:], "--report-dir", str(reports), "--expose-local", ORIGIN])
    assert got == Exit(2, "", sentence + "\n")
    assert inline_children.children == [] and not reports.exists()


# ---- 本机 submit：提交进程与后台推进进程（ADR 0035 决策 3「本机 `submit`」）----

def test_local_submit_hands_over_to_the_advancer_which_builds_and_advances_the_run(tmp_path, monkeypatch, inline_children,
                                                                                    tunnel_service, advanced):
    """建成的一次：提交进程自己不建 run，以 `-P`、新会话启动后台推进进程，后台推进进程取创建时刻、起隧道、生成运行定义、建 run、
    回报；提交进程的 stdout 只有 run 标识，stderr 有公网地址那一行与查进度的命令。推进用的是写进记录的那一份运行定义，推进结束后
    会话被关闭。推进用的就是内存里生成的那一份（不从记录读回）：交给建 run、装配与推进的是同一个对象。"""
    from _exits import installed_as

    monkeypatch.setattr(compose, "now", Clock(tunnel_service.events))
    _fix_run_id_random_tail(monkeypatch)
    installed_as(monkeypatch, "1.5.0")
    handed: dict[str, list] = {"create_run": [], "assemble": []}
    real_create = LocalRunStore.create_run

    def spy_create(self, meta, initial_state):
        handed["create_run"].append(meta)
        return real_create(self, meta, initial_state)

    monkeypatch.setattr(LocalRunStore, "create_run", spy_create)
    real_assemble = detached.assemble_local_run

    def spy_assemble(meta, report_dir, **kw):
        handed["assemble"].append(meta)
        return real_assemble(meta, report_dir, **kw)

    monkeypatch.setattr(detached, "assemble_local_run", spy_assemble)
    reports = tmp_path / "reports"
    spawned: dict = {}
    inline_children.on_spawn = lambda argv, kw: spawned.update(argv=argv, kw=kw, run_dirs=_run_dirs(reports))
    got = cli_exit(_local_submit_argv(tmp_path, "--expose-local", ORIGIN))
    inline_children.settle()
    assert got == Exit(0, f"{FIXED_RUN_ID}\n", "plan: 1 job(s)  (default_engine=novaact)\n" + ESTABLISHED + "\n"
                       f"已提交（本机后台推进中）。查进度：gherkai status {FIXED_RUN_ID} --backend local --report-dir {reports}\n")
    # 启动方式：启动时还没有任何 run，提交进程自己不建 run。回报管道写端与标准输入读端的号由 os.pipe 当场分配、用例定不下来，按要素比：
    # 都是描述符的整数，交给 pass_fds 的恰是命令行里写的那个回报写端，标准输入是另一个描述符
    report_fd = int(spawned["argv"][6])
    assert typed(spawned) == typed({
        "argv": [sys.executable, "-P", "-m", "gherkai_cli", "_reconcile", "--report-fd", matching_text("[0-9]+")],
        "kw": {"stdin": matching("回报写端之外的另一个描述符（int）", lambda v: type(v) is int and v != report_fd),
               "stdout": 2, "stderr": 2, "pass_fds": (report_fd,), "start_new_session": True},
        "run_dirs": []})
    # 钟的第一次读数 T0 是创建时刻，在起隧道之前，run_id 的时间前缀取同一次读数；到点时刻 03:34:15 是运行期限 03:29:15 加 300 秒；
    # 推进结束后会话被关闭
    assert tunnel_service.events == [("prereq",), ("now", T0), ("start", datetime(2030, 1, 2, 3, 34, 15, tzinfo=timezone.utc)),
                                     ("now", T0 + timedelta(seconds=1)), ("close",)]
    assert typed(tunnel_service.starts) == typed(_tunnel_started_once())
    run = reports / FIXED_RUN_ID
    assert _run_dirs(reports) == [run]
    assert sorted(os.listdir(run)) == ["events.db", "reconcile.log", "run_meta.json", "run_state.json"]
    scope = f"{tmp_path / 't.feature'}:2"
    assert json_doc((run / "run_meta.json").read_bytes().decode("utf-8"), end="") == _written_run_meta(
        tmp_path / "t.feature", through_tunnel=True)
    # 运行态带后台执行标记（只作描述）
    assert json_doc((run / "run_state.json").read_bytes().decode("utf-8"), end="") == {
        "detached": True, "run_id": FIXED_RUN_ID, "status": "pending", "started_at": "2030-01-02T03:04:06+00:00",
        "claim_count": 0, "jobs": [{"scope_id": scope, "status": "pending", "session_id": None}]}
    assert (run / "reconcile.log").read_bytes() == b""
    # 推进用的就是写进记录的那一份，且是内存里的同一个对象（不读回）
    ((_advancer, advanced_meta),) = advanced
    assert typed(advanced_meta) == typed(_built_run_meta(tmp_path / "t.feature", through_tunnel=True))
    ((created_meta,), (assembled_meta,)) = handed["create_run"], handed["assemble"]
    assert created_meta is assembled_meta and assembled_meta is advanced_meta
    child = inline_children.only()
    assert child.returncode == 0 and child.redirected.is_set()
    assert tunnel_service.closed


def test_local_submit_without_expose_local_never_touches_the_tunnel(tmp_path, monkeypatch, inline_children, tunnel_service,
                                                                    advanced):
    """不给 --expose-local：隧道服务一次都没有构造，没有公网地址那一行，照常建成。"""
    from _exits import installed_as

    _fix_first_run_id(monkeypatch)
    monkeypatch.setattr(compose, "now", lambda: T0)
    installed_as(monkeypatch, "1.5.0")
    reports = tmp_path / "reports"
    got = cli_exit(_local_submit_argv(tmp_path))
    inline_children.settle()
    assert got == Exit(0, f"{FIXED_RUN_ID}\n", "plan: 1 job(s)  (default_engine=novaact)\n"
                       f"已提交（本机后台推进中）。查进度：gherkai status {FIXED_RUN_ID} --backend local --report-dir {reports}\n")
    assert tunnel_service.made == 0
    assert _run_dirs(reports) == [reports / FIXED_RUN_ID]
    assert json_doc((reports / FIXED_RUN_ID / "run_meta.json").read_bytes().decode("utf-8"), end="") == _written_run_meta(
        tmp_path / "t.feature", through_tunnel=False)
    # 推进了一次，收到的运行定义整份比（推进器是装配出的对象，不在比较之内）
    assert typed([meta for _advancer, meta in advanced]) == typed([_built_run_meta(tmp_path / "t.feature", through_tunnel=False)])


def test_local_submit_tunnel_failure_is_reported_by_submit_and_builds_no_run(tmp_path, inline_children, tunnel_service,
                                                                             advanced):
    """后台推进进程起不来隧道：回报原因，提交进程原样打出那一句、退出码 2，stdout 为空；没有 run 目录，会话没有建成、没有关闭调用。"""
    sentence = ("隧道没有建成：这个 ngrok 账号上另一条在线的隧道占用了同一个地址（ERR_NGROK_334）。"
                "请等那条隧道下线之后再试；如果它属于另一个带 --expose-local 的 gherkai 运行，持有它的进程退出之后它就会下线。")
    tunnel_service.start_error = gtunnel.TunnelError(sentence)
    got = cli_exit(_local_submit_argv(tmp_path, "--expose-local", ORIGIN))
    inline_children.settle()
    assert got == Exit(2, "", "plan: 1 job(s)  (default_engine=novaact)\n" + sentence + "\n")
    assert _run_dirs(tmp_path / "reports") == [] and advanced == []
    assert inline_children.only().returncode == 2 and not tunnel_service.closed


def test_local_submit_reports_when_the_advancer_exits_before_reporting(tmp_path, monkeypatch, inline_children,
                                                                       tunnel_service, advanced):
    """后台推进进程在回报之前崩溃（这里是生成运行定义时）：提交进程读到回报管道的文件结束，说明它退出了、可能已经建立 run，给出不带
    run 标识的 settle-runs 整条命令（把执行它的进程已不在的 run 记为已结束、同时清理暂存目录），退出码 2；后台推进进程的 finally 照样
    关闭会话。"""
    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(m, "_build_run_meta", boom)
    inline_children.expect_crash_before_report()
    reports = tmp_path / "reports"
    got = cli_exit(_local_submit_argv(tmp_path, "--expose-local", ORIGIN))
    inline_children.settle()
    child = inline_children.only()
    child.expect_error(RuntimeError)
    # 后台推进进程崩溃的回溯照真实进程写在 submit 的标准错误上、在那一句之前；回溯里的行号随生产代码变，取替身记下的那一段
    assert got == Exit(2, "", "plan: 1 job(s)  (default_engine=novaact)\n" + child.traceback_text() + (
        "后台推进进程在给出提交结果之前退出了，提交没有完成；它退出之前如果有输出，原因在上面。它退出之前可能已经建立了这个 run："
        f"可以用 gherkai settle-runs --backend local --report-dir {reports} 把执行它的进程已不在的 run 记为已结束，同时清理建立 run 时中断留下的暂存目录。"
        "处理好原因之后请重新提交。\n"))
    assert tunnel_service.closed and _run_dirs(reports) == [] and advanced == []


def _stopped_waiting(reports: Path) -> str:
    """本机 submit 等回报时被 Ctrl-C 打断的那一句：后台推进进程只在建 run 之前查一次提交命令是否还在，查过之后才被打断的照常建成，
    所以这一句只说可能建立、请先确认，不说不再建立。"""
    return ("已停止等待提交结果。这次提交可能仍会建立 run 并执行：后台推进进程在建立 run 之前查到提交命令已经退出时不建立、自行退出，"
            f"查过之后照常建立并执行。请先用 gherkai list-runs --backend local --report-dir {reports} 确认，再决定是否重新提交。")


def test_ctrl_c_while_waiting_lets_the_advancer_see_submit_gone_before_building_the_run(tmp_path, monkeypatch,
                                                                                       inline_children, tunnel_service,
                                                                                       advanced, interrupt_submit):
    """Ctrl-C 落在后台推进进程起隧道期间（它查 submit 是否还在之前）：提交进程关闭标准输入、说明已停止等待、以 130 结束；后台推进进程
    查到标准输入读到文件结束，不建 run、不输出，关闭会话、以 2 退出。"""
    marker = "已停止等待提交结果。"
    tunnel_service.on_start = interrupt_submit(marker)
    reports = tmp_path / "reports"
    requests = aws_requests(monkeypatch)
    got = cli_exit(_local_submit_argv(tmp_path, "--expose-local", ORIGIN))
    inline_children.settle()
    assert got == Exit(130, "", "plan: 1 job(s)  (default_engine=novaact)\n" + _stopped_waiting(reports) + "\n")
    assert inline_children.only().returncode == 2
    assert _run_dirs(reports) == [] and advanced == [] and tunnel_service.closed and requests == []


def _interrupted_local_submit_after_the_built_report(tmp_path, monkeypatch, inline_children, advanced, interrupt) -> Exit:
    """带隧道的本机 submit 收到「建成」的回报之后，在 `interrupt(要写出的那一行, 写出它的函数)` 安排的那一刻被 Ctrl-C 打断：执行到
    结束，返回整份出口。核对后台推进进程照常建成并推进了这个 run（收到的运行定义整份比，推进器是装配出的对象，不在比较之内）。"""
    from _exits import installed_as

    real_progress = m._progress
    monkeypatch.setattr(m, "_progress", lambda *a, **k: interrupt(" ".join(str(x) for x in a), lambda: real_progress(*a, **k)))
    _fix_first_run_id(monkeypatch)
    monkeypatch.setattr(compose, "now", lambda: T0)
    installed_as(monkeypatch, "1.5.0")
    reports = tmp_path / "reports"
    requests = aws_requests(monkeypatch)
    got = cli_exit(_local_submit_argv(tmp_path, "--expose-local", ORIGIN))
    inline_children.settle()
    assert _run_dirs(reports) == [reports / FIXED_RUN_ID]
    assert typed([meta for _advancer, meta in advanced]) == typed([_built_run_meta(tmp_path / "t.feature", through_tunnel=True)])
    assert inline_children.only().returncode == 0 and requests == []   # 本机后端的提交不发 AWS 请求
    return got


def _local_submitted_then_interrupted(reports: Path) -> str:
    """带隧道的本机 submit 收到「建成」的回报之后被 Ctrl-C 打断时的整个标准错误：公网地址那一行恰好一次，在中断那一句之前。"""
    return (f"plan: 1 job(s)  (default_engine=novaact)\n{ESTABLISHED}\n"
            f"run {FIXED_RUN_ID} 已经提交，提交命令随后被中断。查进度：gherkai status {FIXED_RUN_ID} --backend local "
            f"--report-dir {reports}\n")


def test_ctrl_c_after_the_built_report_says_the_run_was_submitted(tmp_path, monkeypatch, inline_children, tunnel_service,
                                                                 advanced):
    """中断落在提交进程读到并解码了「建成」的回报之后、公网地址那一行写出之前：run 已经提交，后台推进进程手里有它、持有隧道，所以先给
    公网地址那一行，再给与云端 submit 建 run 之后被中断同型的那一句（run 的标识与查进度的命令），130，标准输出不输出；后台推进进程照常
    推进。"""
    fired: list = []

    def interrupt(text, write):
        if text.startswith("隧道已建立") and not fired:   # 解码回报之后的第一句输出，还没有写出
            fired.append(text)
            raise KeyboardInterrupt
        write()

    got = _interrupted_local_submit_after_the_built_report(tmp_path, monkeypatch, inline_children, advanced, interrupt)
    assert got == Exit(130, "", _local_submitted_then_interrupted(tmp_path / "reports"))
    assert fired == [ESTABLISHED] and tunnel_service.closed
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler  # 中断在推迟的那一段里抛出，换上的处置照样恢复


def test_ctrl_c_right_after_the_tunnel_line_of_a_local_submit_does_not_repeat_it(tmp_path, monkeypatch, inline_children,
                                                                                 tunnel_service, advanced):
    """真实的 SIGINT 恰在本机 submit 写出公网地址那一行之后到达：推迟到记下这一行已经给出之后才按中断处理，被打断的出口不再给它，
    这一行恰好一次，其后是 run 已经提交的那一句，130、标准输出不输出。"""
    fired: list = []

    def interrupt(text, write):
        write()
        if text.startswith("隧道已建立") and not fired:
            fired.append(text)
            signal.raise_signal(signal.SIGINT)

    got = _interrupted_local_submit_after_the_built_report(tmp_path, monkeypatch, inline_children, advanced, interrupt)
    assert got == Exit(130, "", _local_submitted_then_interrupted(tmp_path / "reports"))
    assert fired == [ESTABLISHED] and tunnel_service.closed
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler  # 推迟期间换上的处置已恢复


def test_submit_gone_after_the_check_leaves_the_run_advancing_with_a_log_line(tmp_path, monkeypatch, inline_children,
                                                                              tunnel_service, advanced, interrupt_submit):
    """Ctrl-C 落在后台推进进程查过 submit 之后（装配期间）：run 已经建成，回报写不出去，后台推进进程照常推进，只在 reconcile.log 记一句；
    提交进程以 130 结束，说明与查之前被打断的同一句（它只说可能建立、请先确认）。"""
    from _exits import installed_as

    marker = "已停止等待提交结果。"
    interrupt = interrupt_submit(marker)
    real_assemble = detached.assemble_local_run

    def assemble_after_submit_left(*a, **k):
        interrupt()
        return real_assemble(*a, **k)

    monkeypatch.setattr(detached, "assemble_local_run", assemble_after_submit_left)
    _fix_first_run_id(monkeypatch)
    monkeypatch.setattr(compose, "now", lambda: T0)
    installed_as(monkeypatch, "1.5.0")
    reports = tmp_path / "reports"
    got = cli_exit(_local_submit_argv(tmp_path, "--expose-local", ORIGIN))
    inline_children.settle()
    assert got == Exit(130, "", "plan: 1 job(s)  (default_engine=novaact)\n" + _stopped_waiting(reports) + "\n")
    assert _run_dirs(reports) == [reports / FIXED_RUN_ID]
    assert (reports / FIXED_RUN_ID / "reconcile.log").read_bytes().decode("utf-8") == (
        f"提交命令在收到提交结果之前已经退出；run {FIXED_RUN_ID} 已经建立，照常执行。\n")
    # 照常推进了一次，收到的运行定义整份比（推进器是装配出的对象，不在比较之内）
    assert typed([meta for _advancer, meta in advanced]) == typed([_built_run_meta(tmp_path / "t.feature", through_tunnel=True)])
    assert inline_children.only().returncode == 0 and tunnel_service.closed


def _fix_run_id(monkeypatch) -> None:
    monkeypatch.setattr(compose, "new_run_id", lambda at=None: FIXED_RUN_ID)


def _occupy_with_existing_run(reports: Path, monkeypatch) -> None:
    _fix_run_id(monkeypatch)
    (reports / FIXED_RUN_ID).mkdir(parents=True)
    (reports / FIXED_RUN_ID / "run_state.json").write_text("{}", encoding="utf-8")


def _occupy_with_a_file(reports: Path, monkeypatch) -> None:
    _fix_run_id(monkeypatch)
    reports.mkdir(parents=True)
    (reports / FIXED_RUN_ID).write_text("not a directory", encoding="utf-8")


def _break_assembly(reports: Path, monkeypatch) -> None:
    _fix_run_id(monkeypatch)

    def broken(*a, **k):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(detached, "assemble_local_run", broken)


def _break_reconcile_log(reports: Path, monkeypatch) -> None:
    _fix_run_id(monkeypatch)
    real_assemble = detached.assemble_local_run

    def assemble_then_block_the_log(meta, report_dir, **k):
        parts = real_assemble(meta, report_dir, **k)
        (Path(report_dir) / meta.run_id / "reconcile.log").mkdir()  # 日志的位置被一个目录占着：打开失败
        return parts

    monkeypatch.setattr(detached, "assemble_local_run", assemble_then_block_the_log)


@pytest.mark.parametrize("arrange, expected", [
    (_occupy_with_existing_run, lambda r: f"run {FIXED_RUN_ID} 已经存在，没有重新建立。请重新执行这条命令。"),
    (_occupy_with_a_file, lambda r: f"在报告目录 {r} 里写这个 run 的记录失败：[Errno {errno.ENOTDIR}] {os.strerror(errno.ENOTDIR)}: "
                                    f"'{r / FIXED_RUN_ID}'。还没有开始执行；请检查这个目录的读写权限与所在磁盘的剩余空间后重新执行。"),
    (_break_assembly, lambda r: f"run {FIXED_RUN_ID} 的记录已经写下，但在报告目录 {r} 里准备执行用的文件失败：unable to open database file。"
                                "还没有开始执行，这个 run 在记录里停在 pending。请检查这个目录所在磁盘的剩余空间与读写权限，再用 "
                                f"gherkai settle-runs {FIXED_RUN_ID} --backend local --report-dir {r} 把这个 run 记为已结束，然后重新提交。"),
    (_break_reconcile_log, lambda r: f"run {FIXED_RUN_ID} 的记录已经写下，但在报告目录 {r} 里准备执行用的文件失败："
                                     f"[Errno {errno.EISDIR}] {os.strerror(errno.EISDIR)}: '{r / FIXED_RUN_ID / 'reconcile.log'}'。"
                                     "还没有开始执行，这个 run 在记录里停在 pending。请检查这个目录所在磁盘的剩余空间与读写权限，再用 "
                                     f"gherkai settle-runs {FIXED_RUN_ID} --backend local --report-dir {r} 把这个 run 记为已结束，然后重新提交。"),
], ids=["run-exists", "record-not-written", "assembly-fails", "log-fails"])
def test_local_submit_record_failures_are_reported_with_the_session_closed_first(arrange, expected, tmp_path,
                                                                                 monkeypatch, inline_children,
                                                                                 tunnel_service, advanced):
    """建 run 的三类失败（run 已存在、记录还没有写下、记录已写下而装配或打开 reconcile.log 失败）：后台推进进程回报那一句，提交进程原样
    打出、退出码 2、没有「已提交」，stdout 为空；后台推进进程写回报时会话已经关闭（先关会话再回报：submit 一退出使用者可能立刻重试）。"""
    reports = tmp_path / "reports"
    arrange(reports, monkeypatch)
    _fix_first_run_id(monkeypatch)  # 布置里固定的标识换成只有第一次生成的是 FIXED_RUN_ID：说明里的标识要是另生成的就对不上
    monkeypatch.setattr(compose, "now", lambda: T0)
    closed_when_reported: list[bool] = []
    real_write_all = handoff.write_all

    def write_and_note(fd, data):
        if threading.current_thread() is not threading.main_thread():  # 后台推进进程那一侧的写：只有回报
            closed_when_reported.append(tunnel_service.closed)
        return real_write_all(fd, data)

    monkeypatch.setattr(handoff, "write_all", write_and_note)
    got = cli_exit(_local_submit_argv(tmp_path, "--expose-local", ORIGIN))
    inline_children.settle()
    assert got == Exit(2, "", "plan: 1 job(s)  (default_engine=novaact)\n" + expected(reports) + "\n")
    assert closed_when_reported == [True]
    assert inline_children.only().returncode == 2 and advanced == []
    assert sorted(os.listdir(reports)) == [FIXED_RUN_ID]  # 暂存目录不留下
    if arrange is _occupy_with_existing_run:
        assert (reports / FIXED_RUN_ID / "run_state.json").read_bytes().decode("utf-8") == "{}"
    if arrange in (_break_assembly, _break_reconcile_log):
        assert json_doc((reports / FIXED_RUN_ID / "run_state.json").read_bytes().decode("utf-8"), end="") == {
            "detached": True, "run_id": FIXED_RUN_ID, "status": "pending", "started_at": "2030-01-02T03:04:05+00:00",
            "claim_count": 0, "jobs": [{"scope_id": f"{tmp_path / 't.feature'}:2", "status": "pending", "session_id": None}]}


# ---- 报告目录的边界检查与生命期锁：run 与本机 submit 同一情形同一句（ADR 0054 决策三、四）----
# 故障只注入在边界上的原语：取文件系统类型（`run_dir.filesystem_type`，测试的替换点）、`fcntl.flock`、`os.mkdir` 之后由另一次打开
# 真的取锁；判断、取锁、换名与收拾都是生产代码在真实文件系统上执行。

_PLATFORM_NAMES = {"darwin": "macOS", "linux": "Linux"}
_FS_LIST = "；".join(f"{_PLATFORM_NAMES[p]} 支持 {'、'.join(types)}" for p, types in run_dir.ALLOWED_FILESYSTEMS.items())
_NOT_KNOWABLE = "在这样的目录上无法确认执行 run 的 gherkai 进程是否还在，没有建立 run。"
_MOVE = f"请把报告目录（--report-dir 选项，或配置文件里的 report-dir）换到本机磁盘上的目录（{_FS_LIST}）"


def _same_inode(fd: int, path: Path) -> bool:
    st, sp = os.fstat(fd), os.stat(path, follow_symlinks=False)
    return (st.st_dev, st.st_ino) == (sp.st_dev, sp.st_ino)


def _at_or_inside(fd: int, reports: Path) -> bool:
    """fd 打开的是报告目录本身或它里面的一层（暂存目录）：按 inode 与目录里真实的条目比。"""
    if not reports.is_dir():
        return False
    return any(_same_inode(fd, p) for p in (reports, *reports.iterdir()))


def _foreign_everywhere(reports, monkeypatch, held):
    monkeypatch.setattr(run_dir, "filesystem_type", lambda fd: "nfs")


def _foreign_existing(reports, monkeypatch, held):
    reports.mkdir()
    _foreign_everywhere(reports, monkeypatch, held)


def _unknowable(reports, monkeypatch, held):
    def unknown(fd):
        raise run_dir.FilesystemUnknown("读不到挂载信息：Permission denied")
    monkeypatch.setattr(run_dir, "filesystem_type", unknown)


def _foreign_once_created(reports, monkeypatch, held):
    """前置检查与建 run 时对报告目录的检查都落在还不存在的报告目录的上级上、放行；报告目录建出之后，它与里面的暂存目录在另一种
    文件系统上（如建出之后被挂上的网络盘）：对暂存目录描述符的那一次检查拒绝。"""
    allowed = run_dir.ALLOWED_FILESYSTEMS[sys.platform][0]
    monkeypatch.setattr(run_dir, "filesystem_type", lambda fd: "nfs" if _at_or_inside(fd, reports) else allowed)


def _flock_unavailable(reports, monkeypatch, held):
    import fcntl

    real_flock = fcntl.flock

    def flock(fd, operation):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(errno.ENOLCK, os.strerror(errno.ENOLCK))
        return real_flock(fd, operation)
    monkeypatch.setattr(fcntl, "flock", flock)


def _staging_held_by_another_open(reports, monkeypatch, held):
    """每个暂存目录建出之后，另一次打开立刻真的取到排他锁（像清理方那样）：建 run 的一方取锁得到「已被持有」。"""
    import fcntl

    real_mkdir = os.mkdir

    def mkdir(path, *a, **k):
        real_mkdir(path, *a, **k)
        if Path(path).name.startswith(run_dir.STAGING_PREFIX):
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
            held.append(fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    monkeypatch.setattr(os, "mkdir", mkdir)


def _run_id_taken_by_a_file(reports, monkeypatch, held):
    reports.mkdir()
    (reports / FIXED_RUN_ID).write_text("not a directory", encoding="utf-8")


def _nothing_left(reports, held):
    assert not reports.exists()


def _empty_report_dir(reports, held):
    assert os.listdir(reports) == []  # 报告目录是这次建出的；暂存目录已删去


def _others_staging_untouched(reports, held):
    names = sorted(os.listdir(reports))
    assert len(names) == 3 and all(n.startswith(run_dir.STAGING_PREFIX) for n in names)
    assert all(os.listdir(reports / n) == [] for n in names)
    # 留下的正是另一次打开持有的那三个，锁仍在它们手里
    assert sorted(os.fstat(fd).st_ino for fd in held) == sorted(os.stat(reports / n).st_ino for n in names)
    for n in names:
        fd = os.open(reports / n, os.O_RDONLY | os.O_DIRECTORY)
        try:
            assert run_dir.try_lock(fd).state is run_dir.LockState.HELD
        finally:
            os.close(fd)


def _only_the_file(reports, held):
    assert os.listdir(reports) == [FIXED_RUN_ID] and (reports / FIXED_RUN_ID).is_file()


_REPORT_DIR_SITUATIONS = {
    # id: (布置, 是否在前置检查里被拒, 那一句, 报告目录里留下什么)
    "rejected-before-missing": (
        _foreign_everywhere, True,
        lambda r: f"报告目录 {r} 还不存在，按最近一层已存在的上级 {r.parent} 判断，它所在的文件系统是 nfs，本机后端不支持："
                  f"{_NOT_KNOWABLE}{_MOVE}；多台机器共用运行记录请用云端后端。",
        _nothing_left),
    "rejected-before-existing": (
        _foreign_existing, True,
        lambda r: f"报告目录 {r} 所在的文件系统是 nfs，本机后端不支持：{_NOT_KNOWABLE}{_MOVE}；多台机器共用运行记录请用云端后端。",
        _empty_report_dir),
    "unknown-before": (
        _unknowable, True,
        lambda r: f"无法判断报告目录 {r} 所在的文件系统（读不到挂载信息：Permission denied）：{_NOT_KNOWABLE}{_MOVE}"
                  "；仍然判断不了时可以改用云端后端。",
        _nothing_left),
    "rejected-at-create": (
        _foreign_once_created, False,
        lambda r: f"报告目录 {r} 所在的文件系统是 nfs，本机后端不支持：{_NOT_KNOWABLE}{_MOVE}；多台机器共用运行记录请用云端后端。",
        _empty_report_dir),
    "lock-unavailable": (
        _flock_unavailable, False,
        lambda r: f"在报告目录 {r} 里给这个 run 的目录加锁失败（{os.strerror(errno.ENOLCK)}），没有建立 run：不能加锁的目录上"
                  "无法确认执行 run 的 gherkai 进程是否还在。请检查这个目录所在的文件系统与访问权限后重新执行。",
        _empty_report_dir),
    "staging-contended": (
        _staging_held_by_another_open, False,
        lambda r: f"在报告目录 {r} 里准备这个 run 的目录时，连续 3 次遇到另一个进程同时在处理同一个暂存目录，没有建立 run。"
                  "请稍后重新执行。",
        _others_staging_untouched),
    "run-id-taken-by-a-file": (
        _run_id_taken_by_a_file, False,
        lambda r: f"在报告目录 {r} 里写这个 run 的记录失败：[Errno {errno.ENOTDIR}] {os.strerror(errno.ENOTDIR)}: "
                  f"'{r / FIXED_RUN_ID}'。还没有开始执行；请检查这个目录的读写权限与所在磁盘的剩余空间后重新执行。",
        _only_the_file),
}


@pytest.fixture
def other_opens():
    """用例自己另开的描述符（模拟另一个进程持有暂存目录），用例结束时关闭。"""
    fds: list[int] = []
    yield fds
    for fd in fds:
        os.close(fd)


@pytest.mark.parametrize("command", ["run", "submit"])
@pytest.mark.parametrize("situation", list(_REPORT_DIR_SITUATIONS))
def test_report_dir_and_lock_failures_give_one_sentence_for_run_and_local_submit(
        situation, command, tmp_path, monkeypatch, inline_children, tunnel_service, advanced, lock_holder, other_opens):
    """同一情形，前台 run 与本机 submit 给出逐字相同的一句（两种命令都与同一个期望句相等）、退出码 2，以 run 标识命名的目录没有出现，
    持有者什么都没收到（ADR 0054 决策三、四）。前置检查里被拒的：不补全运行定义、不起隧道，submit 不启动后台推进进程。建 run 时才
    失败的：前台的会话已建成、留给进程退出时关闭；后台推进进程先关会话、再回报。"""
    # 期望句里列出的文件系统取自生产的清单：先与字面量整份比过
    assert _MOVE == ("请把报告目录（--report-dir 选项，或配置文件里的 report-dir）换到本机磁盘上的目录"
                     "（macOS 支持 apfs；Linux 支持 ext4、tmpfs、overlay、xfs、btrfs、ext3）")
    arrange, before, sentence, leftover = _REPORT_DIR_SITUATIONS[situation]
    reports = tmp_path / "reports"
    _fix_first_run_id(monkeypatch)
    monkeypatch.setattr(compose, "now", lambda: T0)
    arrange(reports, monkeypatch, other_opens)
    if before:
        monkeypatch.setattr(m, "_complete_local_definition", _forbid("补全本机运行定义"))
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("建 run 失败时不该开始执行"))
    monkeypatch.setattr(atexit, "register", lambda fn, *a, **k: fn)
    closed_when_reported: list[bool] = []
    real_write_all = handoff.write_all

    def write_and_note(fd, data):
        if threading.current_thread() is not threading.main_thread():  # 后台推进进程那一侧的写：只有回报
            closed_when_reported.append(tunnel_service.closed)
        return real_write_all(fd, data)

    monkeypatch.setattr(handoff, "write_all", write_and_note)
    argv = (_local_submit_argv(tmp_path, "--expose-local", ORIGIN) if command == "submit"
            else ["run", str(_write_feature(tmp_path)), "--report-dir", str(reports), "--expose-local", ORIGIN])
    got = cli_exit(argv)
    inline_children.settle()
    # 前置检查里被拒的只有那一句；建 run 时才失败的，那一句之前是各自照常的进度行
    if before:
        lead = ""
    elif command == "run":
        lead = _plan_lines(tmp_path / "t.feature") + ESTABLISHED + "\n"
    else:
        lead = "plan: 1 job(s)  (default_engine=novaact)\n"
    assert got == Exit(2, "", lead + sentence(reports) + "\n")
    assert not (reports / FIXED_RUN_ID).is_dir() and lock_holder.fds == []
    leftover(reports, other_opens)
    assert typed(tunnel_service.starts) == typed([] if before else _tunnel_started_once())
    if before:
        assert inline_children.children == []
    elif command == "submit":
        assert inline_children.only().returncode == 2 and advanced == [] and closed_when_reported == [True]
    else:
        assert not tunnel_service.closed  # 会话由 atexit 在进程退出时关闭


@pytest.mark.parametrize("command", ["run", "submit"])
def test_report_dir_given_as_a_dangling_symlink_is_judged_and_created_at_the_link_target(
        command, tmp_path, monkeypatch, inline_children, advanced):
    """报告目录经一个悬空的符号链接给出（链接的目标与它的上级都还不存在）：入口把报告目录解析成链接的目标，前台与后台都按目标最近
    一层已存在的上级判断、在目标处建出目录与 run（ADR 0054 决策四）；链接本身不被改动。"""
    _fix_first_run_id(monkeypatch)
    _fix_result_id(monkeypatch)
    monkeypatch.setattr(compose, "now", lambda: T0)
    target = tmp_path / "elsewhere" / "reports"
    link = tmp_path / "reports-link"
    link.symlink_to(target)

    def schedule(run_meta, engines, sink, opts=None, on_job_complete=None, on_event=None):
        results = tuple(JobResult(job=j, status=Status.PASSED) for j in run_meta.jobs)
        for jr in results:
            on_job_complete(jr)
        return Execution(run_meta=run_meta, results=results, stopped_by=None, duration_ms=0.0)

    monkeypatch.setattr(m, "schedule", schedule)
    extra = ["--region", "us-east-1"] if command == "submit" else []
    feat = _write_feature(tmp_path)
    got = cli_exit([command, str(feat), "--report-dir", str(link), *extra])
    inline_children.settle()
    run = target / FIXED_RUN_ID
    scope = f"{feat}:2"
    if command == "run":
        assert (got.code, parse_output(got.out), got.err) == (
            0, _one_passed_job_summary(feat),
            _plan_lines(feat) + _foreground_started_line(FIXED_RUN_ID) + _foreground_report_lines(run))
        entries = [".runstate.lock", "events.db", "index.html", "jobs", "manifest.json", "run_meta.json", "run_state.json"]
        assert os.listdir(run / "jobs") == ["0000000000000001.json"]  # 运行态点名的那一份判定明细
        state = {"run_id": FIXED_RUN_ID, "status": "passed", "started_at": "2030-01-02T03:04:05+00:00",
                 "ended_at": "2030-01-02T03:04:05+00:00", "claim_count": 0,
                 "jobs": [{"scope_id": scope, "status": "passed", "session_id": None, "result_id": "0000000000000001"}]}
    else:
        assert got == Exit(0, f"{FIXED_RUN_ID}\n", "plan: 1 job(s)  (default_engine=novaact)\n"
                           f"已提交（本机后台推进中）。查进度：gherkai status {FIXED_RUN_ID} --backend local --report-dir {target}\n")
        entries = ["events.db", "reconcile.log", "run_meta.json", "run_state.json"]
        state = {"detached": True, "run_id": FIXED_RUN_ID, "status": "pending", "started_at": "2030-01-02T03:04:05+00:00",
                 "claim_count": 0, "jobs": [{"scope_id": scope, "status": "pending", "session_id": None}]}
    assert (os.listdir(target), sorted(os.listdir(run))) == ([FIXED_RUN_ID], entries)
    assert json_doc((run / "run_state.json").read_bytes().decode("utf-8"), end="") == state
    assert link.is_symlink() and Path(os.readlink(link)) == target


@pytest.mark.parametrize("command", ["run", "submit"])
def test_a_dangling_symlink_to_an_unsupported_filesystem_is_rejected_before_anything_is_prepared(
        command, tmp_path, monkeypatch, inline_children, tunnel_service, advanced):
    """报告目录是一个悬空的符号链接，目标在一个清单之外的文件系统上（目标的上级已存在、目标还不存在）：前置检查按解析之后的路径
    判断，取目标最近一层已存在的上级，run 与本机 submit 在这里就给出那一句、退出码 2；补全运行定义的那一步没有被调用，没有起隧道，
    submit 不启动后台推进进程（ADR 0054 决策四）。类型按目录的 inode 给出：只有目标的上级是 nfs，链接所在的目录在清单里。"""
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    target = foreign / "reports"
    link = tmp_path / "reports-link"
    link.symlink_to(target)
    foreign_id = (os.stat(foreign).st_dev, os.stat(foreign).st_ino)
    allowed = run_dir.ALLOWED_FILESYSTEMS[sys.platform][0]

    def by_directory(fd):
        st = os.fstat(fd)
        return "nfs" if (st.st_dev, st.st_ino) == foreign_id else allowed

    monkeypatch.setattr(run_dir, "filesystem_type", by_directory)
    monkeypatch.setattr(m, "_complete_local_definition", lambda *a, **k: pytest.fail("前置检查被拒时不该补全运行定义"))
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("前置检查被拒时不该开始执行"))
    extra = ["--region", "us-east-1"] if command == "submit" else []
    got = cli_exit([command, str(_write_feature(tmp_path)), "--report-dir", str(link), *extra, "--expose-local", ORIGIN])
    assert got == Exit(2, "", (
        f"报告目录 {target} 还不存在，按最近一层已存在的上级 {foreign} 判断，它所在的文件系统是 nfs，本机后端不支持："
        "在这样的目录上无法确认执行 run 的 gherkai 进程是否还在，没有建立 run。请把报告目录（--report-dir 选项，或配置文件里的 report-dir）"
        "换到本机磁盘上的目录（macOS 支持 apfs；Linux 支持 ext4、tmpfs、overlay、xfs、btrfs、ext3）；多台机器共用运行记录请用云端后端。\n"))
    assert tunnel_service.starts == [] and inline_children.children == []
    assert not target.exists() and link.is_symlink()


@pytest.mark.parametrize("command", ["run-no-report", "submit-cloud", "plan"])
def test_commands_that_build_no_local_run_skip_the_report_dir_check(command, tmp_path, monkeypatch,
                                                                    inline_children):
    """不建本机 run 的命令不做报告目录的边界检查（ADR 0054 决策四）：文件系统类型一律取成清单之外的 nfs，`run --no-report` 照常开始
    执行、以判定的退出码结束；云端 `submit` 越过这项检查，照常写下 run；`plan` 以退出码 0 结束。云端 submit 的报告目录取缺省的
    相对路径，当前目录换到用例的临时目录。"""
    monkeypatch.setattr(run_dir, "filesystem_type", lambda fd: "nfs")
    monkeypatch.chdir(tmp_path)
    _fix_run_id(monkeypatch)
    feature = str(_write_feature(tmp_path))
    if command == "run-no-report":
        box: dict = {}
        monkeypatch.setattr(m, "schedule", _fake_schedule(box))
        got = cli_exit(["run", feature, "--no-report", "--report-dir", str(tmp_path / "reports")])
        assert (got.code, parse_output(got.out), got.err) == (
            0, ["", Tree([(0, "运行结果  总状态: passed"), (1, "总墙钟时长: 0.0s"), (1, f"job '{feature}:2': passed")])],
            _plan_lines(Path(feature))
            + f"run_id={FIXED_RUN_ID}  开始运行：启动 worker 建立AgentCore 云端浏览器会话（将产生 AWS 费用）  max_concurrency=4 "
              "default_job_timeout=按目标缺省 ...\n")
        assert "run_meta" in box
    elif command == "submit-cloud":
        record: list = []
        fake_s3, made, _ = _patch_cloud_handles(monkeypatch, record)
        _fix_cloud_submission(monkeypatch)
        assert cli_exit(_cloud_submit_argv(tmp_path)) == Exit(
            0, f"{FIXED_RUN_ID}\n",
            _SUBMIT_PLAN_LINES + f"已提交到云端（提交记录已落库，云端已接管推进，可关机）。查进度：gherkai status {FIXED_RUN_ID} "
                                 "--backend cloud --prefix gherkai- --region us-east-1 --report-dir reports\n")
        assert record == [
            ("make", "ddb_table", "gherkai-runs", "us-east-1", None), ("make", "s3_client", "us-east-1", None),
            ("s3", "put_object", _JOBS_KEY), ("ddb", "put_item"), ("ddb", "put_item")]
        assert typed(_written_cloud_submission(made, fake_s3)) == _cloud_submission(Path(feature), tunneled=False)
    else:
        got = cli_exit(["plan", feature])
        assert (got.code, parse_output(got.out), got.err) == (0, [Tree([
            (0, "plan（用例预检，未执行）  1 job(scope)  ·  1 scenario  ·  远程访问会话 0  ·  default_engine=novaact"),
            (1, f"job scope='{feature}:2' (name='s') engine=novaact target=desktop/web"),
            (2, f"scenario '{feature}:2'  (1 step)"),
            (3, '[0] When "打开 http://localhost:3000/login"')])], "")


def _lock_seen_while_advancing(holder, run: Path) -> tuple[int, bool, run_dir.LockState]:
    """推进中看到的生命期锁：持有者收下了几个描述符、只有一个时它是不是 run 目录，另开一次 run 目录取锁得到什么。"""
    fds = list(holder.fds)
    another = os.open(run, os.O_RDONLY | os.O_DIRECTORY)
    try:
        state = run_dir.try_lock(another).state
    finally:
        os.close(another)
    return len(fds), len(fds) == 1 and _same_inode(fds[0], run), state


def test_foreground_run_holds_the_lifetime_lock_while_advancing(tmp_path, monkeypatch, lock_holder):
    """前台 run 推进期间持有生命期锁（ADR 0054 决策三）：调度循环执行的时候，本进程的持有者恰好收下一个描述符，它与 run 目录是同一个
    inode，另开一次对 run 目录取锁得到「已被持有」。"""
    reports = tmp_path / "reports"
    seen: list = []

    def schedule(run_meta, engines, sink, opts=None, on_job_complete=None, on_event=None):
        seen.append(_lock_seen_while_advancing(lock_holder, reports / run_meta.run_id))
        results = tuple(JobResult(job=j, status=Status.PASSED) for j in run_meta.jobs)
        for jr in results:
            on_job_complete(jr)
        return Execution(run_meta=run_meta, results=results, stopped_by=None, duration_ms=0.0)

    monkeypatch.setattr(m, "schedule", schedule)
    _fix_run_id(monkeypatch)
    feature = _write_feature(tmp_path)
    run = reports / FIXED_RUN_ID
    got = cli_exit(["run", str(feature), "--report-dir", str(reports)])
    assert (got.code, parse_output(got.out), got.err) == (
        0, ["", Tree([(0, "运行结果  总状态: passed"), (1, "总墙钟时长: 0.0s"), (1, f"job '{feature}:2': passed")])],
        _plan_lines(feature)
        + f"run_id={FIXED_RUN_ID}  开始运行：启动 worker 建立AgentCore 云端浏览器会话（将产生 AWS 费用）  max_concurrency=4 "
          "default_job_timeout=按目标缺省 ...\n"
          "\n"
          f"报告: {(run / 'index.html').as_uri()}\n"
          f"运行元信息: {(run / 'run_meta.json').as_uri()}、{(run / 'run_state.json').as_uri()}\n"
          f"判定明细: {(run / 'jobs').as_uri()}\n")
    assert seen == [(1, True, run_dir.LockState.HELD)]


def test_local_advancer_holds_the_lifetime_lock_while_advancing(tmp_path, monkeypatch, inline_children,
                                                                lock_holder):
    """本机后台推进进程推进期间持有生命期锁（ADR 0054 决策三）：推进执行的时候，持有者恰好收下一个描述符，它与 run 目录是同一个
    inode，另开一次对 run 目录取锁得到「已被持有」。后台推进进程的主体在线程里执行（`_inline_children`），持有者是同一个。"""
    reports = tmp_path / "reports"
    seen: list = []
    monkeypatch.setattr(detached, "advance_local_run",
                        lambda advancer, meta, **kw: seen.append(_lock_seen_while_advancing(lock_holder,
                                                                                            reports / meta.run_id)))
    _fix_run_id(monkeypatch)
    got = cli_exit(_local_submit_argv(tmp_path))
    inline_children.settle()
    assert got == Exit(0, f"{FIXED_RUN_ID}\n", "plan: 1 job(s)  (default_engine=novaact)\n"
                                              f"已提交（本机后台推进中）。查进度：gherkai status {FIXED_RUN_ID} --backend local "
                                              f"--report-dir {reports}\n")
    assert inline_children.only().returncode == 0
    assert seen == [(1, True, run_dir.LockState.HELD)]
    # 推进换成了不写字的替身：后台推进进程改接输出之后一句也没有写
    assert (reports / FIXED_RUN_ID / "reconcile.log").read_bytes().decode("utf-8") == ""


def test_local_submit_store_failure_while_advancing_is_logged_and_the_advancer_exits_1(tmp_path, monkeypatch,
                                                                                      inline_children, tunnel_service):
    """推进中读写本机运行记录失败：提交进程早已以 0 结束（已提交）；后台推进进程在 reconcile.log 记一句、以 1 退出，关闭会话。"""
    def failing_advance(advancer, meta, **kw):
        raise OSError("No space left on device")

    monkeypatch.setattr(detached, "advance_local_run", failing_advance)
    reports = tmp_path / "reports"
    _fix_run_id(monkeypatch)
    got = cli_exit(_local_submit_argv(tmp_path, "--expose-local", ORIGIN))
    inline_children.settle()
    assert got == Exit(0, f"{FIXED_RUN_ID}\n", f"plan: 1 job(s)  (default_engine=novaact)\n{ESTABLISHED}\n"
                                              f"已提交（本机后台推进中）。查进度：gherkai status {FIXED_RUN_ID} --backend local "
                                              f"--report-dir {reports}\n")
    assert _run_dirs(reports) == [reports / FIXED_RUN_ID]
    assert (reports / FIXED_RUN_ID / "reconcile.log").read_bytes().decode("utf-8") == (
        f"run {FIXED_RUN_ID} 读写本机的运行记录失败，后台推进已停止：No space left on device。记录在 {reports / FIXED_RUN_ID}，"
        "出错时执行中的 job 在记录里仍为 running。请检查这个目录所在磁盘的剩余空间与读写权限，再用 "
        f"gherkai settle-runs {FIXED_RUN_ID} --backend local --report-dir {reports} 把这个 run 记为已结束，然后重新提交。\n")
    assert inline_children.only().returncode == 1 and tunnel_service.closed


def test_local_submit_cannot_start_the_advancer(tmp_path, inline_children, tunnel_service):
    """起不来后台推进进程：一句说明、退出码 2，没有提交、没有起隧道。"""
    inline_children.popen_error = OSError("Cannot allocate memory")
    assert cli_exit(_local_submit_argv(tmp_path, "--expose-local", ORIGIN)) == Exit(
        2, "", "plan: 1 job(s)  (default_engine=novaact)\n无法启动后台推进进程：Cannot allocate memory。没有提交。\n")
    assert tunnel_service.starts == [] and _run_dirs(tmp_path / "reports") == []


def test_advancer_uses_the_values_handed_over_and_reads_no_config_file(tmp_path, monkeypatch, inline_children,
                                                                       advanced):
    """后台推进进程不读配置文件（ADR 0053 决策 1）：配置文件给的 steps 目录与并发上限由 submit 解析后经标准输入交来；后台推进进程在另一个
    工作目录（那里有别的配置文件与 steps 目录）里得到的仍是提交时的值。"""
    from _exits import installed_as

    project = tmp_path / "project"
    (project / "mysteps").mkdir(parents=True)
    (project / "gherkai.toml").write_text("[common]\nsteps-dir = 'mysteps'\nmax-concurrency = 3\n", encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "steps").mkdir(parents=True)
    (elsewhere / "gherkai.toml").write_text("[common]\nmax-concurrency = 7\n", encoding="utf-8")
    monkeypatch.chdir(project)
    inline_children.before_child = lambda child: os.chdir(elsewhere)
    reports = tmp_path / "reports"
    _fix_run_id(monkeypatch)
    monkeypatch.setattr(compose, "now", lambda: T0)
    installed_as(monkeypatch, "1.5.0")
    feature = _write_feature(tmp_path)
    steps = str((project / "mysteps").resolve())
    got = cli_exit(["submit", str(feature), "--report-dir", str(reports), "--region", "us-east-1"])
    inline_children.settle()
    assert got == Exit(0, f"{FIXED_RUN_ID}\n", "plan: 1 job(s)  (default_engine=novaact)\n"
                                              f"已提交（本机后台推进中）。查进度：gherkai status {FIXED_RUN_ID} --backend local "
                                              f"--report-dir {reports}\n")
    assert _run_dirs(reports) == [reports / FIXED_RUN_ID]
    assert json_doc((reports / FIXED_RUN_ID / "run_meta.json").read_bytes().decode("utf-8"), end="") == {
        "schema_version": 2, "cli_version": "1.5.0", "worker_protocol_version": 2, "run_id": FIXED_RUN_ID,
        "created_at": "2030-01-02T03:04:05+00:00", "deadline_at": "2030-01-02T03:29:15+00:00",
        "jobs": [{"scope_id": f"{feature}:2", "scope_name": "s", "engine": "novaact",
                  "scenarios": [{"id": f"{feature}:2", "name": "s",
                                 "steps": [{"index": 0, "keyword": "When", "text": '"打开 http://localhost:3000/login"'}]}],
                  "assertion_votes": 1, "timeout_s": 300.0, "target": {"device": "desktop", "ui_kind": "web"},
                  "device_request": None}],
        "extra_http_headers": None, "max_concurrency": 3, "steps_dir": steps, "worker_variant": None,
        "worker_task_defs": None, "session_warmup_url": None}
    [(_, handed)] = advanced
    assert (handed.steps_dir, handed.max_concurrency) == (steps, 3)
    # 推进换成了不写字的替身：后台推进进程改接输出之后一句也没有写
    assert (reports / FIXED_RUN_ID / "reconcile.log").read_bytes().decode("utf-8") == ""


# ---- 进程入口（真的启动子进程或读 fd 0，不起隧道）----

@pytest.mark.parametrize("entry", ["_reconcile", "_tunnel_watch"])
def test_background_entry_exits_2_silently_when_submit_left_before_handing_the_input(entry):
    """后台进程读输入时读到文件结束（submit 在交完输入之前已不在）：不输出、不回报，以退出码 2 结束。真的以 `-P` 启动子进程。"""
    report_r, report_w = os.pipe()
    try:
        got = process_exit([sys.executable, "-P", "-m", "gherkai_cli", entry, "--report-fd", str(report_w)],
                           pass_fds=(report_w,))
    finally:
        os.close(report_w)
    try:
        reported = os.read(report_r, 4096)
    finally:
        os.close(report_r)
    assert (got, reported) == (WorkerExit(2, "", ""), b"")


# 交接的一行读不出的几种（ADR 0037 决策 7「标准 JSON」条：读不成的归这个读入口已有的「读不出」一类，说明照实写是哪一种；文法合法而读不成
# 的三种各说各的，解码所核的形态不对与一行之后还有字节说同一句）：id →（那一行的字节，说明里陈述是哪一种的半句）
_UNREADABLE_HANDOFF_LINES = {
    "not-utf-8": (b'{"x": "\xff\xfe"}\n', "不是 UTF-8 编码的文本"),
    "not-json": (b'{"local_origin": \n', "不是合法的 JSON"),
    "lone-surrogate": (b'{"x": "\\ud800"}\n', "里有不成对的代理项"),
    "overflowing-number": (b'{"x": 1e400}\n', "里有超出双精度浮点数范围的数字"),
    "long-integer": (b'{"x": ' + b"1" * 4301 + b'}\n', "里有位数超出可读范围的整数"),
    "wrong-keys": (b'{"a": 1}\n', "不完整或形态不对"),
    "bytes-after-the-line": (b'{}\nx', "不完整或形态不对"),
}
# 后台进程读不出 submit 交来的输入时经回报管道交回的整行：退出码 2 与 submit 原样输出的那一句
_UNREADABLE_INPUT_REPORTS = {
    "_reconcile": ('{{"run_id":null,"public_url":null,"exit_code":2,"message":"后台推进进程读不出提交命令交给它的输入：输入{said}。'
                   '没有提交；请重新提交，仍然如此时请重新安装 gherkai 之后再提交。"}}\n'),
    "_tunnel_watch": ('{{"public_url":null,"warmup_url":null,"exit_code":2,"message":"持有隧道的本机后台进程读不出提交命令交给它的输入：'
                      '输入{said}。没有提交；请重新提交，仍然如此时请重新安装 gherkai 之后再提交。"}}\n'),
}


def _read_to_eof(fd: int) -> bytes:
    """读一个描述符直到文件结束，返回读到的全部字节。"""
    chunks = []
    while chunk := os.read(fd, 65536):
        chunks.append(chunk)
    return b"".join(chunks)


@pytest.mark.parametrize("line", list(_UNREADABLE_HANDOFF_LINES))
@pytest.mark.parametrize("entry", ["_reconcile", "_tunnel_watch"])
def test_background_entry_reports_why_when_the_input_from_submit_cannot_be_read(entry, line):
    """后台进程读到 submit 交来的一行而读不出（`_UNREADABLE_HANDOFF_LINES` 的各种）：不以回溯结束，以退出码 2 结束（与这个入口
    别的起不来的情形相同），标准输出与标准错误都为空（回报之前不往标准错误写字），经回报管道交回退出码 2 与一句说明：哪一方读不出、是哪
    一种、没有提交、怎么办，不带解码器或解析器的原话。真的以 `-P` 启动子进程。"""
    data, said = _UNREADABLE_HANDOFF_LINES[line]
    report_r, report_w = os.pipe()
    try:
        got = process_exit([sys.executable, "-P", "-m", "gherkai_cli", entry, "--report-fd", str(report_w)],
                           stdin=data, pass_fds=(report_w,))
    finally:
        os.close(report_w)
    try:
        reported = _read_to_eof(report_r)
    finally:
        os.close(report_r)
    assert (got, reported) == (WorkerExit(2, "", ""), _UNREADABLE_INPUT_REPORTS[entry].format(said=said).encode("utf-8"))


# 替身的后台进程：真实子进程，读完 submit 经标准输入交来的那一行，把 argv[2]（十六进制）这些字节写进回报管道（argv[1] 是它的描述符号）。
# 之后与真实的守护进程一样，一直读标准输入到文件结束（submit 关闭写端）才关闭会话、退出：这里读到文件结束之后过 0.5 秒在 argv[3] 写下
# 一个空文件、退出。argv[4] 为 linger 时不读标准输入，睡 30 秒才退出，模仿关闭会话迟迟不返回的守护进程
_HAND_BACK = r'''
import os, sys, time
fd, data, marker, mode = int(sys.argv[1]), bytes.fromhex(sys.argv[2]), sys.argv[3], sys.argv[4]
line = b""
while not line.endswith(b"\n"):
    chunk = os.read(0, 65536)
    if not chunk:
        break
    line += chunk
os.write(fd, data)
if mode == "linger":
    time.sleep(30)
else:
    while os.read(0, 65536):
        pass
    time.sleep(0.5)
open(marker, "wb").close()
'''


def _hand_back(monkeypatch, data: bytes, marker: Path, *, linger: bool = False) -> tuple[list, list]:
    """把 submit 启动后台进程的 `subprocess.Popen` 换成启动替身的后台进程（`_HAND_BACK`，经回报管道交回 `data`，退出之前写下 `marker`）：
    标准输入、两个输出流、交给子进程的描述符与新会话照 submit 交来的原样传下。返回 (按先后记下的 (argv, kwargs)，启动的替身进程)。"""
    calls: list = []
    procs: list = []
    real = subprocess.Popen

    def popen(argv, **kwargs):
        calls.append((list(argv), dict(kwargs)))
        fd = argv[argv.index("--report-fd") + 1]
        proc = real([sys.executable, "-c", _HAND_BACK, fd, data.hex(), str(marker), "linger" if linger else "exit"], **kwargs)
        procs.append(proc)
        return proc

    monkeypatch.setattr(subprocess, "Popen", popen)
    return calls, procs


def _reap(procs: list) -> None:
    """结束并回收替身进程：用例断言完之后调用，不让它在临时目录删掉之后还写文件。"""
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=30)


def _background_call(entry: str, calls: list) -> list:
    """submit 启动 `entry` 那一种后台进程的那一次 Popen 应有的 (argv, kwargs)：回报管道写端的号与标准输入读端的号取自这次调用本身。"""
    [(argv, kwargs)] = calls
    return [([sys.executable, "-P", "-m", "gherkai_cli", entry, "--report-fd", argv[6]],
             {"stdin": kwargs["stdin"], "stdout": 2, "stderr": 2, "pass_fds": (int(argv[6]),), "start_new_session": True})]


@pytest.mark.parametrize("line", list(_UNREADABLE_HANDOFF_LINES))
def test_local_submit_says_the_result_cannot_be_read_when_the_advancer_hands_back_an_unreadable_line(line, tmp_path, monkeypatch):
    """本机 submit 读到后台推进进程交回的一行而读不出（`_UNREADABLE_HANDOFF_LINES` 的各种）：不以回溯结束，以退出码 2 结束（与它在
    回报之前退出时相同），标准输出为空；标准错误在 plan 的进度行之后是一句：读不出提交结果、是哪一种，这次提交可能已经建立了 run 并在
    执行，请先用 list-runs 确认再决定是否重新提交。后台推进进程是替身（真实子进程），submit 启动它的那一次 Popen 整份记下。"""
    data, said = _UNREADABLE_HANDOFF_LINES[line]
    calls, procs = _hand_back(monkeypatch, data, tmp_path / "exited")
    reports = tmp_path / "reports"
    try:
        assert cli_exit(_local_submit_argv(tmp_path)) == Exit(
            2, "", "plan: 1 job(s)  (default_engine=novaact)\n"
                   f"提交命令读不出后台推进进程交回的提交结果：提交结果{said}。这次提交可能已经建立了 run 并在执行，请先用 "
                   f"gherkai list-runs --backend local --report-dir {reports} 确认，再决定是否重新提交；重新提交仍然如此时，请重新安装 gherkai。\n")
        assert calls == _background_call("_reconcile", calls)
    finally:
        _reap(procs)


@pytest.mark.parametrize("line", list(_UNREADABLE_HANDOFF_LINES))
def test_cloud_submit_says_nothing_was_submitted_when_the_daemon_hands_back_an_unreadable_line(line, tmp_path, monkeypatch,
                                                                                              tunnel_service):
    """云端 submit（带 --expose-local）读到隧道守护进程交回的一行而读不出（`_UNREADABLE_HANDOFF_LINES` 的各种）：不以回溯结束，
    以退出码 2 结束（与守护进程在回报之前退出、起隧道失败时相同），标准输出为空；标准错误在 plan 的两行进度之后是一句：读不出结果、是哪
    一种、没有提交、怎么办。守护进程是替身（真实子进程），submit 启动它的那一次 Popen 整份记下；没有建任何表或桶的句柄。

    守护进程这时可能已经起了隧道：submit 先关闭它的标准输入、等它关闭会话退出，再给出那一句。替身读到标准输入的文件结束之后 0.5 秒才写下
    标记文件、退出，所以 submit 返回时标记文件已在，说明它先关了标准输入（不关则替身一直等、submit 等到时限才关，返回时标记文件还没有
    写下），并且等到了替身退出。"""
    data, said = _UNREADABLE_HANDOFF_LINES[line]
    record: list = []
    _patch_cloud_handles(monkeypatch, record)
    marker = tmp_path / "exited"
    calls, procs = _hand_back(monkeypatch, data, marker)
    try:
        assert cli_exit(_cloud_submit_argv(tmp_path, "--expose-local", ORIGIN)) == Exit(
            2, "", _SUBMIT_PLAN_LINES + f"提交命令读不出持有隧道的本机后台进程交回的结果：结果{said}。没有提交；请重新提交，仍然如此时请"
                                        "重新安装 gherkai 之后再提交。\n")
        assert (calls, record, marker.exists()) == (_background_call("_tunnel_watch", calls), [], True)
    finally:
        _reap(procs)


def test_cloud_submit_stops_waiting_for_a_daemon_that_does_not_exit_after_an_unreadable_line(tmp_path, monkeypatch,
                                                                                            tunnel_service):
    """同上，守护进程交回读不出的一行之后迟迟不退出（替身不读标准输入、睡 30 秒）：submit 等关闭会话的时限加 1 秒之后不再等，照样以
    退出码 2 结束、给出同一句；返回时替身还在。关闭会话的时限在这里换成 0.5 秒，等待因此是 1.5 秒。"""
    data, said = _UNREADABLE_HANDOFF_LINES["not-json"]
    record: list = []
    _patch_cloud_handles(monkeypatch, record)
    monkeypatch.setattr(gtunnel, "CLOSE_TIMEOUT_S", 0.5)
    calls, procs = _hand_back(monkeypatch, data, tmp_path / "exited", linger=True)
    try:
        started = time.monotonic()
        got = cli_exit(_cloud_submit_argv(tmp_path, "--expose-local", ORIGIN))
        waited = time.monotonic() - started
        assert got == Exit(2, "", _SUBMIT_PLAN_LINES + f"提交命令读不出持有隧道的本机后台进程交回的结果：结果{said}。没有提交；请重新"
                                                       "提交，仍然如此时请重新安装 gherkai 之后再提交。\n")
        assert (calls, record, procs[0].poll(), waited >= 1.5) == (_background_call("_tunnel_watch", calls), [], None, True)
    finally:
        _reap(procs)

@pytest.mark.parametrize("inherited", ["ignored", "blocked"])
@pytest.mark.parametrize("signum", [signal.SIGHUP, signal.SIGTERM, signal.SIGINT], ids=["SIGHUP", "SIGTERM", "SIGINT"])
@pytest.mark.parametrize("entry", ["_reconcile", "_tunnel_watch"])
def test_background_entry_is_ended_by_the_signal_even_when_the_parent_ignores_or_blocks_it(entry, signum, inherited):
    """启动方把这个信号设成了忽略（如经 nohup 启动的 submit 之于 SIGHUP），或屏蔽着它，后台进程继承了这份处置或屏蔽字：入口进门即
    设成缺省处置并解除屏蔽，对它发这个信号即结束它。SIGINT 同样按缺省处置结束进程，不在解释器里变成中断：标准错误为空，没有回溯、
    没有 KeyboardInterrupt。真实进程、真实信号：后台进程以忽略或屏蔽这个信号的状态启动（与继承自启动方的相同），在新的会话里，标准
    输入保持打开、不交输入（后台进程停在读输入，不起隧道）；入口设好处置之前到达的信号会被忽略或挂起，所以每 0.2 秒发一次，直到它退出
    或到 10 秒。"""
    report_r, report_w = os.pipe()
    try:
        with running_process([sys.executable, "-P", "-m", "gherkai_cli", entry, "--report-fd", str(report_w)],
                             stdin=KEEP_OPEN, pass_fds=(report_w,), start_new_session=True,
                             ignored=(signum,) if inherited == "ignored" else (),
                             blocked=(signum,) if inherited == "blocked" else ()) as proc:
            os.close(report_w)
            deadline = time.monotonic() + 10
            while proc.running and time.monotonic() < deadline:
                proc.send(signum)
                time.sleep(0.2)
            proc.close_stdin()  # 没有被信号结束的，读到文件结束即以 2 退出
            got = proc.wait(timeout=60)
    finally:
        os.close(report_r)
    assert got == WorkerExit(-signum, "", "")


def test_building_the_parser_does_not_import_the_tunnel_sdk():
    """隧道组件只在给了 --expose-local 时导入（ADR 0037 决策 2c）：导入命令行入口并建一次解析器之后 SDK 不在已导入的模块里。
    同进程里别的用例可能已导入它，所以在子进程里查。"""
    code = ("import sys, gherkai_runtime.tunnel, gherkai_cli.__main__ as m; m._build_parser(); "
            "print('ngrok' in sys.modules)")
    assert process_exit([sys.executable, "-c", code]) == WorkerExit(0, "False\n", "")


def _bytes_on_stdout_after(note):
    """把记日志的一句 `note` 包成：调用它，返回调用返回时描述符 1 上已有的字节数。守护进程的标准输出是块缓冲的日志文件，不冲刷的
    一句要到缓冲写满或进程退出才进日志；`call_exit` 的标准输出同样是块缓冲的，所以调用返回时取这个数，就看得出那一句冲刷了没有。"""
    def call(text: str) -> int:
        note(text)
        return os.fstat(1).st_size
    return call


def test_tunnel_watch_entry_holds_the_tunnel_until_stdin_closes_and_installs_no_signal_handler(tunnel_service, monkeypatch):
    """`_tunnel_watch` 入口：回报描述符设为不可继承，从 fd 0 读输入、交给守护进程的主体（记日志的一句经 `_tunnel_watch_note`）；主体
    按交来的 origin 与到点时刻起隧道，回报公网地址与预热地址，之后标准输入开着时一直持有会话，submit 没有交出 run 标识就关闭了标准输入
    时关闭会话、以 0 返回。入口不装信号处理器：SIGTERM、SIGHUP、SIGINT 都是缺省处置（ADR 0035 决策 3）。标准输入是一条真实管道、写端
    在用例手里：用例读到回报之后过 0.3 秒才关闭写端，回报之后不等标准输入就关闭会话的话，这时会话已经关闭。"""
    report_r, report_w = os.pipe()
    os.set_inheritable(report_w, True)
    stdin_r, stdin_w = os.pipe()
    assert handoff.write_all(stdin_w, handoff.encode_watch_input(handoff.WatchInput(
        local_origin=ORIGIN, tunnel_provider="ngrok", closes_at=instant_to_iso(FAR_FUTURE), runs_table="T",
        region="us-east-1", profile=None)))
    seen_before_closing_stdin: list = []

    def read_report_then_close_stdin() -> None:
        data = b""
        while not data.endswith(b"\n") and (chunk := os.read(report_r, 65536)):
            data += chunk
        time.sleep(0.3)
        seen_before_closing_stdin.append((data, list(tunnel_service.events)))
        os.close(stdin_w)

    reader = threading.Thread(target=read_report_then_close_stdin, daemon=True)
    reader.start()
    from gherkai_runtime import tunnel_host
    notes_given: list = []
    real_hold = tunnel_host.hold_tunnel_for_cloud_run

    def spy_hold(inp, **kw):
        notes_given.append(kw["note"])
        return real_hold(inp, **kw)

    monkeypatch.setattr(tunnel_host, "hold_tunnel_for_cloud_run", spy_hold)
    try:
        got = cli_exit(["_tunnel_watch", "--report-fd", str(report_w)], stdin=stdin_r)
        reader.join(5)
        inheritable = os.get_inheritable(report_w)
    finally:
        os.close(report_w)
        os.close(stdin_r)
    try:
        after_the_report = _read_to_eof(report_r)
    finally:
        os.close(report_r)
    report = (f'{{"public_url":"{PUBLIC}","warmup_url":"{PUBLIC}/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token={TOKEN}",'
              '"exit_code":0,"message":null}\n').encode("utf-8")
    # 读到回报、标准输入还开着时只起了隧道；回报管道上此后没有别的字节
    assert (got, inheritable, seen_before_closing_stdin, after_the_report) == (
        Exit(0, "", ""), False, [(report, [("start", FAR_FUTURE)])], b"")
    assert (tunnel_service.events, tunnel_service.starts) == (
        [("start", FAR_FUTURE), ("close",)], [{"local_origin": ORIGIN, "closes_at": FAR_FUTURE, "timeout_s": 20.0}])
    [note] = notes_given   # 交给主体记日志的那一句：写一行、以 `tunnel-watch: ` 开头、到标准输出，返回之前已经冲刷
    assert call_exit(_bytes_on_stdout_after(note), "x") == CallExit(len(b"tunnel-watch: x\n"), "tunnel-watch: x\n", "")
    assert [signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)] == [signal.SIG_DFL] * 3


def test_tunnel_watch_note_writes_one_prefixed_line_to_stdout():
    """守护进程记日志的一句：以 `tunnel-watch: ` 开头、一句一行，写到标准输出并在返回之前冲刷（收到 run 的标识之后它已是守护进程的
    日志），标准错误不写。线程替身复用同一个函数，所以这里钉住的就是用例里守护进程日志的形态。"""
    established = "tunnel-watch: 隧道已建立，等待 run r1 结束\n"
    ended = "tunnel-watch: run r1 已结束（passed），隧道已关闭\n"
    assert call_exit(_bytes_on_stdout_after(m._tunnel_watch_note), "隧道已建立，等待 run r1 结束") == CallExit(
        len(established.encode("utf-8")), established, "")
    assert call_exit(_bytes_on_stdout_after(m._tunnel_watch_note), "run r1 已结束（passed），隧道已关闭") == CallExit(
        len(ended.encode("utf-8")), ended, "")


def test_reconcile_entry_reads_its_input_from_stdin_and_reports_a_tunnel_failure(tmp_path, tunnel_service, monkeypatch):
    """`_reconcile` 入口：回报描述符设为不可继承，从 fd 0 读输入、交给后台推进进程的主体；主体按交来的 origin 起隧道，起隧道失败时回报
    那一句与退出码 2，不建 run。标准输入是一条真实管道，写端在入口执行期间一直开着：入口读完那一行就往下走。"""
    tunnel_service.start_error = gtunnel.TunnelError("隧道没有建成：x。")
    monkeypatch.setattr(compose, "now", lambda: T0)
    job = Job(scope_id="s", scope_name="s", engine="novaact", timeout_s=300.0,
              scenarios=(Scenario(id="t.feature:2", name="s", steps=(Step(0, "When", f"打开 {ORIGIN}/login"),)),))
    reports = tmp_path / "reports"
    stdin_r, stdin_w = os.pipe()
    assert handoff.write_all(stdin_w, handoff.encode_advancer_input(handoff.AdvancerInput(
        jobs=(job,), steps_dir=None, max_concurrency=1, per_job_tail_s=310.0, expose_local=ORIGIN,
        tunnel_provider="ngrok", region="us-east-1", profile=None, report_dir=str(reports))))
    report_r, report_w = os.pipe()
    os.set_inheritable(report_w, True)
    try:
        got = cli_exit(["_reconcile", "--report-fd", str(report_w)], stdin=stdin_r)
        inheritable = os.get_inheritable(report_w)
    finally:
        os.close(report_w)
        os.close(stdin_w)
        os.close(stdin_r)
    try:
        reported = _read_to_eof(report_r)
    finally:
        os.close(report_r)
    # 进门即设为不可继承：之后起的 worker 拿不到回报写端
    assert (got, reported, inheritable) == (
        Exit(2, "", ""), '{"run_id":null,"public_url":null,"exit_code":2,"message":"隧道没有建成：x。"}\n'.encode("utf-8"), False)
    # 到点时刻是运行期限 03:29:15 加 300 秒
    assert tunnel_service.starts == [
        {"local_origin": ORIGIN, "closes_at": datetime(2030, 1, 2, 3, 34, 15, tzinfo=timezone.utc), "timeout_s": 20.0}]
    assert not reports.exists()


# ---- 云端 submit 与隧道守护进程（ADR 0035 决策 3「云端 `submit`」）----

@pytest.mark.parametrize("gate", ["data-versions", "preflight", "variant", "definition"])
def test_cloud_gates_run_before_the_daemon_is_started(gate, tmp_path, monkeypatch, inline_children,
                                                      tunnel_service):
    """云端的各道闸（数据版本、资源 preflight、worker variant、补全运行定义）任一拦下：退出码 2，守护进程没有启动、隧道没有起。"""
    from _exits import installed_as
    from gherkai_runtime import names as _nm

    record: list = []
    kwargs = {}
    if gate == "preflight":
        kwargs["preflight_err"] = "资源缺失：ECS cluster gherkai-cluster 不存在"
    if gate == "variant":
        kwargs["variant_err"] = compose.WorkerVariantError("这个 variant 没有推")
    _patch_cloud_handles(monkeypatch, record, **kwargs)
    if gate == "data-versions":
        stub_backend_data_versions(monkeypatch, values=with_interface(_nm.BACKEND_INTERFACE_VERSION + 1))
    if gate == "definition":
        monkeypatch.setattr(m, "_complete_cloud_definition", lambda *a, **k: 2)
    installed_as(monkeypatch, "1.5.2")
    # 补全运行定义的替身只返回 2、不写说明，所以那一格的标准错误止于 plan 的两行
    after_plan = {
        "data-versions": "本机 gherkai 1.5.2 与这个云端后端（前缀 gherkai-，区域 us-east-1）的云端后端接口版本不同：本机 1，后端记下的是 2"
                         "（后端记下的发行版本：1.5.0）。没有读写这个后端的任何 run 记录。数据版本相同的两方才能一起使用。\n",
        "preflight": "资源缺失：ECS cluster gherkai-cluster 不存在\n",
        "variant": "这个 variant 没有推\n",
        "definition": "novaact: variant base · digest sha256:abababababab · revision "
                      "arn:aws:ecs:us-east-1:111122223333:task-definition/gherkai-novaact-worker:7\n",
    }[gate]
    assert cli_exit(_cloud_submit_argv(tmp_path, "--expose-local", ORIGIN)) == Exit(
        2, "", "plan: 1 job(s)  (default_engine=novaact)\n" + after_plan)
    assert inline_children.children == [] and tunnel_service.starts == []
    assert record == []


def _fix_cloud_submission(monkeypatch) -> None:
    """固定云端 submit 写下的提交记录里随执行而变的几项输入：run 标识取 `FIXED_RUN_ID`，时钟定在 T0（守护进程默认读的也是它），本机发行
    版本 1.5.0；产物桶里 jobs 对象的键的随机段（`jobs_object._new_segment`，留给测试替换的那一处）按取的先后是 0、1、2…写成的 32 位
    十六进制：第一次是 32 个 0，每取一次都不同，和真实的随机段一样。"""
    import itertools

    from _exits import installed_as
    from gherkai_core.adapters.run_store import jobs_object

    _fix_run_id(monkeypatch)
    monkeypatch.setattr(compose, "now", lambda: T0)
    installed_as(monkeypatch, "1.5.0")
    segments = itertools.count()
    monkeypatch.setattr(jobs_object, "_new_segment", lambda: f"{next(segments):032x}")


# 输入经 `_fix_cloud_submission` 固定时 jobs 对象的键
_JOBS_KEY = f"definitions/{FIXED_RUN_ID}/{'0' * 32}.json"


def _cloud_submit_err_with_tunnel(tmp_path: Path) -> str:
    """带 --expose-local 的云端 submit 建成时的整个标准错误：run 标识是 `FIXED_RUN_ID`，前缀取缺省、区域 us-east-1、不带 profile，
    守护进程的日志在系统临时目录（`inline_children` 夹具把它定在用例的临时目录）。"""
    return (_SUBMIT_PLAN_LINES + f"{ESTABLISHED}\n"
            f"隧道由本机的后台进程持有（日志 {tmp_path / f'gherkai-tunnel-watch-{FIXED_RUN_ID}.log'}），它在 run 结束时关闭隧道。"
            "注意：本机需保持开机联网直到 run 终态——关机或断网会断开隧道，之后要访问被测应用的 job 将以导航失败告终。\n"
            f"已提交到云端（提交记录已落库，云端已接管推进）。查进度：gherkai status {FIXED_RUN_ID} --backend cloud --prefix gherkai- "
            "--region us-east-1 --report-dir reports\n")


# 不带 --expose-local 的云端 submit 建成时的整个标准错误：run 标识是 `FIXED_RUN_ID`，前缀取缺省、区域 us-east-1、不带 profile
_CLOUD_SUBMIT_ERR_WITHOUT_TUNNEL = (
    _SUBMIT_PLAN_LINES + f"已提交到云端（提交记录已落库，云端已接管推进，可关机）。查进度：gherkai status {FIXED_RUN_ID} "
                         "--backend cloud --prefix gherkai- --region us-east-1 --report-dir reports\n")


def _daemon_log_watched_to_the_end() -> dict[str, str]:
    """输入经 `_fix_cloud_submission` 固定的带隧道云端 submit 交出 run 标识之后，守护进程第一次轮询即读到 run 已是 passed 时的整份
    日志（`daemon_logs()` 的形态）。到点时刻是运行期限 03:27:35 加 300 秒，日志里按本机时区写到秒。"""
    closes_text = datetime(2030, 1, 2, 3, 32, 35, tzinfo=timezone.utc).astimezone().replace(tzinfo=None).isoformat(sep=" ")
    return {f"gherkai-tunnel-watch-{FIXED_RUN_ID}.log": (
        f"tunnel-watch: 隧道已建立，等待 run {FIXED_RUN_ID} 结束（最晚到 {closes_text} 关闭）\n"
        f"tunnel-watch: run {FIXED_RUN_ID} 已结束（passed），隧道已关闭\n")}


def _cloud_submission(feature: Path, *, tunneled: bool) -> tuple:
    """云端 submit 建成时写下的提交记录整份，按 (为哪几张表建了句柄, 头那一条写入, 运行态那一条写入, 头里的 meta_json 读成的值, 产物桶里
    jobs 对象的那次写入, jobs 对象的正文读成的值) 排列：提交只为 runs 表建句柄，两条写入都落在它上面；两次写入里另列的那一项不在其中。前提：输入经 `_fix_cloud_submission` 固定，前缀取缺省、区域
    us-east-1、不带 profile，`_patch_cloud_handles` 的替身解析到 base 变体；feature 是 `_write_feature` 写的那一份。带隧道时 job 里的
    地址已映射成公网地址，请求头与预热地址只在头里；头里的 jobs_ref 指向这一次写下的那个 jobs 对象。"""
    revision = "arn:aws:ecs:us-east-1:111122223333:task-definition/gherkai-novaact-worker:7"
    url = f"{PUBLIC}/login" if tunneled else f"{ORIGIN}/login"
    head_item = {"run_id": FIXED_RUN_ID, "item_type": "META", "schema_version": 2, "cli_version": "1.5.0",
                 "deadline_at": "2030-01-02T03:27:35+00:00", "jobs_ref": f"s3://gherkai-artifacts/{_JOBS_KEY}"}
    state_item = {"run_id": FIXED_RUN_ID, "item_type": "STATE", "detached": True, "worker_task_def_arns": [revision],
                  "status": "pending", "status_group": "live", "started_at": "2030-01-02T03:04:05+00:00", "claim_count": 0,
                  "write_seq": 0, "jobs": {f"{feature}:2": {"status": "pending"}}}
    head = {"schema_version": 2, "cli_version": "1.5.0", "worker_protocol_version": 2, "run_id": FIXED_RUN_ID,
            "created_at": "2030-01-02T03:04:05+00:00", "deadline_at": "2030-01-02T03:27:35+00:00",
            "extra_http_headers": {"ngrok-skip-browser-warning": "1"} if tunneled else None, "max_concurrency": 4,
            "steps_dir": None, "worker_variant": "base", "worker_task_defs": {"novaact": revision},
            "session_warmup_url": f"{PUBLIC}/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token={TOKEN}" if tunneled else None}
    jobs_put = {"Bucket": "gherkai-artifacts", "Key": _JOBS_KEY, "ContentType": "application/json", "IfNoneMatch": "*"}
    jobs = [{"scope_id": f"{feature}:2", "scope_name": "s", "engine": "novaact",
             "scenarios": [{"id": f"{feature}:2", "name": "s", "steps": [{"index": 0, "keyword": "When", "text": f'"打开 {url}"'}]}],
             "assertion_votes": 1, "timeout_s": 300.0, "target": {"device": "desktop", "ui_kind": "web"}, "device_request": None}]
    return ["gherkai-runs"], head_item, state_item, head, jobs_put, jobs


def _written_cloud_submission(made: dict, fake_s3) -> tuple:
    """`_patch_cloud_handles` 的假句柄记下的提交记录，按 `_cloud_submission` 的排列：头里的 meta_json 与 jobs 对象的正文（末尾没有
    换行的 JSON）另列，经 `json_doc` 读成值。"""
    [head_item, state_item] = [dict(item) for item in made["ddb_tables"][0].puts]
    [jobs_put] = [dict(put) for put in fake_s3.puts]
    head = json_doc(head_item.pop("meta_json"), end="")
    jobs = json_doc(jobs_put.pop("Body").decode("utf-8"), end="")
    return [table.name for table in made["ddb_tables"]], head_item, state_item, head, jobs_put, jobs


@pytest.mark.parametrize("expose", [True, False], ids=["tunneled", "plain"])
def test_cloud_submit_with_or_without_a_tunnel_compares_only_the_data_versions(expose, tmp_path, monkeypatch,
                                                                               inline_children, tunnel_service):
    """开头的版本比对只看数据版本、不看发行版本（ADR 0037 决策 7 总则 2）：给不给 --expose-local，开头都只读一次数据版本参数、
    不读后端版本戳，三个值相同即通过这一步，后端有没有记下发行版本不影响它。所选变体的记录声明了会话预热支持，之后照常提交。"""
    fake_s3, made, _ = _patch_cloud_handles(monkeypatch, [])
    _fix_cloud_submission(monkeypatch)
    extra = ["--expose-local", ORIGIN] if expose else []
    got = cli_exit(_cloud_submit_argv(tmp_path, *extra))
    inline_children.settle()
    assert got == Exit(0, f"{FIXED_RUN_ID}\n",
                       _cloud_submit_err_with_tunnel(tmp_path) if expose else _CLOUD_SUBMIT_ERR_WITHOUT_TUNNEL)
    assert made["data_versions"] == [("data-versions", "gherkai-", "us-east-1", None)]
    assert typed(_written_cloud_submission(made, fake_s3)) == _cloud_submission(tmp_path / "t.feature", tunneled=expose)
    assert daemon_logs() == (_daemon_log_watched_to_the_end() if expose else {})


def test_cloud_submit_with_tunnel_maps_the_definition_and_hands_the_run_id_to_the_daemon(tmp_path, monkeypatch,
                                                                                         inline_children, tunnel_service):
    """带隧道建成的一次：以 `-P`、新会话启动守护进程，它按给出的 origin 起隧道（到点时刻是运行期限加 300 秒）并回报；提交记录里的 job
    已映射、带请求头与预热地址；交出 run 标识之后守护进程照它轮询，读到终态即关闭会话。stdout 只有 run 标识，stderr 有公网地址那一行、
    守护进程那一句（带日志位置）与查进度的命令。预热地址（带令牌）与请求头只在提交记录的头里，产物桶里的 jobs 对象不带它们（ADR 0030
    决定六「令牌与额外请求头留在头里」）。"""
    fake_s3, made, _ = _patch_cloud_handles(monkeypatch, [])
    spawned: list = []
    inline_children.on_spawn = lambda argv, kw: spawned.append((list(argv), dict(kw)))
    _fix_cloud_submission(monkeypatch)
    got = cli_exit(_cloud_submit_argv(tmp_path, "--expose-local", ORIGIN))
    inline_children.settle()
    assert got == Exit(0, f"{FIXED_RUN_ID}\n", _cloud_submit_err_with_tunnel(tmp_path))
    assert typed(_written_cloud_submission(made, fake_s3)) == _cloud_submission(tmp_path / "t.feature", tunneled=True)
    assert typed(spawned) == _background_call("_tunnel_watch", spawned)
    # 运行期限 03:27:35 加 300 秒
    closes_at = datetime(2030, 1, 2, 3, 32, 35, tzinfo=timezone.utc)
    assert (tunnel_service.events, tunnel_service.starts) == (
        [("prereq",), ("start", closes_at), ("close",)], [{"local_origin": ORIGIN, "closes_at": closes_at, "timeout_s": 20.0}])
    assert inline_children.only().returncode == 0
    assert daemon_logs() == _daemon_log_watched_to_the_end()


@pytest.mark.parametrize("case", list(_PROFILE_CASES))
def test_cloud_submit_with_tunnel_progress_command_carries_the_region_and_the_profile_the_command_resolved(
        case, tmp_path, monkeypatch, inline_children, tunnel_service):
    """带隧道建成时给的查进度命令与不带隧道时同一种拼法（ADR 0041 决策六「照抄的云端命令」一条）：带这次解析出的 region 与报告前缀，
    解析出了 profile 就带上（取自命令行选项、环境变量 AWS_PROFILE 或项目配置文件都一样），值带空格时加引号；三层都没有给时不带。"""
    fake_s3, made, _ = _patch_cloud_handles(monkeypatch, [])
    _fix_cloud_submission(monkeypatch)
    options, shown = _arrange_profile_case(tmp_path, monkeypatch, case)
    got = cli_exit(_cloud_submit_argv(tmp_path, "--expose-local", ORIGIN, *options))
    inline_children.settle()
    assert got == Exit(0, f"{FIXED_RUN_ID}\n", _SUBMIT_PLAN_LINES + (
        f"{ESTABLISHED}\n"
        f"隧道由本机的后台进程持有（日志 {tmp_path / f'gherkai-tunnel-watch-{FIXED_RUN_ID}.log'}），它在 run 结束时关闭隧道。"
        "注意：本机需保持开机联网直到 run 终态——关机或断网会断开隧道，之后要访问被测应用的 job 将以导航失败告终。\n"
        f"已提交到云端（提交记录已落库，云端已接管推进）。查进度：gherkai status {FIXED_RUN_ID} --backend cloud --prefix gherkai- "
        f"--region us-east-1{shown} --report-dir reports\n"))
    assert typed(_written_cloud_submission(made, fake_s3)) == _cloud_submission(tmp_path / "t.feature", tunneled=True)
    assert inline_children.only().returncode == 0 and tunnel_service.closed
    assert daemon_logs() == _daemon_log_watched_to_the_end()


def test_cloud_submit_without_tunnel_starts_no_daemon(tmp_path, monkeypatch, inline_children, tunnel_service):
    """不给 --expose-local：不启动守护进程、不碰隧道服务，提交记录里没有预热地址，提示可关机。"""
    fake_s3, made, _ = _patch_cloud_handles(monkeypatch, [])
    _fix_cloud_submission(monkeypatch)
    assert cli_exit(_cloud_submit_argv(tmp_path)) == Exit(0, f"{FIXED_RUN_ID}\n", _CLOUD_SUBMIT_ERR_WITHOUT_TUNNEL)
    assert typed(_written_cloud_submission(made, fake_s3)) == _cloud_submission(tmp_path / "t.feature", tunneled=False)
    assert inline_children.children == [] and tunnel_service.made == 0


def test_cloud_submit_builds_no_run_when_the_daemon_is_gone_before_the_check(tmp_path, monkeypatch,
                                                                              inline_children, tunnel_service):
    """守护进程回报之后、submit 建 run 之前退出（这里是它的墙钟已过到点时刻）：submit 对回报管道的读端读到文件结束，不建 run、退出码 2。"""
    record: list = []
    _patch_cloud_handles(monkeypatch, record)
    inline_children.watch_kwargs["clock"] = lambda: FAR_FUTURE
    real_gone = handoff.WatchChannel.daemon_gone

    def gone_after_the_daemon_exits(self):
        inline_children.only().wait()
        return real_gone(self)

    monkeypatch.setattr(handoff.WatchChannel, "daemon_gone", gone_after_the_daemon_exits)
    got = cli_exit(_cloud_submit_argv(tmp_path, "--expose-local", ORIGIN))
    inline_children.settle()
    assert got == Exit(2, "", _SUBMIT_PLAN_LINES + "持有隧道的本机后台进程退出了，没有提交；它退出之前如果有输出，原因在上面。"
                                                   "处理好原因之后请重新执行。\n")
    assert record == [("make", "ddb_table", "gherkai-runs", "us-east-1", None), ("make", "s3_client", "us-east-1", None)]
    assert inline_children.only().returncode == 0 and tunnel_service.closed
    assert daemon_logs() == {}  # 守护进程没有收到 run 的标识


# 云端 submit 写提交记录时 PutItem 被拒（AccessDeniedException、消息 denied）的那一句，前缀取缺省
_CREATE_DENIED_SENTENCE = ("submit --backend cloud 写提交记录失败（运行状态表 gherkai-runs，用 --prefix='gherkai-' 拼出）：An error occurred "
                           "(AccessDeniedException) when calling the PutItem operation: denied。没有建立 run，处理好原因之后请重新提交。\n")


def test_cloud_submit_releases_the_daemon_before_reporting_a_failed_create(tmp_path, monkeypatch,
                                                                           inline_children, tunnel_service):
    """建 run 撞 AWS 错：退出码 2、一句诊断。submit 先关闭守护进程的标准输入、等它退出再打出诊断：这句打出时守护进程的主体已经关闭
    会话、返回。替身不另加等待，这一点由 submit 自己的等待保证。"""
    from botocore.exceptions import ClientError

    _patch_cloud_handles(monkeypatch, [])
    real_make = m.compose._make_ddb_table

    def make_failing(table, *, region, profile):
        t = real_make(table, region=region, profile=profile)

        def boom_put(**kw):
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "denied"}}, "PutItem")

        t.put_item = boom_put
        return t

    monkeypatch.setattr(m.compose, "_make_ddb_table", make_failing)
    daemon_at_report: list[tuple] = []
    real_progress = m._progress

    def progress(*a, **k):
        if a and "写提交记录失败" in str(a[0]):
            daemon_at_report.append((tunnel_service.closed, inline_children.only().returncode))
        real_progress(*a, **k)

    monkeypatch.setattr(m, "_progress", progress)
    _fix_run_id(monkeypatch)
    got = cli_exit(_cloud_submit_argv(tmp_path, "--expose-local", ORIGIN))
    inline_children.settle()
    assert got == Exit(2, "", _SUBMIT_PLAN_LINES + _CREATE_DENIED_SENTENCE)
    assert daemon_at_report == [(True, 0)]   # 会话已关闭，主体已经返回
    assert inline_children.only().returncode == 0 and tunnel_service.closed
    assert daemon_logs() == {}  # 守护进程没有收到 run 的标识


def test_cloud_submit_stops_waiting_for_the_daemon_after_the_close_limit(tmp_path, monkeypatch,
                                                                          inline_children, tunnel_service):
    """建 run 失败、守护进程关闭会话一直没有完成（不退出）：submit 等到关闭会话的时限加 1 秒就不再等，照样报错、退出码 2。用例把
    关闭会话的时限调成 0，等待即为 1 秒。"""
    from botocore.exceptions import ClientError

    _patch_cloud_handles(monkeypatch, [])
    monkeypatch.setattr(gtunnel, "CLOSE_TIMEOUT_S", 0.0)
    real_make = m.compose._make_ddb_table

    def make_failing(table, *, region, profile):
        t = real_make(table, region=region, profile=profile)

        def boom_put(**kw):
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "denied"}}, "PutItem")

        t.put_item = boom_put
        return t

    monkeypatch.setattr(m.compose, "_make_ddb_table", make_failing)
    unblock = threading.Event()
    real_close = tunnel_service._close

    def stuck_close():
        unblock.wait(10)
        real_close()

    monkeypatch.setattr(tunnel_service, "_close", stuck_close)
    seen: dict = {}
    real_release = handoff.WatchChannel.release

    def timed_release(self, *, wait_s=0.0):
        seen.setdefault("release", (time.monotonic(), wait_s))
        return real_release(self, wait_s=wait_s)

    monkeypatch.setattr(handoff.WatchChannel, "release", timed_release)
    real_progress = m._progress

    def progress(*a, **k):
        if a and "写提交记录失败" in str(a[0]):
            seen["reported"] = (time.monotonic(), tunnel_service.closed)
        real_progress(*a, **k)

    monkeypatch.setattr(m, "_progress", progress)
    _fix_run_id(monkeypatch)
    try:
        got = cli_exit(_cloud_submit_argv(tmp_path, "--expose-local", ORIGIN))
    finally:
        unblock.set()
    inline_children.settle()
    assert got == Exit(2, "", _SUBMIT_PLAN_LINES + _CREATE_DENIED_SENTENCE)
    (released_at, wait_s), (reported_at, closed_when_reported) = seen["release"], seen["reported"]
    assert wait_s == 1.0 and not closed_when_reported
    assert 1.0 <= reported_at - released_at < 3.0
    assert inline_children.only().returncode == 0 and tunnel_service.closed
    assert daemon_logs() == {}  # 守护进程没有收到 run 的标识


def test_cloud_submit_still_succeeds_when_the_daemon_is_gone_after_the_check(tmp_path, monkeypatch,
                                                                             inline_children, tunnel_service):
    """查过之后守护进程才没了：run 已经建成、由云端推进，交出 run 标识写不进去；照常输出 run 标识、退出码 0，另说明隧道已不再可用。"""
    fake_s3, made, _ = _patch_cloud_handles(monkeypatch, [])
    _fix_cloud_submission(monkeypatch)
    gate = threading.Event()
    real_now = compose.now
    inline_children.watch_kwargs["clock"] = lambda: FAR_FUTURE if gate.is_set() else real_now()
    real_hand_over = handoff.WatchChannel.hand_over

    def hand_over_after_the_daemon_exits(self, run_id):
        gate.set()
        inline_children.only().wait()
        return real_hand_over(self, run_id)

    monkeypatch.setattr(handoff.WatchChannel, "hand_over", hand_over_after_the_daemon_exits)
    got = cli_exit(_cloud_submit_argv(tmp_path, "--expose-local", ORIGIN))
    inline_children.settle()
    assert got == Exit(0, f"{FIXED_RUN_ID}\n", _SUBMIT_PLAN_LINES + (
        f"run {FIXED_RUN_ID} 已经提交，但持有隧道的本机后台进程已经退出（它退出之前如果有输出，原因在上面），隧道已不再可用："
        "这个 run 里要访问被测应用的 job 会失败。处理好原因之后请重新提交。\n"
        f"已提交到云端（提交记录已落库，云端已接管推进）。查进度：gherkai status {FIXED_RUN_ID} --backend cloud --prefix gherkai- "
        "--region us-east-1 --report-dir reports\n"))
    assert typed(_written_cloud_submission(made, fake_s3)) == _cloud_submission(tmp_path / "t.feature", tunneled=True)
    assert tunnel_service.closed
    assert daemon_logs() == {}  # 守护进程在交出 run 的标识之前已经退出


def test_cloud_submit_checks_the_daemon_right_before_creating_the_run(tmp_path, monkeypatch, inline_children,
                                                                      tunnel_service):
    """建 run 之前查一次守护进程还在不在：查在装配存储之后、紧挨建 run，查过之后到建 run 之间不再装配别的东西。"""
    fake_s3, made, _ = _patch_cloud_handles(monkeypatch, [])
    _fix_cloud_submission(monkeypatch)
    order: list[str] = []
    real_build = m.compose.build_cloud_stores

    def build(**kw):
        order.append("build_cloud_stores")
        run_store, result_store, report_store = real_build(**kw)
        real_create = run_store.create_run

        def create(meta, initial_state):
            order.append("create_run")
            return real_create(meta, initial_state)

        run_store.create_run = create
        return run_store, result_store, report_store

    monkeypatch.setattr(m.compose, "build_cloud_stores", build)
    real_gone = handoff.WatchChannel.daemon_gone

    def gone(self):
        order.append("daemon_gone")
        return real_gone(self)

    monkeypatch.setattr(handoff.WatchChannel, "daemon_gone", gone)
    got = cli_exit(_cloud_submit_argv(tmp_path, "--expose-local", ORIGIN))
    inline_children.settle()
    assert got == Exit(0, f"{FIXED_RUN_ID}\n", _cloud_submit_err_with_tunnel(tmp_path))
    assert order == ["build_cloud_stores", "daemon_gone", "create_run"]
    assert typed(_written_cloud_submission(made, fake_s3)) == _cloud_submission(tmp_path / "t.feature", tunneled=True)
    assert daemon_logs() == _daemon_log_watched_to_the_end()


def test_ctrl_c_while_waiting_for_the_daemon_builds_no_run(tmp_path, monkeypatch, inline_children,
                                                           tunnel_service, interrupt_submit):
    """等守护进程回报时 Ctrl-C：「已停止提交，没有建立 run。」、130；守护进程回报写不出去，关闭会话、退出。"""
    record: list = []
    _patch_cloud_handles(monkeypatch, record)
    tunnel_service.on_start = interrupt_submit("已停止提交，没有建立 run。")
    got = cli_exit(_cloud_submit_argv(tmp_path, "--expose-local", ORIGIN))
    inline_children.settle()
    assert got == Exit(130, "", _SUBMIT_PLAN_LINES + "已停止提交，没有建立 run。\n")
    assert record == []
    assert inline_children.only().returncode == 0 and tunnel_service.closed
    assert daemon_logs() == {}  # 守护进程没有收到 run 的标识


class _InterruptedCreate:
    """create_run 里被 Ctrl-C 打断的假 RunStore。"""

    def create_run(self, meta, state):
        raise KeyboardInterrupt


@pytest.mark.parametrize("expose", [True, False], ids=["tunneled", "plain"])
def test_ctrl_c_inside_create_run_says_the_run_may_exist(expose, tmp_path, monkeypatch, inline_children,
                                                         tunnel_service):
    """中断落在建 run 里面（给不给 --expose-local 都接）：说明 run 可能已经写入云端、给出按这个 run 标识查看的 status 命令，查不到再
    重新提交，130，stdout 不输出；带隧道时另说明隧道已不再可用，守护进程读到标准输入关闭即关闭会话。"""
    _patch_cloud_handles(monkeypatch, [])
    _fix_run_id(monkeypatch)
    monkeypatch.setattr(m.compose, "build_cloud_stores", lambda **kw: (_InterruptedCreate(), object(), object()))
    extra = ["--expose-local", ORIGIN] if expose else []
    got = cli_exit(_cloud_submit_argv(tmp_path, *extra))
    inline_children.settle()
    tunnel_clause = "隧道已不再可用，这个 run 如果已经写入，其中要访问被测应用的 job 会失败。" if expose else ""
    assert got == Exit(130, "", _SUBMIT_PLAN_LINES + (
        f"提交被中断。run {FIXED_RUN_ID} 可能已经写入云端，请先用 gherkai status {FIXED_RUN_ID} --backend cloud "
        f"--prefix gherkai- --region us-east-1 --report-dir reports 查看{_TERMINAL_REMINDER}；过几秒仍查不到这个 run 再重新提交。"
        f"{tunnel_clause}\n"))
    if expose:
        assert inline_children.only().returncode == 0 and tunnel_service.closed
    assert daemon_logs() == {}  # 带隧道时守护进程没有收到 run 的标识


@pytest.mark.parametrize("case", list(_PROFILE_CASES))
def test_ctrl_c_inside_create_run_reminds_to_use_the_same_terminal_when_the_command_has_no_profile(
        case, tmp_path, monkeypatch, inline_children):
    """中断落在建 run 里面与建 run 结果不确定是同一种不确定，同一条命令、同一种结构：按这个 run 标识查看的 status 命令带这次解析出的
    region 与报告前缀，解析出了 profile 就带上（取自命令行选项、环境变量 AWS_PROFILE 或项目配置文件都一样）；命令里没有 profile 时（三层
    都没有给，交给 SDK 的缺省），命令之后给出与结果不确定那一句同一句提醒，带着 profile 时没有（ADR 0041 决策六「照抄的云端命令」一条）。"""
    _patch_cloud_handles(monkeypatch, [])
    _fix_run_id(monkeypatch)
    monkeypatch.setattr(m.compose, "build_cloud_stores", lambda **kw: (_InterruptedCreate(), object(), object()))
    options, shown = _arrange_profile_case(tmp_path, monkeypatch, case)
    got = cli_exit(_cloud_submit_argv(tmp_path, *options))
    reminder = _TERMINAL_REMINDER if shown == "" else ""
    assert got == Exit(130, "", _SUBMIT_PLAN_LINES + (
        f"提交被中断。run {FIXED_RUN_ID} 可能已经写入云端，请先用 gherkai status {FIXED_RUN_ID} --backend cloud --prefix gherkai- "
        f"--region us-east-1{shown} --report-dir reports 查看{reminder}；过几秒仍查不到这个 run 再重新提交。\n"))


@pytest.mark.parametrize("expose", [False, True], ids=["plain", "tunneled"])
def test_ctrl_c_after_create_run_gives_a_status_command_with_the_custom_report_prefix(
        expose, tmp_path, monkeypatch, inline_children, tunnel_service):
    """后端的报告前缀是 `custom`、提交时给了 `--report-dir custom`，建 run 返回之后被中断：说明里给出的查进度命令带
    `--report-dir custom`，照抄执行时与后端的报告前缀一致（ADR 0041 决策六「照抄的云端命令」一条）。带隧道时中断落在交出 run 标识
    之前，不带隧道时落在打出提交结果的那一行。"""
    _isolate_project_config(tmp_path, monkeypatch)
    fake_s3, made, _ = _patch_cloud_handles(monkeypatch, [])
    _fix_cloud_submission(monkeypatch)
    _backend_with_report_prefix(monkeypatch, "custom")
    if expose:
        def interrupted_hand_over(self, run_id):
            raise KeyboardInterrupt

        monkeypatch.setattr(handoff.WatchChannel, "hand_over", interrupted_hand_over)
    else:
        real_progress = m._progress

        def progress(*a, **k):
            if a and str(a[0]).startswith("已提交到云端"):
                raise KeyboardInterrupt
            real_progress(*a, **k)

        monkeypatch.setattr(m, "_progress", progress)
    extra = ["--expose-local", ORIGIN] if expose else []
    got = cli_exit(_cloud_submit_argv(tmp_path, "--report-dir", "custom", *extra))
    inline_children.settle()
    tunnel_clause = "隧道已不再可用，这个 run 里要访问被测应用的 job 会失败。" if expose else ""
    # 后端探查的替身里两个推进 Lambda 的环境变量没有 MAX_CONCURRENCY，提交前检查按推进器的缺省 1 算，所以 plan 之后有一行并发上限的提示
    assert got == Exit(130, "", (
        "plan: 1 job(s)  (default_engine=novaact)\n"
        "提示：--max-concurrency=4 超过后端为单个 run 设的并发上限 1，本 run 将按 1 并行——要更高并发由部署方调高后端 stack"
        "（gherkai-deploy-aws）的 MAX_CONCURRENCY 后重新部署。\n"
        "novaact: variant base · digest sha256:abababababab · revision "
        "arn:aws:ecs:us-east-1:111122223333:task-definition/gherkai-novaact-worker:7\n"
        f"run {FIXED_RUN_ID} 已经提交，提交命令随后被中断。{tunnel_clause}查进度：gherkai status {FIXED_RUN_ID} --backend cloud "
        "--prefix gherkai- --region us-east-1 --report-dir custom\n"))
    assert typed(_written_cloud_submission(made, fake_s3)) == _cloud_submission(tmp_path / "t.feature", tunneled=expose)
    assert daemon_logs() == {}  # 带隧道时守护进程没有收到 run 的标识


def test_ctrl_c_after_create_run_before_handing_over_says_the_tunnel_is_unusable(tmp_path, monkeypatch,
                                                                                  inline_children, tunnel_service):
    """建 run 已经返回、交出 run 标识之前 Ctrl-C：说明 run 已经提交、隧道已不再可用，给出查进度的命令，130、stdout 不输出；
    守护进程没有收到标识，读到标准输入关闭即关闭会话。"""
    fake_s3, made, _ = _patch_cloud_handles(monkeypatch, [])
    _fix_cloud_submission(monkeypatch)

    def interrupted_hand_over(self, run_id):
        raise KeyboardInterrupt

    monkeypatch.setattr(handoff.WatchChannel, "hand_over", interrupted_hand_over)
    got = cli_exit(_cloud_submit_argv(tmp_path, "--expose-local", ORIGIN))
    inline_children.settle()
    assert got == Exit(130, "", _SUBMIT_PLAN_LINES + (
        f"run {FIXED_RUN_ID} 已经提交，提交命令随后被中断。隧道已不再可用，这个 run 里要访问被测应用的 job 会失败。"
        f"查进度：gherkai status {FIXED_RUN_ID} --backend cloud --prefix gherkai- --region us-east-1 --report-dir reports\n"))
    assert typed(_written_cloud_submission(made, fake_s3)) == _cloud_submission(tmp_path / "t.feature", tunneled=True)
    child = inline_children.only()
    assert child.returncode == 0 and daemon_logs() == {} and tunnel_service.closed
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler  # 中断在推迟的那一段里抛出，换上的处置照样恢复


def _cloud_handed_over_then_interrupted(tmp_path: Path) -> str:
    """带隧道的云端 submit 交出 run 标识之后被 Ctrl-C 打断时的整个标准错误：输入经 `_fix_cloud_submission` 固定，前缀取缺省、区域
    us-east-1、不带 profile。守护进程收到了标识、照常持有隧道，所以隧道仍在用的几句（公网地址那一行、持有说明与保持开机联网）各恰好
    一次，在中断那一句之前；中断那一句不说隧道已不再可用。"""
    return (_SUBMIT_PLAN_LINES + f"{ESTABLISHED}\n"
            f"隧道由本机的后台进程持有（日志 {tmp_path / f'gherkai-tunnel-watch-{FIXED_RUN_ID}.log'}），它在 run 结束时关闭隧道。"
            "注意：本机需保持开机联网直到 run 终态——关机或断网会断开隧道，之后要访问被测应用的 job 将以导航失败告终。\n"
            f"run {FIXED_RUN_ID} 已经提交，提交命令随后被中断。查进度：gherkai status {FIXED_RUN_ID} --backend cloud --prefix gherkai- "
            "--region us-east-1 --report-dir reports\n")


def test_ctrl_c_between_handing_over_and_noting_it_does_not_claim_the_tunnel_is_unusable(tmp_path, monkeypatch,
                                                                                          inline_children,
                                                                                          tunnel_service):
    """真实的 SIGINT 恰在 run 标识写进守护进程之后、submit 记下「交成了」之前到达：推迟到记下之后、隧道仍在用的几句给出之后才按中断
    处理，所以这几句都在、说明里没有「隧道已不再可用」，130、标准输出不输出——守护进程确实收到了标识，照常持有隧道到 run 结束。"""
    fake_s3, made, _ = _patch_cloud_handles(monkeypatch, [])
    _fix_cloud_submission(monkeypatch)
    real_hand_over = handoff.WatchChannel.hand_over

    def hand_over_then_sigint(self, run_id):
        delivered = real_hand_over(self, run_id)
        signal.raise_signal(signal.SIGINT)
        return delivered

    monkeypatch.setattr(handoff.WatchChannel, "hand_over", hand_over_then_sigint)
    got = cli_exit(_cloud_submit_argv(tmp_path, "--expose-local", ORIGIN))
    inline_children.settle()
    assert got == Exit(130, "", _cloud_handed_over_then_interrupted(tmp_path))
    assert typed(_written_cloud_submission(made, fake_s3)) == _cloud_submission(tmp_path / "t.feature", tunneled=True)
    assert daemon_logs() == _daemon_log_watched_to_the_end()
    assert inline_children.only().returncode == 0 and tunnel_service.closed
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler  # 推迟期间换上的处置已恢复


def test_ctrl_c_between_the_tunnel_line_and_the_holding_note_gives_each_once(tmp_path, monkeypatch, inline_children,
                                                                             tunnel_service):
    """真实的 SIGINT 恰在云端 submit 写出公网地址那一行之后、持有说明之前到达：推迟到这几句都给出之后才按中断处理，持有说明恰好一次、
    公网地址那一行不重复，其后是 run 已经提交的那一句，130、标准输出不输出；守护进程照常持有隧道到 run 结束。"""
    fake_s3, made, _ = _patch_cloud_handles(monkeypatch, [])
    _fix_cloud_submission(monkeypatch)
    real_progress = m._progress
    fired: list = []

    def progress(*a, **k):
        real_progress(*a, **k)
        if a and str(a[0]).startswith("隧道已建立") and not fired:
            fired.append(a[0])
            signal.raise_signal(signal.SIGINT)

    monkeypatch.setattr(m, "_progress", progress)
    got = cli_exit(_cloud_submit_argv(tmp_path, "--expose-local", ORIGIN))
    inline_children.settle()
    assert got == Exit(130, "", _cloud_handed_over_then_interrupted(tmp_path))
    assert fired == [ESTABLISHED]
    assert typed(_written_cloud_submission(made, fake_s3)) == _cloud_submission(tmp_path / "t.feature", tunneled=True)
    assert daemon_logs() == _daemon_log_watched_to_the_end()
    assert inline_children.only().returncode == 0 and tunnel_service.closed
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler  # 推迟期间换上的处置已恢复


def test_ctrl_c_while_printing_the_result_of_a_plain_cloud_submit(tmp_path, monkeypatch, inline_children):
    """不带隧道、建 run 之后输出结果时 Ctrl-C：说明 run 已经提交、给出查进度的命令，不提隧道，130。"""
    fake_s3, made, _ = _patch_cloud_handles(monkeypatch, [])
    _fix_cloud_submission(monkeypatch)
    real_progress = m._progress

    def progress(*a, **k):
        if a and str(a[0]).startswith("已提交到云端"):
            raise KeyboardInterrupt
        real_progress(*a, **k)

    monkeypatch.setattr(m, "_progress", progress)
    assert cli_exit(_cloud_submit_argv(tmp_path)) == Exit(130, "", _SUBMIT_PLAN_LINES + (
        f"run {FIXED_RUN_ID} 已经提交，提交命令随后被中断。查进度：gherkai status {FIXED_RUN_ID} --backend cloud --prefix gherkai- "
        "--region us-east-1 --report-dir reports\n"))
    assert typed(_written_cloud_submission(made, fake_s3)) == _cloud_submission(tmp_path / "t.feature", tunneled=False)


# ---- 真实进程、真实内核上的边界检查（ADR 0054 决策四）----

# 两个平台上不用挂载就有的、不在清单里的文件系统：macOS 的 /dev（devfs），Linux 的 /proc（proc）
_PSEUDO_FILESYSTEM = {"darwin": ("/dev", "devfs"), "linux": ("/proc", "proc")}
# 假 worker：经 GHERKAI_WORKER_<引擎>_CMD 起，能力自述原样给出参数里那份文件的内容，匹配查询逐条答作走 AI，别的入口以 3 退出
_FAKE_WORKER = """\
import json, sys
caps, flag = sys.argv[1], sys.argv[2]
if flag == "--capabilities":
    print(open(caps, encoding="utf-8").read())
elif flag == "--match-steps":
    print(json.dumps([None for _ in json.load(sys.stdin)]))
else:
    sys.exit(3)
"""


def _isolated_child_env(tmp_path: Path) -> dict[str, str]:
    """起真实子进程执行 gherkai 时的环境：两个引擎的 worker 都换成 `_FAKE_WORKER`（能力自述取 `_fake_worker` 里的值），不读配置文件
    与 steps 目录的环境变量，不带隧道令牌；AWS 用假凭证、端点指向本机一个不监听的端口，子进程碰到 AWS 也只会在本机失败。"""
    import json
    import shlex

    from _fake_worker import FAKE_DETERMINISTIC_STEPS, FAKE_MIN_GRACE_S, FAKE_MODEL_ID
    from gherkai_core.wire import WORKER_PROTOCOL_VERSION

    worker = tmp_path / "fake_worker.py"
    worker.write_text(_FAKE_WORKER, encoding="utf-8")
    env = {k: v for k, v in os.environ.items()
           if k not in ("NGROK_AUTHTOKEN", "GHERKAI_CONFIG", "GHERKAI_STEPS_DIR", "AWS_PROFILE")}
    for engine, grace in FAKE_MIN_GRACE_S.items():
        caps = tmp_path / f"caps-{engine}.json"
        caps.write_text(json.dumps({
            "schema_version": WORKER_PROTOCOL_VERSION, "engine": engine, "min_grace_s": grace,
            "targets": [{"device": "desktop", "ui_kinds": ["web"]}], "deterministic_steps": FAKE_DETERMINISTIC_STEPS,
            "model_id": FAKE_MODEL_ID[engine], compose.SESSION_WARMUP_KEY: True}), encoding="utf-8")
        env[f"GHERKAI_WORKER_{engine.upper()}_CMD"] = shlex.join([sys.executable, str(worker), str(caps)])
        env.pop(f"GHERKAI_WORKER_{engine.upper()}_CWD", None)
    env.update(AWS_ENDPOINT_URL="http://127.0.0.1:9", AWS_ACCESS_KEY_ID="testing", AWS_SECRET_ACCESS_KEY="testing",
               AWS_EC2_METADATA_DISABLED="true")
    return env


@pytest.mark.real_filesystem
def test_run_in_a_real_process_rejects_a_report_dir_on_a_pseudo_filesystem_of_the_kernel(tmp_path):
    """真实进程、真实内核：报告目录在 macOS 的 /dev（Linux 上是 /proc）之下一个不存在的位置，`gherkai run` 在前置检查里按最近一层
    已存在的上级判断，以退出码 2 结束，标准输出为空，标准错误的末行是文件系统不受支持的那一句，什么都不建。子进程里没有测试的替身，
    文件系统类型是真实取到的；worker 是假的（不会被问到：被拒发生在问 worker 之前）。"""
    if sys.platform not in _PSEUDO_FILESYSTEM:
        pytest.skip("只核 macOS 与 Linux")
    base, fs_type = _PSEUDO_FILESYSTEM[sys.platform]
    report_dir = Path(base) / f"gherkai-missing-{os.getpid()}-{time.monotonic_ns()}" / "reports"
    assert not report_dir.parent.exists()
    got = process_exit([sys.executable, "-P", "-m", "gherkai_cli", "run", str(_write_feature(tmp_path)),
                        "--report-dir", str(report_dir)], env=_isolated_child_env(tmp_path), cwd=tmp_path)
    # 报告目录的边界检查排在 plan 的进度行之前，所以标准错误只有这一句
    assert got == WorkerExit(2, "", (
        f"报告目录 {report_dir} 还不存在，按最近一层已存在的上级 {base} 判断，它所在的文件系统是 {fs_type}，本机后端不支持："
        f"{_NOT_KNOWABLE}请把报告目录（--report-dir 选项，或配置文件里的 report-dir）换到本机磁盘上的目录（macOS 支持 apfs；"
        "Linux 支持 ext4、tmpfs、overlay、xfs、btrfs、ext3）；多台机器共用运行记录请用云端后端。\n"))
    assert not report_dir.parent.exists()


def _lock_state_of(path: Path) -> run_dir.LockState:
    """另开一次 path、不阻塞地取排他锁，随即关闭（拿到的锁随之放开）。"""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        return run_dir.try_lock(fd).state
    finally:
        os.close(fd)


def _signal_while_paused(proc, held: Path, release: Path) -> None:
    """子进程（`running_process` 的句柄）停在某一步里时对它发 SIGINT：等一会儿让信号送达，核对它没有因此退出（处理器只记下、不打断
    这一步）、held 上的锁仍被持有，再放行。"""
    assert _lock_state_of(held) is run_dir.LockState.HELD
    proc.send(signal.SIGINT)
    time.sleep(0.5)
    assert proc.running, "收到的 SIGINT 打断了正在做的一步"
    assert _lock_state_of(held) is run_dir.LockState.HELD
    release.touch()


# 在指定的几步里依次停下等 SIGINT 的前台 run：第一个参数是逗号分隔的停点，before-rename / after-rename 在打了补丁的 os.rename 里、
# 真实的改名之前或之后，engines 在装配引擎时，finalize 在按中断做结束写的那一步的入口；第 n 个停点停下时在工作目录里放 ready-n，
# 等到 release-n 出现再接着执行。持有者是生产用的（这个进程里没有测试的替身），能力自述取 _fake_worker 的替身，不开始执行。只用 ASCII
_INTERRUPTED_CREATE_DRIVER = r"""
import os, sys, time
from pathlib import Path
points, work, feature, tests_dir, run_id = sys.argv[1].split(","), Path(sys.argv[2]), sys.argv[3], sys.argv[4], sys.argv[5]
sys.path.insert(0, tests_dir)
import gherkai_cli.__main__ as m
from gherkai_core.adapters.run_store import run_dir
from gherkai_core.persist import RunPersistence
from gherkai_runtime import compose
from _fake_worker import fake_query_capabilities
compose.query_capabilities = fake_query_capabilities
compose.new_run_id = lambda at=None: run_id
real_rename, real_engines, real_finalize = os.rename, compose.build_engines, RunPersistence.finalize
passed = []

def at(point):
    if point not in points:
        return
    passed.append(point)
    n = len(passed)
    (work / ("ready-%d" % n)).touch()
    deadline = time.monotonic() + 60
    while not (work / ("release-%d" % n)).exists() and time.monotonic() < deadline:
        time.sleep(0.01)

def rename(src, dst, *a, **k):
    staging = Path(src).name.startswith(run_dir.STAGING_PREFIX)
    if staging:
        at("before-rename")
    real_rename(src, dst, *a, **k)
    if staging:
        at("after-rename")

def build_engines(**kw):
    at("engines")
    return real_engines(**kw)

def finalize(self, execution):
    at("finalize")
    return real_finalize(self, execution)

def no_schedule(*a, **k):
    raise SystemExit(99)

os.rename, compose.build_engines, RunPersistence.finalize, m.schedule = rename, build_engines, finalize, no_schedule
sys.exit(m.main(["run", feature, "--report-dir", str(work / "reports")]))
"""


@pytest.mark.real_filesystem
@pytest.mark.parametrize("points", ["after-rename", "before-rename", "engines", "after-rename,finalize"],
                         ids=["after-rename", "before-rename", "assembling-engines", "twice"])
def test_a_real_ctrl_c_while_creating_the_run_is_handled_after_the_run_is_created(points, tmp_path):
    """真实进程、真实信号：前台 run 停在建 run 的调用里（真实的改名之前或之后）或建 run 之后的装配引擎时收到 SIGINT；`twice` 在改名之后
    按一次、在按中断做结束写的那一步的入口再按一次。处理器只记下，所以进程不在这时退出，发信号之前与之后锁都被持有（改名之前是暂存目录
    上的、之后是 run 目录上的）；放行之后建 run 照常完成，启动第一个 job 之前看到中断，由这个进程自己按「使用方中断」那一行做结束写、
    生成报告，以 130 结束，标准输出为空、不打回溯，末行说这个 run 已因中断记为已结束，与记录、报告一致；没有留下暂存目录，进程退出之后
    锁随即拿得到。各种时机结果相同。"""
    from test_settle_runs import _between

    reports = tmp_path / "reports"
    feat = _write_feature(tmp_path)
    launched = datetime.now(timezone.utc)
    with running_process(
            [sys.executable, "-P", "-c", _INTERRUPTED_CREATE_DRIVER, points, str(tmp_path), str(feat),
             str(Path(__file__).parent), FIXED_RUN_ID],
            cwd=tmp_path, env=_isolated_child_env(tmp_path)) as proc:
        for n, point in enumerate(points.split(","), start=1):
            wait_for_path(tmp_path / f"ready-{n}", timeout=60)   # 停到第 n 个停点
            if n == 1:
                first_paused = datetime.now(timezone.utc)
            [name] = os.listdir(reports)
            assert name.startswith(run_dir.STAGING_PREFIX) if point == "before-rename" else name == FIXED_RUN_ID
            last_released = datetime.now(timezone.utc)
            _signal_while_paused(proc, reports / name, tmp_path / f"release-{n}")
        got = proc.wait(timeout=60)
    finished = datetime.now(timezone.utc)
    assert got == WorkerExit(130, "", _plan_lines(feat) + _ended_by_the_interrupt_line(reports) + "\n")
    # 建 run 与结束写在真实子进程里取墙钟，记下的两个时刻固定不了，按要素比：建 run 读钟在进程启动之后、第一个停点之前，结束写读钟
    # 在最后一次放行之后、进程结束之前（前一段整个在后一段之前，结束时刻因此晚于开始时刻）
    assert _interrupt_end_written(reports) == ([FIXED_RUN_ID], {
        "run_id": FIXED_RUN_ID, "status": "aborted", "started_at": _between(launched, first_paused),
        "ended_at": _between(last_released, finished),
        "message": "收到中断信号，余下的 job 不再启动", "claim_count": 0,
        "jobs": [{"scope_id": f"{feat}:2", "status": "skipped", "session_id": None, "message": "收到中断信号，本 job 没有启动"}]},
        True)
    assert _lock_state_of(reports / FIXED_RUN_ID) is run_dir.LockState.ACQUIRED


# 本机后台推进进程的模块搜索路径上放的 sitecustomize：给 os.rename 打补丁，改名暂存目录之前在 PAUSE 目录里放一个 paused 文件，
# 等到 release 文件出现再改名。只用 ASCII
_PAUSE_BEFORE_THE_RENAME = r"""
import os, time
_dir = os.environ.get("GHERKAI_TEST_PAUSE_DIR")
if _dir:
    _real_rename = os.rename

    def _rename(src, dst, *a, **k):
        if os.path.basename(os.fspath(src)).startswith(".gherkai-creating-"):
            open(os.path.join(_dir, "paused"), "w").close()
            deadline = time.monotonic() + 60
            while not os.path.exists(os.path.join(_dir, "release")) and time.monotonic() < deadline:
                time.sleep(0.01)
        return _real_rename(src, dst, *a, **k)

    os.rename = _rename
"""


@pytest.mark.real_filesystem
def test_a_real_sigint_while_the_advancer_creates_the_run_ends_it_and_leaves_the_staging_directory(tmp_path):
    """真实进程、真实信号：本机后台推进进程（以 `-P`、新会话启动的 `_reconcile` 入口，测试一侧充当 submit：经标准输入交出输入、
    读回报管道，标准输入的写端一直开着）停在建 run 的调用里、真实的改名之前时收到 SIGINT。它对 SIGINT 取缺省处置，随即被这个信号
    结束：标准错误没有回溯、没有 KeyboardInterrupt，没有回报，提交的一方读到的是回报管道的文件结束；报告目录里只留下暂存目录
    （与被 SIGKILL 结束时相同），里面是建 run 写下的整份运行定义与运行态，没有以 run 标识命名的目录，暂存目录上的锁随进程退出拿得到。"""
    from importlib import metadata

    from test_settle_runs import _between

    hook, pause, reports = tmp_path / "hook", tmp_path / "pause", tmp_path / "reports"
    hook.mkdir()
    pause.mkdir()
    (hook / "sitecustomize.py").write_text(_PAUSE_BEFORE_THE_RENAME, encoding="utf-8")
    env = _isolated_child_env(tmp_path)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(hook), env.get("PYTHONPATH")) if p)
    env["GHERKAI_TEST_PAUSE_DIR"] = str(pause)
    job = Job(scope_id="s", scope_name="s", engine="novaact", timeout_s=300.0,
              scenarios=(Scenario(id="t.feature:2", name="s", steps=(Step(0, "When", "打开首页"),)),))
    line = handoff.encode_advancer_input(handoff.AdvancerInput(
        jobs=(job,), steps_dir=None, max_concurrency=1, per_job_tail_s=310.0, expose_local=None,
        tunnel_provider="ngrok", region="us-east-1", profile=None, report_dir=str(reports)))
    report_r, report_w = os.pipe()
    launched = datetime.now(timezone.utc)
    try:
        with running_process([sys.executable, "-P", "-m", "gherkai_cli", "_reconcile", "--report-fd", str(report_w)],
                             stdin=KEEP_OPEN, pass_fds=(report_w,), start_new_session=True, cwd=tmp_path, env=env) as proc:
            os.close(report_w)
            proc.write(line)
            wait_for_path(pause / "paused", timeout=60)   # 停到建 run 的调用里
            [staging] = os.listdir(reports)
            assert staging.startswith(run_dir.STAGING_PREFIX)
            assert _lock_state_of(reports / staging) is run_dir.LockState.HELD
            proc.send(signal.SIGINT)
            got = proc.wait(timeout=20)  # 被信号结束即刻返回；停在建 run 里没有结束的，到时限由辅助结束它、让用例失败
        reported = handoff.read_line(report_r)
    finally:
        os.close(report_r)
    finished = datetime.now(timezone.utc)
    assert (got, reported) == (WorkerExit(-signal.SIGINT, "", ""), b"")
    # run 标识与建 run 的时刻在后台推进进程里随机生成或取墙钟，固定不了，按要素比：run 标识按形态比，两个时刻落在这个进程的执行期间，
    # 期限比创建时刻晚 1510 秒（这个 job 的预算 300 秒、交来的每 job 尾段 310 秒与一次性余量 900 秒）；发行版本是同一个解释器装好的
    # 包元数据里的那一个
    run_id = matching_text(r"\d{8}T\d{6}Z-[0-9a-f]{6}")
    within, margin = _between(launched, finished), timedelta(seconds=1510)
    # 报告目录的整份快照，两份记录取字节、按 UTF-8 严格解码之后读成 JSON 文档
    written = {path: json_doc(entry.data.decode("utf-8"), end="") if type(entry) is File else entry
               for path, entry in tree(reports).items()}
    assert written == {
        ".": Dir(), staging: Dir(),
        f"{staging}/run_meta.json": {
            "schema_version": 2, "cli_version": metadata.version("gherkai"), "worker_protocol_version": 2, "run_id": run_id,
            "created_at": within, "deadline_at": _between(launched + margin, finished + margin),
            "jobs": [{"scope_id": "s", "scope_name": "s", "engine": "novaact",
                      "scenarios": [{"id": "t.feature:2", "name": "s", "steps": [{"index": 0, "keyword": "When", "text": "打开首页"}]}],
                      "assertion_votes": 1, "timeout_s": 300.0, "target": {"device": "desktop", "ui_kind": "web"},
                      "device_request": None}],
            "extra_http_headers": None, "max_concurrency": 1, "steps_dir": None, "worker_variant": None, "worker_task_defs": None,
            "session_warmup_url": None},
        f"{staging}/run_state.json": {
            "detached": True, "run_id": run_id, "status": "pending", "started_at": within, "claim_count": 0,
            "jobs": [{"scope_id": "s", "status": "pending", "session_id": None}]}}
    assert _lock_state_of(reports / staging) is run_dir.LockState.ACQUIRED


# ---- 开始写出 run 标识之后到达的 Ctrl-C（ADR 0035 决策 3）----

_SUBMIT_DRIVER = Path(__file__).with_name("_submit_driver.py")


@pytest.mark.parametrize("backend", [pytest.param("local", marks=pytest.mark.real_filesystem), "cloud"])
def test_ctrl_c_after_the_run_id_is_written_does_not_change_the_result(backend, tmp_path):
    """真实进程、真实信号：submit 在标准输出写出 run 标识之后立刻收到 SIGINT，结果不变，退出码 0、标准输出恰为 run 标识。提交进程是
    `_submit_driver.py`（后台进程是线程替身，回报经真实管道）：它写出第一行之后停在放行描述符上，用例读到这一行、发出 SIGINT、再放行，
    信号落在标识已经写进管道、`print` 还没有返回的那一刻。本机后端的那一次在子进程里取真实的文件系统类型（`real_filesystem`）。"""
    hold_r, hold_w = os.pipe()
    launched = datetime.now(timezone.utc)
    try:
        with running_process([sys.executable, str(_SUBMIT_DRIVER), backend, str(tmp_path), str(hold_r)],
                             pass_fds=(hold_r,), cwd=tmp_path) as proc:
            os.close(hold_r)
            proc.wait_line("stdout")   # 第一行写出、提交进程停在放行描述符上
            proc.send(signal.SIGINT)
            time.sleep(0.2)  # 让信号在放行之前送达
            os.close(hold_w)  # 放行：提交进程读到文件结束，从写出的那一步接着执行
            hold_w = None
            got = proc.wait(timeout=60)
    finally:
        if hold_w is not None:
            os.close(hold_w)
    finished = datetime.now(timezone.utc)
    reports = tmp_path / "reports"
    submitted = (f"plan: 1 job(s)  (default_engine=novaact)\n{ESTABLISHED}\n"
                 f"已提交（本机后台推进中）。查进度：gherkai status {FIXED_RUN_ID} --backend local --report-dir {reports}\n"
                 if backend == "local" else _cloud_submit_err_with_tunnel(tmp_path))
    assert got == WorkerExit(0, f"{FIXED_RUN_ID}\n", submitted)
    if backend == "local":
        from test_settle_runs import _between

        run = reports / FIXED_RUN_ID
        # 建 run 在真实子进程里取墙钟，记下的开始时刻固定不了，按要素比：落在这个进程的执行期间
        assert json_doc((run / "run_state.json").read_bytes().decode("utf-8"), end="") == {
            "run_id": FIXED_RUN_ID, "status": "pending", "started_at": _between(launched, finished), "claim_count": 0,
            "detached": True, "jobs": [{"scope_id": f"{tmp_path / 't.feature'}:2", "status": "pending", "session_id": None}]}
        fd = os.open(run, os.O_RDONLY | os.O_DIRECTORY)  # 建 run 的进程已退出、被回收：它持有的锁随之释放
        try:
            assert run_dir.try_lock(fd).state is run_dir.LockState.ACQUIRED
        finally:
            os.close(fd)


def test_ignore_interrupts_from_here_ignores_sigint_in_the_main_thread_and_does_nothing_elsewhere():
    """在主线程里把 SIGINT 的处置设为忽略；在别的线程里（测试从别的线程调用入口时）什么都不做、不抛错。"""
    errors: list = []

    def elsewhere():
        try:
            m._ignore_interrupts_from_here()
        except BaseException as e:  # noqa: BLE001 —— 交给下面断言
            errors.append(e)

    t = threading.Thread(target=elsewhere)
    t.start()
    t.join(5)
    assert errors == [] and signal.getsignal(signal.SIGINT) is signal.default_int_handler
    m._ignore_interrupts_from_here()
    assert signal.getsignal(signal.SIGINT) == signal.SIG_IGN  # 收尾的夹具恢复原处置


@pytest.mark.parametrize("backend", ["local", "cloud"])
def test_ctrl_c_that_surfaces_at_the_boundary_still_exits_130_with_nothing_written(backend, tmp_path, monkeypatch,
                                                                                   inline_children,
                                                                                   tunnel_service, advanced):
    """边界之前已经到达、在设置忽略时才抛出的中断：仍走 130 的出口，标准输出为空，说明 run 已经提交。"""
    if backend == "cloud":
        fake_s3, made, _ = _patch_cloud_handles(monkeypatch, [])
        _fix_cloud_submission(monkeypatch)
    else:
        _fix_run_id(monkeypatch)
    real_ignore = m._ignore_interrupts_from_here

    def interrupted_then_ignore():
        signal.raise_signal(signal.SIGINT)
        real_ignore()

    monkeypatch.setattr(m, "_ignore_interrupts_from_here", interrupted_then_ignore)
    argv = _local_submit_argv(tmp_path) if backend == "local" else _cloud_submit_argv(tmp_path)
    got = cli_exit([*argv, "--expose-local", ORIGIN])
    inline_children.settle()
    reports = tmp_path / "reports"
    submitted = (f"plan: 1 job(s)  (default_engine=novaact)\n{ESTABLISHED}\n"
                 f"已提交（本机后台推进中）。查进度：gherkai status {FIXED_RUN_ID} --backend local --report-dir {reports}\n"
                 if backend == "local" else _cloud_submit_err_with_tunnel(tmp_path))
    status = (f"gherkai status {FIXED_RUN_ID} --backend local --report-dir {reports}" if backend == "local"
              else f"gherkai status {FIXED_RUN_ID} --backend cloud --prefix gherkai- --region us-east-1 --report-dir reports")
    assert got == Exit(130, "", submitted + f"run {FIXED_RUN_ID} 已经提交，提交命令随后被中断。查进度：{status}\n")
    if backend == "local":
        # 推进换成了不写字的替身：后台推进进程改接输出之后一句也没有写
        assert (reports / FIXED_RUN_ID / "reconcile.log").read_bytes().decode("utf-8") == ""
    else:
        assert typed(_written_cloud_submission(made, fake_s3)) == _cloud_submission(tmp_path / "t.feature", tunneled=True)
        assert daemon_logs() == _daemon_log_watched_to_the_end()
