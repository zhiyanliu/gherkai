"""进程级真信号回归哨兵（ADR 0024 flag-only 中断模型）。

补上 test_interrupt_model.py（拦 signal.signal 手调 handler、不发真信号）和 test_subprocess_engine.py
（用 core 的 echo_worker、非 novaact 真 handler）之间的**唯一空白**：真进程收到真 SIGTERM/SIGINT →
**run_scope 的真 handler `rs._on_signal`**（fixture 装的是同一函数对象，非手抄副本）被 CPython 在字节码
边界真调用 → 协作退 → grace 内 rc=0、没被 SIGKILL。

范式对称 core/tests/test_subprocess_engine.py 的 test_adapter_stop_hanging_worker：
真 Popen + 就绪握手 + 真 send_signal + wait(timeout) + 断言 (rc==0 且未超时被强杀)。
零 AWS、零 greenlet、零 chromium、~秒级——随默认单测运行（无 marker）。

**这个哨兵护的是「rs._on_signal 保持 flag-only 协作语义」**：fixture 装的是真 `rs._on_signal`，故若有人把
它从「只 _stop.set()」改回「raise」（即撞 playwright greenlet 切换区致死循环卡死的 raise 模型根因，见 ADR 0024 被拒方案），信号在 fixture 主循环里
raise 未捕获异常 → 进程非 0 退出 / 行为改变 → 本测试 rc==0 断言失败、可见（此哨兵的关键设计：原先 fixture 装
手抄副本、改真 handler 测试也不红、是假哨兵；改装真 `rs._on_signal` 才有护栏效力）。**边界诚实说明**：fixture 运行的是无 greenlet 的 fake act
循环，故它验的是「handler 语义 + 协作退范式」，**不复现真 greenlet 卡死本身**（signal-raise 撞
greenlet 切换区致死循环那条路概率性触发、不宜断言，机制见 ADR 0024 被拒方案）；真 greenlet 环境的
协作式退出（flag-only 改造）已由真 spawn worker + 真 chromium/greenlet 的一次性实际运行验证（见 ADR 0024
终止契约）。scenario/投票循环的
_stop 检查回归由 test_interrupt_model.py 的单测覆盖，不靠本进程测试。
"""
import os
import signal
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "cli" / "tests"))
from _exits import WorkerExit, running_process  # noqa: E402

_FIXTURE = str(Path(__file__).resolve().parent / "fixtures" / "interrupt_worker.py")
_GRACE = 5.0  # 宽松常量：确认 worker 在此内响应信号（非精细标定 grace 预算，那是 ADR 0024 的数字）
# 就绪握手：fixture worker 装好 handler、进循环之后在标准错误写这一行，等到它再发信号（CPython signal 在字节码边界执行，早发会丢/行为不定）
_READY = "READY\n"


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_worker_cooperative_stop_on_signal(sig):
    """真 SIGTERM/SIGINT → run_scope flag-only handler 协作退 → grace 内 rc=0、非 SIGKILL。

    wait 的时限从发出信号算起、取 grace：worker 在此内没有退出时辅助结束它、让用例失败，说明里带 worker 的两条流（疑似回退 raise
    模型撞 greenlet 卡死）。flag-only 协作退出时退出码为 0；被 SIGKILL 强杀会是 -9，缺省的信号处置会是 -sig，未捕获异常是 1、标准错误
    里有回溯。fixture worker 继承测试进程此刻的整份环境（各包共用的测试环境已去掉宿主的设置）。
    """
    with running_process([sys.executable, _FIXTURE], env=dict(os.environ)) as proc:
        proc.wait_line("stderr", _READY)
        proc.send(sig)
        got = proc.wait(timeout=_GRACE)
    assert got == WorkerExit(0, "", _READY)


def test_worker_runs_until_signaled():
    """反向确认：没有信号时 worker 不会自己退（证明上面的退出确由信号触发、非巧合）。fixture worker 的环境同上一条。"""
    with running_process([sys.executable, _FIXTURE], env=dict(os.environ)) as proc:
        proc.wait_line("stderr", _READY)
        running = [proc.running]  # 就绪后仍在运行
        time.sleep(0.3)
        running.append(proc.running)  # 无信号时 worker 不应自行退出
        proc.send(signal.SIGTERM)
        got = proc.wait(timeout=_GRACE)
    assert (running, got) == ([True, True], WorkerExit(0, "", _READY))
