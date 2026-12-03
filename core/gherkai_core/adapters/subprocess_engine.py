"""子进程 Engine adapter（ADR 0026 机制层）：spawn 一个讲 ADR 0024 协议的 worker 子进程。

这是 core 与「进程世界」的 seam——「怎么起 worker、怎么停」的进程/信号知识藏在这里，
schedule 只下逻辑指令（run_scope / handle.stop），对信号/进程无知（ADR 0026）。

形态（三通道分离，ADR 0024）：
- 起 worker：spawn cmd 子进程；把 job JSON 写 stdin、关 stdin；事件走**专用 fd**（自建管道，fd 号经环境变量
  `EVENTS_FD` 告知 worker）→ 逐行经 line_to_event 解码、解析 → Event 迭代器。
- 停 worker：SIGTERM → 等 grace_period → 未退则 SIGKILL（ADR 0024 终止契约的机制实现）。
- worker stdout（引擎 SDK 的进度噪声，不解析）+ stderr（worker 自己的诊断）都实时透传为日志。

引擎无关：cmd 决定起哪个 worker（Nova Act 的 python worker / Midscene 的 node worker）。
同一个 adapter 类，靠不同 cmd 服务不同引擎——符合「两 adapter 形状一致」（ADR 0024）。
"""
from __future__ import annotations

import signal
import subprocess
import os
import sys
import threading
import time
from typing import Callable, Iterator

from gherkai_core.errors import EventLineUnparseable, EventRecordWriteFailed
from gherkai_core.model import Event, Job
from gherkai_core.termcolor import use_color
from gherkai_core.redact import redact_secrets
from gherkai_core.wire import decode_event_line, event_from_line, job_to_line, raise_for_worker_exit


class SubprocessWorkerHandle:
    """一个正在运行的 worker 子进程的句柄。stop() 翻成 SIGTERM→宽限→SIGKILL（ADR 0026 机制层），信号都发给 worker 的进程组。"""

    def __init__(self, proc: subprocess.Popen, pumps: tuple = ()) -> None:
        self._proc = proc
        self._pumps = pumps  # 透传 worker stdout/stderr 的两条 daemon 线程：stop 后有界 join，让日志尾部落完（ADR 0041 决策二）

    def returncode(self) -> int | None:
        """worker 进程的退出码，仍在运行为 None（poll，不等待）。同步 run 的事件记录器据此写退出记录（ADR 0042 决策七）。"""
        return self._proc.poll()

    def _signal_group(self, sig: int) -> None:
        # worker 以自己为组长另开进程组启动（见 run_scope 的 process_group=0），信号发给整组：定位链里 uvx / npx 这类包装进程是组长、
        # 真正的 worker 是孙进程，只发给组长时 SIGTERM 要靠包装进程转发、SIGKILL 则会留下仍持有事件管道的孙进程（schedule 只能等到
        # 排空上界）。整组已不存在时忽略。
        try:
            os.killpg(self._proc.pid, sig)
        except ProcessLookupError:
            pass
        except PermissionError:
            # 权限策略拒绝向进程组发送信号时，若组长仍存活则尝试单独向它发送；该回退不能保证其余组成员停止。
            if self._proc.poll() is None:
                try:
                    self._proc.send_signal(sig)
                except ProcessLookupError:
                    pass

    def _group_alive(self) -> bool:
        """进程组里是否还有成员。先回收已退出的组长（僵尸组长仍算成员）；无法确认时按仍在处理，到期照常强杀。"""
        self._proc.poll()
        try:
            os.killpg(self._proc.pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    # 整组 SIGKILL 发出之后等组长被回收的上限：SIGKILL 不能被拦下，组长随即结束，通常几毫秒之内就能回收；到点仍没有结束的
    # （如卡在不可中断的系统调用里）不再等，留给事件流读端在流结束处的 wait。
    _KILL_REAP_WAIT_S = 2.0

    def _reap_after_kill(self) -> None:
        """整组 SIGKILL 发出之后回收组长，有界等待。强杀之后的回收放在这里，不指望别处顺带做：事件流读端只在流正常结束处
        回收，读端自己出错（事件行解析不了、事件写不进）时不回收；没有被回收的组长是僵尸进程，一直留到本进程退出。各平台对只剩僵尸
        的进程组再发信号的结果也不同（Linux 上成功，macOS 上报权限错误、由 `_signal_group` 的后备分支回收），回收放在这一处，
        两个平台才是同一种行为。组长此前已退出时立即返回；与读端线程里的 wait 同时进行是安全的（Popen 内部有锁）。"""
        try:
            self._proc.wait(self._KILL_REAP_WAIT_S)
        except subprocess.TimeoutExpired:
            pass

    def stop(self, grace_period_s: float) -> None:
        if grace_period_s <= 0:
            # 使用方再次中断（ADR 0024 终止契约）：不等宽限、整组立即 SIGKILL。组长可能已因上一次 SIGTERM 退出而孙进程仍在，
            # 所以不以组长是否退出为条件。
            self._signal_group(signal.SIGKILL)
            self._reap_after_kill()
            _join_pumps(self._pumps, 0.5)
            return
        # SIGTERM —— worker 侧**协作式**响应（ADR 0024 终止契约）：Nova 的 handler 只置停止标志（flag-only、绝不
        # raise），主流程在 act 边界安全点正常退 with 释放 AgentCore 会话；Midscene 的 handler 执行显式 cleanup 序列
        # （会话释放优先）后 process.exit。两侧都不靠异常穿透解栈（raise 模型是 ADR 0024 被拒方案）。
        # 等的是**整组**消失而不是组长退出：包装进程先退出时孙进程可能仍在（无视 SIGTERM 的更是只有到期 SIGKILL 才能结束）。
        self._signal_group(signal.SIGTERM)
        deadline = time.monotonic() + grace_period_s
        while self._group_alive():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._signal_group(signal.SIGKILL)  # SIGKILL 兜底（会话清理可能落空，已知代价，ADR 0026）
                self._reap_after_kill()
                break
            time.sleep(min(remaining, 0.05))
        # 进程已退 → 管道写端关、pump 读到 EOF 即结束；有界 join 让最后几行（多半是失败原因）先落到 sink，再由调用方关句柄。
        # 必须带超时：另开了进程组的进程可能仍持有 stdout 写端。
        _join_pumps(self._pumps, 0.5)

    def wait(self, timeout: float | None = None) -> int:
        """阻塞等 worker 退出、返回 returncode（ADR 0034：local 无状态批量运行的退出观察者用）。

        per-run 进程的 SubprocessLauncher 消费完 fd3 事件流后调此拿 exitcode 写 task_exited——扮演
        「平台侧退出观察者」（cloud 对位是 ECS STOPPED 事件 payload 的 exitCode）。同步 run 的事件迭代路径不用（那条走
        schedule 迭代事件流、_read_events 内部 proc.wait）；同步 run 的事件记录器在 stop 之后带 timeout 调它取退出码
        （ADR 0042 决策七）：stop 发出 SIGKILL 之后只有界等组长被回收（`_reap_after_kill`），到点时 poll 仍可能看不到码。timeout 到期抛
        subprocess.TimeoutExpired。SIGKILL 硬杀 → 负码（Python subprocess 约定）。
        """
        return self._proc.wait(timeout)


class SubprocessEngine:
    """Engine port 的子进程实现。cmd 是启 worker 的命令行（如 ['uv','run','python','run_scope.py']）。"""

    def __init__(self, cmd: list[str], cwd: str | None = None, env: dict | None = None,
                 log_sink=None) -> None:
        self._cmd = cmd
        self._cwd = cwd
        self._env = env
        # worker stdout/stderr 透传的落点（ADR 0041 决策二）：None → 本进程 stderr（人看流水，默认）；
        # 文件句柄 → 写它（`run --quiet` 落 worker.log，agent 的上下文不被 SDK 噪声灌满）。只转发、不解析。
        self._log_sink = log_sink

    @property
    def cmd(self) -> list[str]:
        """启 worker 的命令行（只读自省口，不在 Engine port 契约内）。生产路径不经此——CLI 的 list-engines / doctor 走 compose.resolve_worker_cmd 的定位链；现由组合根装配的单测断言接线用。"""
        return list(self._cmd)

    def run_scope(
        self, job: Job, raw_sink: "Callable[[str], None] | None" = None
    ) -> tuple[SubprocessWorkerHandle, Iterator[Event]]:
        # 三通道分离（fd3）：
        #   fd3   ：纯 ADR 0024 事件（adapter 读这个）—— 自建管道，写端映射到子进程 fd3
        #   stdout：引擎 SDK 的进度噪声（adapter 当日志透传，不解析）
        #   stderr：worker 自己的诊断/错误（独立，不被 SDK 噪声淹）
        events_r, events_w = os.pipe()
        # pass_fds 只保证写端被子进程继承，但 fd 号不变（不会重映射成 3）。
        # 故把实际 fd 号通过环境变量 EVENTS_FD 告诉 worker，worker 据此打开事件通道——
        # 比硬编码 fd3 更稳、可移植（worker 不假设具体号）。
        child_env = dict(self._env if self._env is not None else os.environ)
        child_env["EVENTS_FD"] = str(events_w)
        # 所属进程号（ADR 0024 终止契约「父进程消失」条）：worker 据此核验本进程是否仍存活，所属进程不存在时按收到 SIGTERM 收尾。显式传进程号
        # 而不让 worker 看父进程号：包装进程（uvx / npx）在中间时 worker 的父进程不是本进程，本进程先于 worker 装上核验就退出时
        # 父进程号也早已变过。
        child_env["GHERKAI_PARENT_PID"] = str(os.getpid())
        try:
            proc = subprocess.Popen(
                self._cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=self._cwd,
                env=child_env,
                text=True,
                encoding="utf-8",
                # stdout / stderr 只转发、不解析，坏字节替换成 U+FFFD 无害；按严格解码时日志里一个非 UTF-8 字节就让转发线程
                # 抛错退出，这条管道从此没人读，worker 写满管道缓冲后卡在写上、事件流随之停住。
                # fd3 事件通道另行严格解码（见 line_to_event）。
                errors="replace",
                bufsize=1,  # 行缓冲：worker 每吐一行即可读到（流式，ADR 0024）
                pass_fds=(events_w,),  # 让子进程继承写端
                # worker 自成一个进程组（ADR 0024 终止契约「使用方中断」条）：终端的 Ctrl-C 只送到前台进程组，于是只有 CLI 收到，
                # 由 schedule 先落定停止决定再经 stop() 发 SIGTERM；同组时 worker 会同时收到 SIGINT、自行收尾，若它先于 schedule 的
                # 停止决定退出，这个 job 会被判 error 而不是 aborted。CLI 死亡后的孤儿由 worker 自己的父进程核对收尾。
                process_group=0,
            )
        except BaseException:
            # 起 worker 失败（cmd 不存在 / cwd 无效 / 其他 OSError）：管道两端是**裸 fd、没有 GC 兜底**，不显式
            # 关就永久泄漏。调用方（schedule）把「起 worker 失败」吞成本 job 的 error 后继续执行下一个 job，故
            # worker 命令配错这类「每个 job 都必然失败」的场景会按 job 数累积泄漏 → 撞进程 fd 上限。
            os.close(events_r)
            os.close(events_w)
            raise
        os.close(events_w)  # 父进程不写，关掉写端（否则读端永不 EOF）
        # stdout（SDK 噪声）+ stderr（worker 诊断）都实时透传为日志，单独线程读，避免管道满阻塞 worker。
        # 带 scope_id 前缀，多 worker 并发时区分谁在说话（与领域模型对齐、可追溯）。
        # **先起 pump、再写 stdin**：job JSON 可能很大（DataTable/DocString），写 stdin 会在管道满时阻塞；此刻 worker 若已在往
        # stdout/stderr 吐（SDK import 噪声）而无人读，父卡 stdin.write、子卡 stdout.write ——互锁。线程是 daemon、EOF 自然退出，
        # 下面 stdin 失败分支 kill/wait 后它们随管道关闭结束。
        color = _scope_color(job.scope_id)  # 按 job 启动顺序取色，两条流同色（见 _ANSI_COLORS 的注释）
        pumps = (threading.Thread(target=_pump_log, args=(proc.stdout, job.scope_id, "out", self._log_sink, color), daemon=True),
                 threading.Thread(target=_pump_log, args=(proc.stderr, job.scope_id, "err", self._log_sink, color), daemon=True))
        for t in pumps:
            t.start()
        try:
            assert proc.stdin is not None
            proc.stdin.write(job_to_line(job) + "\n")
            proc.stdin.flush()
            proc.stdin.close()
        except BaseException:
            # worker 起来即崩（stdin 写入抛 BrokenPipeError）：events_r 同样是裸 fd、子进程也需 reap——
            # 与上面 Popen 失败支同一「每个 job 都必然失败 → 按 job 数累积泄漏」形态，同样显式收。
            os.close(events_r)
            proc.kill()
            proc.wait()
            raise

        handle = SubprocessWorkerHandle(proc, pumps=pumps)
        return handle, _read_events(proc, events_r, raw_sink, pumps=pumps, scope_id=job.scope_id)


def _join_pumps(pumps, timeout_s: float) -> None:
    """有界等 worker 日志 pump 线程结束（进程退了它们读到 EOF 就完）。超时不等——孙进程可能仍持写端。"""
    for t in pumps:
        t.join(timeout_s)


def line_to_event(raw: bytes, raw_sink: "Callable[[str], None] | None", *, scope_id: str) -> Event:
    """事件通道上读到的一行（含行尾的换行符）按「解析、落库」的次序处理，返回解析得出的事件（ADR 0042 决策七第 1 条）。

    先经 `wire.decode_event_line` 严格解码，去掉行尾的那个换行符（传输的分行），其余文本原样交给 `wire.event_from_line`；哪些空白
    可以出现在 JSON 两侧由解析一处决定，空行与只有空白的行解析不出，与别的坏行同一种处理。解析不出即抛 `EventLineUnparseable`：
    worker 违约时原错误是 `EventProtocolViolation`；解析代码自身出错时原错误是那个异常，同样包成这一类型，前台的调度循环与后台推进
    进程的启动器只认 `EventStreamFailed` 才停 worker，两种执行方式因此得出同一结果。解析得出之后，raw_sink 非 None 时以这一行的
    原始文本调它一次，它抛错即抛 `EventRecordWriteFailed`。逐行的处理只有这一份：`_read_events` 对每一行调它，要照前台读端的同一
    次序处理事件行而不起子进程的调用方（如测试里的引擎替身）同样调它。
    """
    try:
        line = decode_event_line(raw).removesuffix("\n")
        event = event_from_line(line)
    except Exception as e:  # worker 违约与解析代码自身的缺陷都按这一行解析不出处理
        raise EventLineUnparseable(scope_id, e) from e
    if raw_sink is not None:
        try:
            raw_sink(line)  # 旁路落原始行（detached 的 launcher 与同步 run 的记录器），解析得出之后
        except Exception as e:
            raise EventRecordWriteFailed(scope_id, e) from e
    return event


def _read_events(
    proc: subprocess.Popen, events_r: int, raw_sink: "Callable[[str], None] | None" = None, pumps: tuple = (), *,
    scope_id: str,
) -> Iterator[Event]:
    """逐行读 fd3（纯 ADR 0024 事件）→ Event。worker 以非零退出码（含被信号强杀的负码）结束时抛错（终结函数按退出码判）。

    纯阻塞行读、纯 `Iterator[Event]`——**不掺心跳**。worker 静默卡死时本迭代器会阻塞在读上，由
    schedule 层的 `_heartbeat_wrap`（后台线程 + queue 超时）兜底唤醒并查超时（ADR 0026/0028）。
    心跳是「schedule 对任何慢/静默流的通用兜底」，不渗进端口契约，也不要每个 adapter 各写一遍。

    每一行按「解析、落库、交出」的次序处理（ADR 0042 决策七第 1 条），逐行的处理见 `line_to_event`：解析不出即抛
    `EventLineUnparseable`，raw_sink 抛错即抛 `EventRecordWriteFailed`，落库之后才把这一条交给调用方。raw_sink（可选，ADR 0034
    无状态批量运行；ADR 0042 决策七起同步 run 也用）收到的是这一行的**原始 JSON 文本**——无状态运行的 SubprocessLauncher 与同步
    run 的 EventRecordingEngine 都经它把原始行落 SqliteEventLog（存原样、读回复用 event_from_line，零新序列化、不破 wire 单向契约）。
    不传 raw_sink（None，如 --no-report）时只是不落库。先解析后落库，事件库里经这条路写入的就都是解析得出的行：本机「事件流被截断过」
    这一事实只记在退出记录的「事件流截断」一项里，坏行再进库就多出第二个事实源（ADR 0042 决策七第 1 条）。
    两种异常（共同的基类 `EventStreamFailed`，带 `scope_id` 与原错误）都让事件流到此为止：出异常的那一行不进库、不交给调用方，之后的
    行不再读。两个调用方都据这个类型停掉 worker，判定跟随这个 job 的首次停止决定；截断一项由前台的记录器与后台推进进程的启动器各自
    记下（ADR 0034 机制二「事件流截断」小节）：后台推进进程的判定由事件库投影得出，没有进库的那一行与之后的事件在判定里缺席，前台因此
    同样不采用它们，两种执行方式对同一种情形给出同一个判定。worker 此时还活着，停止与回收由调用方负责；读端随异常关闭，worker 之后写
    事件会碰上已断开的管道。

    按字节读、逐行解码：一行里的非 UTF-8 字节只让这一行解析不出，之前已到达的行照常处理（按文本读时解码以缓冲块为单位，同一块里
    排在坏字节之前的行会随之丢失）。行以换行符分隔（ADR 0024 一行一个 JSON）。
    """
    reader_failed = False
    try:
        with os.fdopen(events_r, "rb") as events:
            for raw in events:
                yield line_to_event(raw, raw_sink, scope_id=scope_id)
    except GeneratorExit:
        raise
    except BaseException:
        reader_failed = True
        raise
    finally:
        # 自然 EOF 与被放弃（GeneratorExit，schedule 主动停后不再 next）两条路都有界等 pump 落完日志尾部，
        # 再轮到调用方关 sink 句柄（ADR 0041 决策二）；stop() 路径另有一次 join。两处都在，无论哪条路径先到，
        # sink 句柄都在有界等待 pump 之后才关。读端自己出错（事件写不进、事件行解析失败）时不等：worker 还活着，pump 要等它退出
        # 才读到文件结束，在这里等只会把停止推迟到等待到点；调用方随后停它，stop() 里那次有界等待照常落完日志尾部。
        if not reader_failed:
            _join_pumps(pumps, 2.0)
    # fd3 耗尽表示 worker 关了事件通道。等它真正退出，拿 returncode。
    proc.wait()
    rc = proc.returncode
    if rc is not None and rc != 0:
        # fd3 自然 EOF 后拿退出码：0 表示正常；正非零表示 worker 自行异常退出（崩溃 / 会话清理失败的 1 /
        # Nova worker 加载使用方 steps 失败的 2 / 网络故障的 80）；
        # 负码表示被信号强杀（SIGKILL 为 -9：grace 超时后 stop() 的兜底，或外部 kill -9）——进程非干净终止本身即终态
        # 信号（ADR 0034 机制二），一律翻成异常让 schedule 的终结函数按「退出码非零」判。schedule 停止后仍有界消费到 EOF
        # （ADR 0034 机制二「停止后继续有界消费」），故主动停的退出码也经此；两个引擎 worker 收 SIGTERM 后以正码退出
        # （ADR 0051 决策 5 退出码条），负码只来自 SIGKILL。
        # 码→异常的翻译在 wire（协议级、单一事实源，ADR 0028「关键不变量:退出码携带 network 信号」节「退出码 → 异常」条）。
        raise_for_worker_exit(rc, code_label="returncode")


# worker 行前缀的 ANSI 前景色调色板：颜色只标**来源 scope**，与 out/err、与严重程度无关（ADR 0047）。
# 8 色为 33-36（黄/品/蓝/青）与 93-96（各自亮版）。两组有意排除：
#   - 31/91（红）与 32/92（绿）——ADR 0047 起判定汇总里红表示失败、绿表示通过，日志前缀再用红绿会被读成判定；
#   - 37/39/97（白/默认/亮白）——默认前景色保留给 cli main/core 自己的输出（`[core <scope>:event]` 进度、plan:/run_id=
#     等，见 cli/gherkai_cli/console.py 的 progress），core 行与 worker 行的颜色域物理不相交、并发时一眼能分辨。
# 颜色按 job **启动顺序**依次分配（`_scope_color`）：同一次运行内前 8 个 scope 互不撞色，同一 plan 下颜色稳定；曾按
# scope_id 的 Python 哈希取模，4 个 scope 约四成的运行会撞色、且哈希按进程随机化导致每次运行颜色不同。
_ANSI_COLORS = (33, 35, 34, 36, 93, 95, 94, 96)
_scope_colors: dict[str, int] = {}
_scope_colors_lock = threading.Lock()


def _scope_color(scope_id: str) -> int:
    """scope 的前缀色：首次出现时按出现顺序取下一色，之后恒同色（进程内注册表，一次 run 一个进程）。"""
    with _scope_colors_lock:
        if scope_id not in _scope_colors:
            _scope_colors[scope_id] = _ANSI_COLORS[len(_scope_colors) % len(_ANSI_COLORS)]
        return _scope_colors[scope_id]


def _reset_scope_colors() -> None:
    """测试用：清空进程内的颜色注册表。"""
    with _scope_colors_lock:
        _scope_colors.clear()


def _pump_log(stream, scope_id: str, tag: str, sink=None, color: int | None = None) -> None:
    """把 worker 的 stdout（SDK 噪声，tag=out）/ stderr（诊断，tag=err）实时透传为本进程日志。

    带 [worker <scope_id>:<tag>] 前缀，多 worker 并发时区分来源。sink=None 写本进程 stderr，是否上色按统一策略
    （`termcolor.use_color(sys.stderr)`：`NO_COLOR` / `FORCE_COLOR` / `TERM=dumb` / 是否终端）——管道/文件/CI 输出纯文本，
    避免 ANSI 乱码；前缀色由 `color` 给出（调用方在 job 启动时取 `_scope_color`，两条流同色），缺省时按 scope_id 取。
    sink 给了文件句柄则写它（无颜色码，逐行 flush 让 tail 可见）。
    """
    if stream is None:
        return
    prefix = f"[worker {scope_id}:{tag}]"
    if sink is not None:
        for line in stream:
            try:
                sink.write(f"{prefix} {redact_secrets(line)}")  # 隧道凭据不进日志（ADR 0035 决策 5）
                sink.flush()
            except ValueError:
                return  # 句柄已关表示本进程正在收尾（join 超时后仍有尾巴的残余路径）：静默停转发，别把 traceback 打到 stderr
        return
    if use_color(sys.stderr):
        if color is None:
            color = _scope_color(scope_id)
        prefix = f"\033[{color}m{prefix}\033[0m"
    for line in stream:
        sys.stderr.write(f"{prefix} {redact_secrets(line)}")
