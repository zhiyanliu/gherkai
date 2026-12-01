"""测试用假 worker：读 stdin 的 job JSON，吐预设 ADR 0024 事件到 stdout。

不接任何真引擎——只验证子进程 adapter 的 spawn/stdin/stdout/SIGTERM 管道（不产生 AWS 费用）。
行为由环境变量控制：
  WORKER_MODE=pass   → 对每个 scenario 吐 started/step_done(passed)/scenario_done，最后 scope_done
  WORKER_MODE=hang   → 吐一个 started 后死循环（测 SIGTERM 停止 + 会话清理 finally）
  WORKER_MODE=crash  → 吐一个 started 后非零退出（测 worker 崩 → schedule 记 error）
  WORKER_MODE=net    → 不吐任何事件，直接以 EX_WORKER_NETWORK(80) 退出
                       （模拟建连失败先于事件 emit → adapter 翻 WorkerNetworkError → schedule 记 network_error，ADR 0028）
  WORKER_MODE=silent → 先吐 scope_started（带 sessionId）+ scenario_started，然后**静默死循环不再吐任何事件**
                       （模拟 act 卡在单次调用内、fd3 无新事件 → 测 adapter 读超时心跳让 schedule 超时能触发 +
                        session_id 经 scope_started 提前回传，ADR 0028）
  WORKER_MODE=deaf   → **忽略 SIGTERM**（SIG_IGN），吐 scope_started 后死循环不退——模拟 worker 无视优雅停
                       （如真卡死、handler 失效）。测 adapter 的 terminate→grace 超时→**SIGKILL 兜底**分支
                       （SubprocessWorkerHandle.stop 的 TimeoutExpired→proc.kill()），这条尾路径其余 mode 都不踩。
  WORKER_MODE=done_then_deaf → 发完全部事件（含 scope_done）后忽略 SIGTERM、永不退出（模拟收尾挂死）——测 schedule 在
                       内容完整后 deadline 到点催停、宽限耗尽强杀、管道 EOF 后按负退出码回判（ADR 0034 机制二）
  WORKER_MODE=done_then_deaf_fdholder → 同 done_then_deaf，但先起一个持有事件管道写端、**另开进程组**的子进程（pid 追加进 WORKER_PID_FILE）：
                       本进程被强杀后管道仍不 EOF，core 只能靠排空上界结束消费（模拟脱离了 worker 进程组、仍持有写端的进程——
                       adapter 的信号发给整个 worker 进程组，同组的孙进程会一起被结束，只有另开进程组的才留得下来）
  WORKER_MODE=done_then_slow → 发完全部事件后等 SIGTERM 再以 0 退出（模拟收尾拖过预算但协作退出）——判定按内容、不记超时
  WORKER_MODE=bad_line → 吐 scope_started 后写一行不是 JSON 的东西，然后等 SIGTERM——测 core 解析失败后仍停掉活着的 worker
  WORKER_MODE=bad_line_first / bad_line_after_session / bad_line_after_done → 一行不是 JSON 的东西分别是事件通道上的第一行、
                       紧跟在 scope_started 与一条会话开启事件之后、紧跟在 pass 形态的全部事件（含 scope_done）之后；同一次写入里坏行
                       之后紧跟一条合法事件（依次是 scope_started、这个会话的关闭事件、另一个会话的开启事件），然后等 SIGTERM——测读端
                       在坏行处停下：坏行与之后的行都不落库、不交给判定，活着的 worker 被停下
  WORKER_MODE=bad_bytes → 吐 scope_started 后，同一次写入里先一条合法的 scenario_started、再一行非 UTF-8 的字节，然后等 SIGTERM——
                       测读端逐行解码：同一块里排在坏字节之前的那一行照常交出
  WORKER_MODE=blank_line / whitespace_line / nbsp_line → 吐 scope_started 后，同一次写入里先一行特别的东西（依次是空行、只有空格与
                       制表符的行、JSON 之前带一个 U+00A0 的行），再一条合法的 scenario_started，然后等 SIGTERM——测读端把每一行都交给
                       协议解析：这三种都解析不出，事件流在这一行截断
  WORKER_MODE=padded_line → 吐 scope_started 后，同一次写入里先一条行首带两个空格、行尾是回车加换行的 scenario_started，再一条普通的，
                       然后以 0 退出——测 JSON 允许的两侧空白被接受、落库的是发出的原文
  WORKER_MODE=lines  → 不吐 scope_started，把 WORKER_LINES_FILE 指定的文件按字节原样写到事件通道，写完以 0 退出——测试据此让给定的
                       事件行（含两侧的空白、行尾的回车、非 ASCII 字符）经真实的管道与按字节的逐行解码
  WORKER_MODE=lines_until_stop → 同 lines，写完之后等 SIGTERM；收到 SIGTERM 时把 WORKER_STOP_LINES_FILE 指定的文件按字节原样写出，
                       再以 0 退出——测停止之后 worker 收尾时发出的事件行（含一行不合协议的东西）：读端在 worker 退出前后读到它们，
                       前台的事件库可能先写下退出码、后读到截断
  mode 也可以由 job 的 scope.name 以 "mode:<名>" 指定：同一个 engine 实例下的各个 job 由此使用不同的行为（需要多个 job 同时运行的 fail-fast 测试会用到）。
  WORKER_PID_FILE=<路径> → 启动时把自己的 pid 写进去（测试据此确认进程确已被回收）。
  WORKER_LOCK_DIR=<目录> → 启动时在 <目录>/<scope id>.lock 上持有一把 flock 直到进程结束（先在临时名上加锁再改名，文件一出现即已上锁）：
                       测试据此观察进程**死亡**的时刻——内核在进程退出时释放锁，与父进程何时回收（僵尸期 kill(pid, 0) 仍成功）、
                       管道何时 EOF、日志线程何时收尾都无关；同一 engine 实例下多个 job 各自可辨。
  WORKER_CRASH_AFTER_FILE=<路径>[<os.pathsep><路径>...] → crash 形态先等这些文件逐个出现（每个至多等 10 秒）再崩：让测试控制「其它 job
                       都就绪之后再触发 fail-fast」。
  WORKER_READY_DIR=<目录> → 装好 SIGTERM 处理函数、发出第一条事件之后建 <目录>/<形态名>.ready（形态名即 WORKER_MODE 或 scope 名
                       里 mode: 之后的部分，同一形态的 job 共用一个文件）：测试据此等到某个 worker 已能按自己的形态处理停止请求，
                       在此之前到达的 SIGTERM 按缺省动作直接结束进程。
  WORKER_MODE=slow_stop → 同 hang；收到 SIGTERM 时先建 WORKER_STOPPING_FILE 指定的文件，再等 WORKER_STOP_AFTER_FILE 指定的文件出现
                       （至多 10 秒）才退出——停止较慢的 worker：测试据这两个文件固定「决定停止之后、worker 退出之前」到来的事件的先后
  WORKER_MODE=hang_release → 同 hang；收到 SIGTERM 时先建 WORKER_STOP_AFTER_FILE 指定的文件再退出（放行 slow_stop 形态的 worker）

EVENTS: 真 worker 的 scope_started 带 sessionId（ADR 0028 血缘随首事件回传），echo 也带，保协议一致。
"""
import fcntl
import json
import os
import signal
import sys
import time

_stopped = False


def _on_sigterm(signum, frame):
    global _stopped
    _stopped = True
    # 模拟 worker 的会话清理（ADR 0024 终止契约）：打一条到 stderr 证明 finally 执行了
    sys.stderr.write("echo_worker: SIGTERM received, cleaning up session\n")
    sys.stderr.flush()
    sys.exit(0)


def _touch(path):
    if path:
        with open(path, "a", encoding="utf-8"):
            pass


def _wait_for_file(path, timeout_s=10.0):
    """等 path 出现，至多 timeout_s 秒；到时限仍没有出现就不再等。"""
    deadline = time.monotonic() + timeout_s
    while not os.path.exists(path) and time.monotonic() < deadline:
        time.sleep(0.02)


def _slow_stop_on_sigterm(signum, frame):
    # slow_stop：先告知已收到停止请求，再等放行的文件出现（至多 10 秒）才走正常的收尾退出
    _touch(os.environ.get("WORKER_STOPPING_FILE"))
    gate = os.environ.get("WORKER_STOP_AFTER_FILE")
    if gate:
        _wait_for_file(gate)
    _on_sigterm(signum, frame)


def _release_on_sigterm(signum, frame):
    # hang_release：收到停止请求时放行 slow_stop 形态的 worker，再走正常的收尾退出
    _touch(os.environ.get("WORKER_STOP_AFTER_FILE"))
    _on_sigterm(signum, frame)


def _write_stop_lines_on_sigterm(signum, frame):
    # lines_until_stop：收到停止请求时先把 WORKER_STOP_LINES_FILE 的字节原样写到事件通道，再走正常的收尾退出（以 0 退出）
    with open(os.environ["WORKER_STOP_LINES_FILE"], "rb") as fh:
        _events_out.buffer.write(fh.read())
    _events_out.flush()
    _on_sigterm(signum, frame)


# ADR 0024 事件走 EVENTS_FD 指定的 fd（与真 worker 一致，ADR 0024 三通道分离）；无则回落 stdout
_events_fd = os.environ.get("EVENTS_FD")
try:
    _events_out = os.fdopen(int(_events_fd), "w", encoding="utf-8") if _events_fd else sys.stdout
except (OSError, ValueError):
    _events_out = sys.stdout


def emit(obj):
    _events_out.write(json.dumps(obj, ensure_ascii=False) + "\n")
    _events_out.flush()


def _wait_for_stop():
    while not _stopped:
        time.sleep(0.05)


def _bad_line_then_wait(follow):
    # 一行不是 JSON 的东西，同一次写入里紧跟一条合法事件 follow：读端在坏行处停下，follow 不该被读到。之后只等 SIGTERM
    _events_out.write("this is not json\n" + json.dumps(follow, ensure_ascii=False) + "\n")
    _events_out.flush()
    _wait_for_stop()


def _session(scope_id, name, event_type):
    if event_type == "session_opened":
        return {"type": "session_opened", "scopeId": scope_id, "name": name, "origin": "created", "sessionId": f"{name}-id"}
    return {"type": "session_closed", "scopeId": scope_id, "name": name, "release": "confirmed", "sessionId": f"{name}-id",
            "observedS": 1.0}


def main():
    # WORKER_NOISE_BYTES：**读 stdin 之前**往 stdout 灌 N 字节（模拟 SDK import 期噪声）——只有发生在读 stdin 之前才能
    # 复现「父卡 stdin.write、子卡 stdout.write」的互锁；放在读 stdin 之后就测不到（adapter 的 pump 线程顺序护栏用）。
    noise = int(os.environ.get("WORKER_NOISE_BYTES", "0"))
    if noise:
        sys.stdout.write("x" * noise + "\n")
        sys.stdout.flush()
    job = json.loads(sys.stdin.readline())
    scope = job["scope"]
    mode = os.environ.get("WORKER_MODE", "pass")
    if isinstance(scope.get("name"), str) and scope["name"].startswith("mode:"):
        mode = scope["name"][len("mode:"):]
    pid_file = os.environ.get("WORKER_PID_FILE")
    if pid_file:
        with open(pid_file, "a", encoding="utf-8") as fh:
            fh.write(f"{os.getpid()}\n")
    lock_dir = os.environ.get("WORKER_LOCK_DIR")
    if lock_dir:
        # 先在临时名上加锁、再改名到最终名：观察方看到最终名时锁一定已被持有，不会把「文件已建、锁未加」误判成死亡。
        # fd 不关、进程结束时由内核释放锁；os.open 的 fd 默认不可继承，不会随 exec 的子进程泄漏出去。
        tmp = os.path.join(lock_dir, f".{scope['id']}.lock.tmp")
        fd = os.open(tmp, os.O_RDWR | os.O_CREAT, 0o644)
        fcntl.flock(fd, fcntl.LOCK_EX)
        os.rename(tmp, os.path.join(lock_dir, f"{scope['id']}.lock"))

    if mode == "deaf":
        # 忽略 SIGTERM（模拟无视优雅停/handler 失效）→ 逼 adapter 走 grace 超时 → SIGKILL 兜底。
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    else:
        signal.signal(signal.SIGTERM, {"slow_stop": _slow_stop_on_sigterm, "hang_release": _release_on_sigterm,
                                       "lines_until_stop": _write_stop_lines_on_sigterm}.get(mode, _on_sigterm))

    if mode == "net":
        # 建连失败先于任何事件 emit（ADR 0028）：直接以网络专用退出码退出，不吐 scope_started。
        sys.stderr.write("echo_worker: simulated connect failure, exiting EX_WORKER_NETWORK\n")
        sys.exit(80)

    if mode in ("lines", "lines_until_stop"):
        # 文件的字节原样写出（绕过文本层），一次写完；lines 随即以 0 退出，lines_until_stop 等停止请求（收尾的行由处理函数写出）
        with open(os.environ["WORKER_LINES_FILE"], "rb") as fh:
            _events_out.buffer.write(fh.read())
        _events_out.flush()
        if mode == "lines_until_stop":
            _wait_for_stop()
        return

    started = {"type": "scope_started", "scopeId": scope["id"], "sessionId": "echo-sess"}
    if mode == "bad_line_first":
        _bad_line_then_wait(started)
        return

    # scope_started 带 sessionId（ADR 0028：血缘随首事件回传，超时/中止 scope_done 缺席时 core 仍记得到）。
    emit(started)
    ready_dir = os.environ.get("WORKER_READY_DIR")
    if ready_dir:
        # 处理函数已在上面装好、第一条事件已发出：此后到达的 SIGTERM 按本形态处理
        _touch(os.path.join(ready_dir, f"{mode}.ready"))

    if mode == "deaf":
        # 吐 scope_started 后死循环、**不响应 SIGTERM**（SIG_IGN）→ adapter grace 超时后 SIGKILL 强杀。
        while True:
            time.sleep(0.05)

    if mode == "bad_line":
        # 一行不是 JSON 的东西：core 的 wire 解析抛错 → schedule 走普通异常分支，须向本进程发停止请求（否则本进程一直活着）
        _events_out.write("this is not json\n")
        _events_out.flush()
        _wait_for_stop()
        return

    if mode == "bad_line_after_session":
        emit(_session(scope["id"], "echo-device", "session_opened"))
        _bad_line_then_wait(_session(scope["id"], "echo-device", "session_closed"))
        return

    if mode == "bad_bytes":
        # 一次写入：一条合法事件加一行非 UTF-8 的字节（绕过文本层直接写字节）
        valid = json.dumps({"type": "scenario_started", "scenarioId": job["scenarios"][0]["id"]}) + "\n"
        _events_out.buffer.write(valid.encode("utf-8") + b"\xff\xfe not utf-8\n")
        _events_out.flush()
        _wait_for_stop()
        return

    if mode in ("blank_line", "whitespace_line", "nbsp_line", "padded_line"):
        # 一次写入（绕过文本层直接写字节，行尾的回车才不被改写）：一行特别的东西，后面紧跟一条合法的 scenario_started
        valid = json.dumps({"type": "scenario_started", "scenarioId": job["scenarios"][0]["id"]})
        odd = {"blank_line": "\n", "whitespace_line": "   \t\n", "nbsp_line": "\u00a0" + valid + "\n",
               "padded_line": "  " + valid + "\r\n"}[mode]
        _events_out.buffer.write((odd + valid + "\n").encode("utf-8"))
        _events_out.flush()
        if mode == "padded_line":
            return  # 这一种两行都解析得出：发完即以 0 退出，读端读到文件结束
        _wait_for_stop()
        return

    if mode == "silent":
        # 吐 scope_started + scenario_started 后**静默死循环**（不再吐任何事件、不退出）——模拟
        # act 卡在单次调用内 fd3 无新事件。测 adapter 读超时心跳让 schedule 的 deadline 检查能触发（ADR 0028）。
        emit({"type": "scenario_started", "scenarioId": job["scenarios"][0]["id"]})
        while not _stopped:
            time.sleep(0.05)
        return

    for sc in job["scenarios"]:
        sid = sc["id"]
        emit({"type": "scenario_started", "scenarioId": sid})
        if mode in ("hang", "slow_stop", "hang_release"):
            while not _stopped:
                time.sleep(0.05)
            return
        if mode == "crash":
            gates = os.environ.get("WORKER_CRASH_AFTER_FILE")
            for gate in (gates.split(os.pathsep) if gates else []):
                _wait_for_file(gate)  # 逐个等，每个各有自己的时限
            sys.stderr.write("echo_worker: simulated crash\n")
            sys.exit(3)
        for step in sc["steps"]:
            ev = {"type": "step_done", "scenarioId": sid, "stepIndex": step["index"], "status": "passed"}
            if step["keyword"] == "Then":
                ev["votes"] = {"yes": 3, "total": 3}
            emit(ev)
        emit({"type": "scenario_done", "scenarioId": sid, "status": "passed"})

    emit({"type": "scope_done", "scopeId": scope["id"], "sessionId": "echo-sess"})

    if mode == "bad_line_after_done":
        _bad_line_then_wait(_session(scope["id"], "echo-late-device", "session_opened"))
        return

    if mode in ("done_then_deaf", "done_then_deaf_fdholder"):
        # 先无视 SIGTERM 再起孙进程：否则孙进程已起、pid 还没写进文件时一个 SIGTERM 就让本进程退出，孙进程成了无人回收的孤儿
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        if mode == "done_then_deaf_fdholder" and _events_fd:
            # 一个只会睡觉的子进程继承事件管道的写端：本进程被强杀后它仍持有写端、管道不 EOF。它的 pid 由它**自己**追加进 pid 文件
            # （SIG_IGN 封不住 SIGKILL：若由本进程在 spawn 之后登记，强杀恰落在中间就留下无人回收的孤儿）
            import subprocess
            register = (f"import os, time\nwith open({pid_file!r}, 'a', encoding='utf-8') as fh:\n    fh.write(f'{{os.getpid()}}\\n')\n"
                        if pid_file else "import time\n") + "time.sleep(120)\n"
            subprocess.Popen([sys.executable, "-c", register], pass_fds=(int(_events_fd),), process_group=0)  # 另开进程组：adapter 整组发信号也杀不到它
        # 内容已完整，收尾却挂死且无视 SIGTERM：只有 SIGKILL 能结束本进程（无孙进程持写端时管道随之 EOF、退出码为负）
        while True:
            time.sleep(0.05)
    if mode == "done_then_slow":
        # 内容已完整，收尾拖到被催停才退出（协作、退出码 0）
        while not _stopped:
            time.sleep(0.05)


if __name__ == "__main__":
    main()
