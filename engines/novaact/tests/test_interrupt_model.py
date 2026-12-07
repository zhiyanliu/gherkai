"""flag-only 中断模型单测（ADR 0024 终止契约）。

锁两条曾致命的中断反模式的修复（见 ADR 0024 被拒方案）：建连早期 SIGTERM 误报 engine_error；signal handler raise 撞 playwright greenlet 切换区致死循环卡死。

与 test_run_step.py 同风格：纯逻辑、注 fake nova、不连 AWS、零费用、不真起子进程。
覆盖 flag-only 改造引入的新行为，防回归到会撞 greenlet 卡死的 raise 模型：
- handler 只置 _stop 标志、绝不 raise（根因：handler raise 撞 playwright greenlet 切换区致死循环卡死，见 ADR 0024 被拒方案）。
- SIGTERM/SIGINT 共用同一 flag-only handler（Ctrl-C 也协作式停）。
- act/act_get 传 timeout=ACT_TIMEOUT_S（act 有界返回，让标志位有限时间被检测）。
- scenario 循环 / 投票循环收到 _stop → 协作式停（正常 break/return，不 raise 穿透）。
- 退避用 _stop.wait（可被 set 唤醒），而非 time.sleep。
"""
import signal
import sys
import time
from pathlib import Path

import pytest

from gherkai_worker_novaact import run_scope as rs

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "cli" / "tests"))
from _exits import Exit, main_exit, outcome, typed  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_stop():
    """每个用例前后清 _stop（模块级单例，避免用例间串扰）。"""
    rs._stop.clear()
    yield
    rs._stop.clear()


class _FakeSink:
    """假 EventSink（ADR 0024 I/O 边缘可注入接口）：emit 收集事件、list-like 供断言——作 sink 参数注入。"""
    def __init__(self):
        self._evts = []
    def emit(self, obj):
        self._evts.append(obj)
    def __iter__(self):
        return iter(self._evts)
    def __getitem__(self, i):
        return self._evts[i]
    def __len__(self):
        return len(self._evts)


@pytest.fixture
def captured():
    """假 sink：收集 _run_step/_run_scenario 经 sink.emit 吐的事件供断言（作 sink 参数注入）。"""
    return _FakeSink()


def _step(keyword, text, index=0):
    return {"index": index, "keyword": keyword, "text": text}


def _started(index=0):
    """`_run_step` 为 scenario sc:0 的第 index 步发出的 step_started。"""
    return {"type": "step_started", "scenarioId": "sc:0", "stepIndex": index}


def _passed(index=0):
    """AI 动作那一步（When）通过时发出的 step_done：替身的结果不带耗时，没有 cost。"""
    return {"type": "step_done", "scenarioId": "sc:0", "stepIndex": index, "status": "passed"}


class _Meta:
    def __init__(self):
        self.time_worked_s = None
        self.trajectory_file_path = None


class _FakeResult:
    def __init__(self, value=True):
        self.matches_schema = True
        self.parsed_response = value
        self.metadata = _Meta()


class _RecordNova:
    """记录 act/act_get 收到的 timeout；act_get 按布尔序列回。"""
    def __init__(self, bool_seq=(True,)):
        self._seq = list(bool_seq)
        self._i = 0
        self.act_timeouts = []
        self.act_get_timeouts = []
        self.act_get_calls = 0

    def go_to_url(self, url):
        pass

    def act(self, instr, timeout=None):
        self.act_timeouts.append(timeout)
        return _FakeResult(True)

    def act_get(self, instr, schema, timeout=None):
        self.act_get_calls += 1
        self.act_get_timeouts.append(timeout)
        v = self._seq[self._i] if self._i < len(self._seq) else True
        self._i += 1
        return _FakeResult(v)


# ---- handler flag-only：只置标志、绝不 raise（根治 handler raise 撞 greenlet 切换区致死循环卡死，见 ADR 0024 被拒方案）----
def test_signal_handler_only_sets_flag_never_raises():
    # 直接调**真** handler rs._on_signal（模块级函数、可 import 调，非闭包）：验它只置 _stop、绝不 raise
    # （raise 会撞 playwright greenlet 切换区致死循环卡死，见 ADR 0024 被拒方案）。signal handler 签名 (signum, frame)。
    assert not rs._stop.is_set()
    rs._on_signal(signal.SIGTERM, None)  # 真调 handler，不抛
    assert rs._stop.is_set()             # handler 置了标志


def test_sigterm_and_sigint_both_installed_as_flag_only(monkeypatch):
    # main() 应给 SIGTERM + SIGINT 都装 flag-only handler（Ctrl-C 原走默认 KeyboardInterrupt 同样撞 greenlet）。
    # 拦截 signal.signal 记录注册的 (signum, handler)，执行到装 handler 那步即可（不真建连）。
    installed = {}
    monkeypatch.setattr(rs.signal, "signal", lambda s, h: installed.__setitem__(s, h))
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)  # main() 会装 fatal 出口，测试结束还原
    # 让 main 在装完 handler 后、建会话之前停下：stdin 给的 job 缺 schemaVersion，main 在建会话前的自检处拒绝、以 0 返回，
    # 标准输出恰是那一条 scope_done，标准错误恰是一行诊断
    told = "交给这个 worker 的 job 没有记下 worker 协议版本，这个 worker 是 2，没有执行这个 job。"
    got = main_exit(rs.main, [], stdin=b'{"scope":{"id":"x"},"scenarios":[]}\n')
    # 装上的恰是这两个信号，共用同一个 flag-only handler
    assert (got, installed) == (
        Exit(0, f'{{"type": "scope_done", "scopeId": "x", "status": "error", "errorType": "precheck_failed", "message": "{told}"}}\n',
             f"worker: precheck failed — {told}\n"),
        {signal.SIGTERM: rs._on_signal, signal.SIGINT: rs._on_signal})
    # 调用它只置标志、不抛
    installed[signal.SIGTERM](signal.SIGTERM, None)
    assert rs._stop.is_set()
    installed[signal.SIGINT](signal.SIGINT, None)  # 再调不抛


# ---- act 有界返回：worker 给每个 act/act_get 传 timeout=ACT_TIMEOUT_S ----
# act 上界在模块导入时取自 NOVA_ACT_TIMEOUT_S，测试进程导入它时宿主设的值照样生效；这两条用例把它定成 7 秒，期望不随宿主而变。
# 缺省的 120 秒由 test_capabilities.py 的子进程用例经 min_grace_s 守着
def test_act_called_with_timeout(captured, monkeypatch):
    monkeypatch.setattr(rs, "ACT_TIMEOUT_S", 7)
    nova = _RecordNova()
    got = outcome(rs._run_step, nova, "sc:0", _step("When", '"做事"'), 1, captured)
    # 动作 act 传的 timeout 是 act 上界 7 秒；这一步照常通过
    assert typed((got, nova.act_timeouts, list(captured))) == ("passed", [7], [_started(), _passed()])


def test_act_get_called_with_timeout(captured, monkeypatch):
    monkeypatch.setattr(rs, "ACT_TIMEOUT_S", 7)
    nova = _RecordNova(bool_seq=[True, True, True])
    got = outcome(rs._run_step, nova, "sc:0", _step("Then", '"对吗"'), 3, captured)  # 3 票
    # 每票都传 timeout（act 上界 7 秒）；三票都是「是」，判为通过
    assert typed((got, nova.act_get_timeouts, list(captured))) == ("passed", [7, 7, 7], [
        _started(), {"type": "step_done", "scenarioId": "sc:0", "stepIndex": 0, "status": "passed", "votes": {"yes": 3, "total": 3}}])


# ---- 投票循环 _stop 检查：中途收到停止信号 → 不再投后续票、且不 emit 误导性 step_done ----
def test_vote_loop_stops_before_any_vote(captured):
    nova = _RecordNova(bool_seq=[True, True, True])
    rs._stop.set()  # 进 _run_step 前已置位 → 投票循环第一轮顶部即 break
    r = rs._run_step(nova, "sc:0", _step("Then", '"对吗"'), 3, captured)
    # 返回 aborted（非 passed/failed）；一票都没投（停止信号在循环顶生效）；
    # 关键：**不 emit 任何 step_done**，只有开头那条 step_started——否则会把「从未执行的断言」误标成 failed(0/3)、污染 RunReport
    assert typed((r, nova.act_get_calls, list(captured))) == ("aborted", 0, [_started()])


def test_vote_loop_stops_midway_no_bogus_verdict(captured):
    # votes_n=3、投了 1 票(True)后置位 → 若旧逻辑会用 votes=[True]/分母3 算出 failed(1/3) 并 emit——那是把
    # 外部中止伪装成断言失败（核心 failure_scenario）。修复后应：不 emit step_done、返回 aborted。
    nova = _RecordNova(bool_seq=[True, True, True])

    orig_act_get = nova.act_get
    def _act_get_then_stop(instr, schema, timeout=None):
        r = orig_act_get(instr, schema, timeout=timeout)
        rs._stop.set()  # 第一票投完就置位 → 第二轮循环顶 break，votes=[True] 不完整
        return r
    nova.act_get = _act_get_then_stop

    r = rs._run_step(nova, "sc:0", _step("Then", '"对吗"'), 3, captured)
    # 不是 failed——中止非断言判定；只投了 1 票（第二轮顶部 _stop break）；不 emit bogus 的 assertion_failed(1/3)
    assert typed((r, nova.act_get_calls, list(captured))) == ("aborted", 1, [_started()])


def test_vote_loop_full_votes_then_stop_still_emits(captured):
    # 判据是「票不完整」而非「此刻 _stop」（ADR 0024：安全点丢弃未完成单元的判定，但不丢弃已成的执行事实）：
    # votes_n=1（默认）时最常见的形态就是停止信号落在唯一那次 act_get 期间、而 act 已带回判定——verdict 与
    # 已真实发生的 time_worked_s（计费量）都是执行事实，须照常 emit（对称 When/Given 分支），交上层安全点退出。
    # 护栏防回归成「标志位一置就丢弃投满票的判定」：那会让该 step 的 verdict 与时长一起静默消失、run 级合计低报。
    nova = _RecordNova(bool_seq=[True])

    orig_act_get = nova.act_get
    def _act_get_then_stop(instr, schema, timeout=None):
        r = orig_act_get(instr, schema, timeout=timeout)
        r.metadata.time_worked_s = 3.5  # 这段时长已真实计费，不该随中止蒸发
        rs._stop.set()                  # 停止信号落在唯一那票的 act 期间（act 正常返回带回判定）
        return r
    nova.act_get = _act_get_then_stop

    r = rs._run_step(nova, "sc:0", _step("Then", '"对吗"'), 1, captured)
    # 不是 aborted——票已投满，判定是执行事实；step_done 照发，真金白银的时长随事件报出
    assert typed((r, list(captured))) == ("passed", [
        _started(), {"type": "step_done", "scenarioId": "sc:0", "stepIndex": 0, "status": "passed", "votes": {"yes": 1, "total": 1},
                     "cost": {"time_worked_s": 3.5}}])


# ---- scenario 循环 _stop 检查：正常 break、不发 step_skipped（区别于 error 短路）----
def test_run_scenario_stops_on_flag_no_step_skipped(captured):
    nova = _RecordNova()
    rs._stop.set()  # 置位 → scenario 循环第一 step 前即 break
    steps = [_step("When", '"a"', 0), _step("When", '"b"', 1)]
    # 一步没执行、没调 act；停止不发 step_skipped（那是 error 短路语义），一条事件也不发
    got = rs._run_scenario(nova, "sc:0", steps, 1, captured)
    assert typed((got, nova.act_timeouts, list(captured))) == (([], False), [], [])


def test_run_scenario_stops_midway(captured):
    # 执行了第一步后置位 → 第二步前 break
    nova = _RecordNova()
    steps = [_step("When", '"a"', 0), _step("When", '"b"', 1)]

    orig = rs._run_step
    calls = []

    def _wrap(n, sid, st, v, sink, **kw):  # **kw 透传（_run_step 的关键字参数与本测试无关，别随其增减而红）
        calls.append(st["index"])
        r = orig(n, sid, st, v, sink, **kw)
        rs._stop.set()  # 第一步执行完就置位
        return r

    import unittest.mock as m
    with m.patch.object(rs, "_run_step", _wrap):
        got = rs._run_scenario(nova, "sc:0", steps, 1, captured)
    # 只执行了第一步，第二步被 _stop break 掉：部分 statuses、未完整执行；事件只有第一步的两条，没有 step_skipped
    assert typed((got, calls, list(captured))) == ((["passed"], False), [0], [_started(0), _passed(0)])


def test_run_scenario_stop_during_last_step_still_counts_as_completed(captured):
    # 停止信号落在最后一个 step 的 act 期间：act 照常返回、step_done 照常发出，scenario 已完整执行（ADR 0024 判据是单元完成度）
    nova = _RecordNova()
    steps = [_step("When", '"a"', 0), _step("When", '"b"', 1)]
    orig = rs._run_step

    def _wrap(n, sid, st, v, sink, **kw):
        r = orig(n, sid, st, v, sink, **kw)
        if st["index"] == 1:
            rs._stop.set()  # 最后一步执行完才置位
        return r

    import unittest.mock as m
    with m.patch.object(rs, "_run_step", _wrap):
        got = rs._run_scenario(nova, "sc:0", steps, 1, captured)
    assert typed((got, list(captured))) == ((["passed", "passed"], True), [_started(0), _passed(0), _started(1), _passed(1)])


# ---- scenario_done 出口 + 中止护栏：判据是单元完成度——未完成不 emit（不把没执行完的 scenario 标成假 passed），已完成照发 ----
def test_scenario_done_emitted_when_not_stopped(captured):
    # 正常完成（_stop 未置）：emit scenario_done、带聚合判定；返 False（继续执行后续 scenario）。
    aborted = rs._emit_scenario_done_unless_stopped(captured, "sc:0", ["passed", "passed"], True)
    assert typed((aborted, list(captured))) == (False, [{"type": "scenario_done", "scenarioId": "sc:0", "status": "passed"}])


def test_scenario_done_suppressed_when_stopped(captured):
    # 中途中止（_stop 置位，statuses 只含中止前的部分 step、未完成）：**不 emit** scenario_done（否则 _aggregate(["passed"])
    # 会把没执行完的 scenario 标成确定 passed，假阳性），返 True 让 _run_session 停。（ADR 0031/0024「worker 不越权标注」）
    rs._stop.set()
    aborted = rs._emit_scenario_done_unless_stopped(captured, "sc:0", ["passed"], False)
    assert typed((aborted, list(captured))) == (True, [])  # 关键：中止不留假 verdict


def test_scenario_done_suppressed_even_with_zero_statuses(captured):
    # 极端：中止发生在首 step 前（statuses=[]）→ _aggregate([])=="passed" 更是纯假阳性 → 同样不 emit。
    rs._stop.set()
    aborted = rs._emit_scenario_done_unless_stopped(captured, "sc:0", [], False)
    assert typed((aborted, list(captured))) == (True, [])


def test_scenario_done_emitted_for_a_completed_scenario_even_when_stopped(captured):
    # 停止信号落在最后一个 step 的 act 期间：statuses 完整、标志已置位。判定已是执行事实，照发 scenario_done（否则这个已完整
    # 执行的 scenario 会从 JobResult 里消失，ADR 0024 判据是单元完成度、ADR 0031 不合成在途 scenario），再返 True 停本 session。
    rs._stop.set()
    aborted = rs._emit_scenario_done_unless_stopped(captured, "sc:0", ["passed", "failed"], True)
    assert typed((aborted, list(captured))) == (True, [{"type": "scenario_done", "scenarioId": "sc:0", "status": "failed"}])


# ---- 建连退避 _backoff_interrupted：收到停止信号即唤醒返回 True（驱动 run_scope 真退避路径）----
def test_backoff_interrupted_wakes_on_stop():
    # 驱动 run_scope 的**真** _backoff_interrupted（内部 _stop.wait）——非 stdlib Event.wait 同义反复：
    # 若有人把它改回 time.sleep(backoff)，set 标志后本函数会睡满 backoff、dt 不会 <1s，本测试红。
    import threading
    rs._stop.clear()
    threading.Timer(0.05, rs._stop.set).start()
    t0 = time.monotonic()
    interrupted = rs._backoff_interrupted(0)  # attempt 0 → backoff 0.5s；被 set 唤醒应 ~0.05s 返回 True
    dt = time.monotonic() - t0
    assert interrupted is True  # 退避中收到停止信号 → True（调用方据此 break、不再重连）
    assert dt < 0.4             # 远小于 backoff(0.5s)，证明被唤醒而非睡满


def test_backoff_interrupted_times_out_without_stop():
    # 无停止信号 → 睡满 backoff、返回 False（调用方据此继续下一 attempt）。用最短 backoff（attempt 0=0.5s）。
    rs._stop.clear()
    t0 = time.monotonic()
    interrupted = rs._backoff_interrupted(0)
    dt = time.monotonic() - t0
    assert interrupted is False  # 没被唤醒 → False
    assert dt >= 0.5             # 睡满了 backoff（attempt 0 的退避是 0.5s）


# ---- 无残留：模块不再定义 _Terminated/_NetworkExhausted（防回归到 raise 模型）----
def test_raise_model_classes_removed():
    assert not hasattr(rs, "_Terminated"), "flag-only 后不应再有 _Terminated（raise 模型已废弃，见 ADR 0024 被拒方案）"
    assert not hasattr(rs, "_NetworkExhausted"), "flag-only 后不应再有 _NetworkExhausted"


def test_on_signal_does_no_io_even_if_stderr_is_locked(monkeypatch):
    """handler 里绝不做 I/O：信号落在主线程正写 stderr 的瞬间，handler 再写 stderr 会撞 BufferedWriter 的非重入锁
    （`RuntimeError: reentrant call inside <_io.BufferedWriter>`）、从 handler 抛出把主流程打崩（rc=1）——CI runner
    实际运行抓到。把 log 与 sys.stderr.write 都换成一调用就抛异常的替身：handler 仍须只置标志、记信号号、不抛。"""
    import sys

    def boom(*_a, **_k):
        raise RuntimeError("reentrant call inside <_io.BufferedWriter name='<stderr>'>")

    monkeypatch.setattr(rs, "log", boom)
    monkeypatch.setattr(sys.stderr, "write", boom)
    rs._stop.clear()
    rs._on_signal(signal.SIGTERM, None)  # 不抛
    assert rs._stop.is_set() and rs._stop_signum == signal.SIGTERM
    rs._stop.clear()


# ---- 所属进程消失视同 SIGTERM；诊断流写错误不致命（ADR 0024 终止契约）----

def test_parent_watchdog_treats_owner_exit_as_sigterm():
    """所属进程退出：记 SIGTERM、置停止标志、核验结束（之后不再核验）。"""
    rs._stop_signum = None
    seen = []

    def alive(_pid):
        seen.append(None)
        return len(seen) <= 2

    rs._watch_parent(4242, alive=alive, interval_s=0.001)
    assert rs._stop.is_set()
    assert rs._stop_signum == signal.SIGTERM
    assert len(seen) == 3  # 启动时一次、存活一次、第三次发现已退出


def test_parent_watchdog_direct_child_uses_ppid_change_during_zombie_window():
    """直接子进程：所属进程退出后尚未被回收（空信号仍报存在）也靠父进程号变化触发。"""
    rs._stop_signum = None
    ppids = iter([4242, 4242, 1, 1])
    rs._watch_parent(4242, alive=lambda _pid: True, getppid=lambda: next(ppids), interval_s=0.001)
    assert rs._stop.is_set() and rs._stop_signum == signal.SIGTERM


def test_parent_watchdog_behind_wrapper_ignores_ppid():
    """经包装进程启动（父进程不是所属进程）：父进程号不作依据，只看所属进程是否存活。"""
    rs._stop_signum = None
    seen = []

    def alive(_pid):
        seen.append(None)
        return len(seen) <= 3

    rs._watch_parent(4242, alive=alive, getppid=lambda: 9999, interval_s=0.001)
    assert rs._stop.is_set() and len(seen) == 4


def test_parent_watchdog_fires_immediately_when_owner_already_gone():
    """装上之前所属进程已退出：首次核验即触发，不等一个间隔。"""
    rs._stop_signum = None
    rs._watch_parent(4242, alive=lambda _pid: False, interval_s=60.0)
    assert rs._stop.is_set() and rs._stop_signum == signal.SIGTERM


def test_parent_watchdog_stops_polling_once_stop_is_set():
    """停止标志已置位（信号先到）：首次核验后线程结束、不改信号号。"""
    rs._stop_signum = signal.SIGINT
    rs._stop.set()
    polls = []
    rs._watch_parent(4242, alive=lambda _pid: polls.append(None) or True, interval_s=0.001)
    assert polls == [None]  # 只核验了启动时那一次
    assert rs._stop_signum == signal.SIGINT


def test_parent_watchdog_not_started_without_owner_pid(monkeypatch):
    """未传入所属进程号（容器主进程）或取值非法：不起核验线程。"""
    import threading
    for raw in (None, "", "abc", "0"):
        if raw is None:
            monkeypatch.delenv(rs.PARENT_PID_ENV, raising=False)
        else:
            monkeypatch.setenv(rs.PARENT_PID_ENV, raw)
        rs._start_parent_watchdog()
    assert "parent-watchdog" not in {t.name for t in threading.enumerate()}


def test_parent_watchdog_started_as_daemon_when_owner_given(monkeypatch):
    """传入所属进程号（本进程自身，必存活）：核验线程是守护线程，停止标志置位后自行结束。"""
    import os as _os
    import threading
    monkeypatch.setenv(rs.PARENT_PID_ENV, str(_os.getpid()))
    monkeypatch.setattr(rs, "PARENT_POLL_S", 0.01)
    rs._start_parent_watchdog()
    t = next(t for t in threading.enumerate() if t.name == "parent-watchdog")
    assert t.daemon
    rs._stop.set()
    t.join(timeout=2.0)
    assert not t.is_alive()


def test_pid_alive_distinguishes_live_and_exited_process():
    import os as _os
    import subprocess
    assert rs._pid_alive(_os.getpid())
    p = subprocess.Popen([rs.sys.executable, "-c", "0"])
    p.wait()
    assert not rs._pid_alive(p.pid)  # 已回收：ProcessLookupError


def test_log_swallows_broken_pipe(monkeypatch):
    """诊断流写失败（所属进程死亡后管道断开）只丢弃这一行、不抛：否则会把正在释放会话的收尾打断。"""
    class _Broken:
        def write(self, _s):
            raise BrokenPipeError(32, "Broken pipe")

        def flush(self):
            pass

    monkeypatch.setattr(rs.sys, "stderr", _Broken())
    rs.log("worker: 诊断")  # 不抛即通过
