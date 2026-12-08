"""Nova Act 薄 worker（ADR 0022/0024）：读入一个 scope 的 job JSON → 执行这个 scope → 发出 ADR 0024 事件到事件通道。

不含 BDD runner 装饰器：会话/act/投票/派发逻辑直接在本进程运行（ADR 0022 薄 worker）。
core 经 adapter 起本 worker（子进程 / Fargate 任务，ADR 0026 机制层），讲 ADR 0024 协议。

I/O 契约两态（判据一律是「注入了哪个 env」、非「是否 Fargate」，ADR 0016 红线）：
- job 入：stdin 首行 JSON | `JOB_S3_URI` 指针 + GetObject（见 `lib/job_source.py`）。
- events 出：`EVENTS_FD` 指定的 fd（无则回落 stdout，便于手动直接运行调试）| `EVENTS_DDB_TABLE` PutItem 到
  events 表（见 `lib/event_sink.py`）。
- 确定性 step 定制入：env `GHERKAI_STEPS_DIR`（使用方的 `steps/` 目录，组合根解析后注入；见
  `user_steps.py` / ADR 0037 决策 4）。

三通道分离（ADR 0024）：协议事件只走上面那条事件通道；引擎 SDK 的进度噪声留 stdout；worker 自身诊断/日志走 stderr。

一生（ADR 0024）：
  读 job → 开 AgentCore 会话（Start 返回即发 session_opened，ADR 0051 决策 4）→ 按 scope 串行执行 scenarios（每 step 派发）
  → 逐事件吐事件通道 → 释放会话、发 session_closed → scope_done → 退出。
  SIGTERM/SIGINT（ADR 0024 flag-only）：handler 只置 _stop 标志、绝不 raise；
  主流程在 act 边界安全点检测 → 正常 return 退出 _run_session、_BrowserSession 的退出释放会话（正常退出与异常退出同样释放，
  不靠异常穿透——避免异步 raise 撞 playwright greenlet 切换区致死循环卡死；sync-over-greenlet + signal-raise 反模式，见 ADR 0024 被拒方案）。
  单 act 套 timeout=ACT_TIMEOUT_S 使 in-flight act 有界返回，标志位总能在有限时间被检测。

派发（优先级顺序，ADR 0022/0020/0024）：
  ① 确定性注册表命中（不投票、可复现，ADR 0022）——表即本包脚手架 `deterministic_steps.py` 里的内建导航
     （Given / When 后整句是一个地址，ADR 0020 第 3 条）+ 使用方 `GHERKAI_STEPS_DIR` 目录下的注册（ADR 0037 决策 4）；
     命中但关键字不在条目声明里 → error、不转 AI（ADR 0050 决策 1）；带 DataTable / DocString → error（ADR 0024）
  ② AI catch-all：keyword=Then → act_get(BOOL) + N 次投票（AI 断言，带 votes）；
     keyword=When / Given → act（AI 动作/前置动作，无 votes）

cost（ADR 0024）：Nova SDK 原生给 time_worked_s，worker 只报该原生量；core 合计、美元折算交消费者（不内置费率）。

运行（一般由组合根 spawn `[sys.executable, "-m", "gherkai_worker_novaact"]`，也可手动）：
  echo '<job json>' | AWS_REGION=us-east-1 uv run python -m gherkai_worker_novaact

进程形态（ADR 0037 决策 3）：本模块的 `main()` 就是包入口 `__main__:main` 与 console script
`gherkai-worker-novaact` 背后的同一个函数。本模块不做包装：`EVENTS_FD` 靠 `pass_fds` 继承（ADR 0024），
本模块所在的进程必须就是写事件的那个进程；包装进程能否把 fd3 原样传给子进程不能预设——tsx 二进制与 npx
实测都没有原样传下，uvx 实测原样传下（ADR 0037 决策 3）。
"""
from __future__ import annotations

import hashlib
import inspect
import io
import json
import math
import os
import re
import signal
import sys
import threading
from typing import Literal

from nova_act import NovaAct, BOOL_SCHEMA, Workflow
from bedrock_agentcore.tools.browser_client import BrowserClient  # 会话的 Start / Stop 由 worker 自己持有（ADR 0028「会话泄漏防护」）
from nova_act.types.workflow import set_current_workflow, get_current_workflow
from nova_act.types.act_errors import ActGuardrailsError, ActStateGuardrailError, ActTimeoutError  # act 异常归类（_classify_act_error）
# 网络瞬时故障的判定类型（_is_transient_network 与 _is_transient_client_error，ADR 0028）：botocore 与 urllib3 都在 pyproject 直接声明（ADR 0037 决策 2c）
from botocore.exceptions import (
    ClientError, ConnectionClosedError, ConnectTimeoutError, EndpointConnectionError, ReadTimeoutError,
)
from urllib3.exceptions import ProtocolError

from gherkai_worker_novaact.lib.workflow_setup import ensure_workflow_definition
from gherkai_worker_novaact.lib.constants import MODEL_ID, WORKFLOW_DEF, NOVA_GRACE_MARGIN_S, SESSION_STOP_BUDGET_S  # 共享常量（单一真理源）
from gherkai_worker_novaact.lib.event_sink import EventSink  # 事件出口（ADR 0024 I/O 边缘可注入接口；fd 态 / DDB 态两态）
from gherkai_worker_novaact.lib.event_bounds import bound_event, utf8_bytes  # 单条事件的大小（ADR 0024「字段语义」节）；会话名编码也用它的 UTF-8 编码
from gherkai_worker_novaact.lib.output_encoding import write_utf8_output  # 写出的文本的编码（ADR 0037 决策 7「标准 JSON」条）
from gherkai_worker_novaact.lib import tunnel_warmup as _warmup
from gherkai_worker_novaact.lib.constants import (
    EXTRA_HTTP_HEADERS_ENV, INCOMPLETE_DEFINITION_MESSAGE, SESSION_WARMUP_KEY, SESSION_WARMUP_URL_ENV,
)
from gherkai_worker_novaact.lib.redact import redact_secrets  # 凭据脱敏（ADR 0035 决策 5）：一行化之前先对整段原文脱敏；本模块的两个 stderr 出口（log 与未捕获异常的钩子）写出前经它，上传器的出口在 lib/artifact_upload
from gherkai_worker_novaact.lib.job_source import JobSource  # job 入口（同上）
from gherkai_worker_novaact.lib.precheck import WORKER_PROTOCOL_VERSION, Refusal, precheck_job  # worker 协议版本与建会话前的自检（ADR 0024、0049 决策 7）
from gherkai_worker_novaact.lib.artifact_upload import ArtifactUploader  # 产物 S3 上传（ADR 0029；无落点 env 时 no-op 报 file://）

# 确定性 step 注册表（ADR 0022）+ 内建的 step 脚手架（同在本包内）。
# 先 import 注册机制（提供 @deterministic 装饰器），再 import 脚手架——脚手架顶层的
# @deterministic 在 import 时执行，把这些 step 登记进 _deterministic._REGISTRY。
# 使用方自己的 step 目录在 main() 里加载（排在本 import 之后，故内建先注册，ADR 0037 决策 4）。
from gherkai_worker_novaact import deterministic as _deterministic
from gherkai_worker_novaact import deterministic_steps  # noqa: F401  仅为触发注册（其顶层 @deterministic 副作用）
from gherkai_worker_novaact import evidence as _evidence  # step 级机读证据（ADR 0042；SDK 格式耦合全关在那个模块）
from gherkai_worker_novaact.user_steps import EX_STEPS_LOAD, UserStepsError, load_user_steps

# region 不再硬编码兜底（ADR 0016 决策 C）：None 时不再抢在 profile config 前用错 region。**正常路径由组合根落实**——
# 本机后端的组合根按 region 的解析链（ADR 0016 决策 C，配置文件那一层见 ADR 0053 决策 2）把值定成具体字符串、经 AWS_REGION
# env 注入 worker；云端容器里由推进器的组合根经 RunTask overrides 注入部署所在区域。故这里通常拿到具体 region。
# 真无 region（全 miss）→ None → fail-loud：boto client 抛 NoRegionError；
# 尤其 AgentCore 那条路径（下方 _BrowserSession 里 bedrock-agentcore 的 BrowserClient）构造时的 validate_region
# **不读 profile config、要显式字符串**，region=None 起会话直接失败（bedrock-agentcore 1.22.0 抛 InvalidRegionError，
# 属 ValueError 子类；早先经 SDK 的 cdp_session 起会话时实测报 BrowserAuthError: 'You must specify a region.'——文案与
# 异常类随 SDK 版本变化，别按类名断言）——这正是组合根须在注入前把 profile-region 落实成字符串的原因（别静默用错 region）。
REGION = os.environ.get("AWS_REGION")

# 停止标志（ADR 0024 flag-only 中断模型）：SIGTERM/SIGINT handler 只 set 它、绝不 raise——避免异步异常
# 落进 playwright greenlet 切换关键区致死循环卡死（sync-over-greenlet + signal-raise 反模式，见 ADR 0024 被拒方案）。主流程在 act 边界安全点检测、
# 正常 return 退出 _run_session、_BrowserSession 的退出释放会话（不靠异常穿透）。模块级单例（对称 _uploader）。
_stop = threading.Event()
_stop_signum: int | None = None  # 触发协作停的信号号（handler 只记录；日志由安全点补打，见 _on_signal）

# 单 act 时间上界（ADR 0024「act 有界返回」）：给每个 act/act_get 设 timeout，到点 SDK 在 step 边界安全点抛
# 可 catch 的 ActTimeoutError（非 greenlet 切换区）——使 in-flight act 有界返回、标志位总能在有限时间被检测。
# 值：实际运行标定的折中（够长不误杀正常 act、且 grace ≥ act_timeout+释放耗时，见 ADR 0028 grace 上调）。
ACT_TIMEOUT_S = int(os.environ.get("NOVA_ACT_TIMEOUT_S", "120"))  # SDK 允许 [2,1800]；默认 120s

# 产物上传器（ADR 0029 第一期）：从组合根注入的 env（ARTIFACT_S3_BUCKET/PREFIX）造——cloud 时上传 S3+删本地+
# 报 s3://，local/未注入时 no-op 报 file://。**惰性单例**（非 import 期构造）：from_env 对「半注入」fail-loud
# （ADR 0033），若在 import 期抛异常则零事件、连诊断都发不出（且测试收集期即崩）——推迟到首次使用（step 事件流
# 的 try 内），装配矛盾以 error 事件可见。worker 单进程单 run，单例语义不变。
_uploader_singleton: ArtifactUploader | None = None


def _get_uploader() -> ArtifactUploader:
    global _uploader_singleton
    if _uploader_singleton is None:
        _uploader_singleton = ArtifactUploader.from_env()
    return _uploader_singleton


# evidence 截图后台队列的**有界**排空预算（ADR 0042 决策一）。两段不同是因为两条路径的时间预算不同：
# - scope 末（正常完成）：判定已全部 emit、无人在等，给足 30s 让字节到 S3，漏网的紧接着由整目录 flush 兜。
# - 提前退出（停止信号 / 网络耗尽 / 异常）：整个收尾必须落在 grace 内，且**排在会话释放之后**（ADR 0024
#   「会话释放优先」）。6s 是这条路径分给截图的份额——Nova grace 余量（`lib/constants.py` 的
#   `NOVA_GRACE_MARGIN_S`）按「会话释放 + 本预算」组成，见那个常量的注释。超时即放弃（截图是判定的注释，
#   不值得拿会话泄漏去换）。
EVIDENCE_DRAIN_SCOPE_END_S = 30.0
EVIDENCE_DRAIN_EXIT_S = 6.0


class _DeterministicCtx:
    """传给确定性 handler 的上下文：暴露 Playwright `page`（精确 DOM/URL 查，不走 AI）与导航原语 `navigate(url)`。

    Nova 把底层 Playwright Page 暴露在 `nova.page`（spike 已验证）。handler 拿它做
    `ctx.page.url` / `ctx.page.locator(...)` 这类确定性判定；内建导航条目用 `navigate`（ADR 0020 第 3 条）。
    """

    def __init__(self, nova) -> None:
        self._nova = nova

    @property
    def page(self):
        return self._nova.page

    def navigate(self, url: str) -> None:
        """引擎的导航原语（内建导航条目用它打开地址，ADR 0020 第 3 条）：Nova 用 SDK 的 `go_to_url`。"""
        self._nova.go_to_url(url)

# 事件 sink（ADR 0024「I/O 边缘可注入接口」）：worker 主流程唯一事件出口，抽进 lib/event_sink.py
# （对称 _uploader、可注入、可测；subprocess 态写 EVENTS_FD fd、无则回落 stdout 调试）。emit 作参数注入
# _run_step/_run_scenario（两个引擎统一打桩机制），不再是模块级函数——三通道分离/保序/中文由 EventSink 保。
# log（stderr 诊断）**不属那三条 I/O 边、不是 sink 的通道**（协议传输面 vs 诊断面物理隔离，ADR 0024），保模块级；sink 构造时
# 接收它，只用来记被截断说明的完整文字（见 lib/event_sink.py 模块头）。
# 本模块写 stderr 的出口只有 log 与下面的 _redacting_excepthook，两处写出前都经 redact_secrets（ADR 0035 决策 5 的出口清单）：
# 云端 worker 的 stderr 不经 core 的转发层、原样进 CloudWatch，日志里拼进的异常文本、地址与路径可能带隧道令牌、预签名参数或
# userinfo。上传器的 _log 是第三处（它不 import 本模块），同样经脱敏；`tests/test_stderr_redaction.py` 的静态差集守住这三处。
def log(msg: str) -> None:
    # 诊断流写错误不致命（ADR 0024 终止契约「诊断流写错误不致命」条）：父进程（CLI）死亡后 stderr 管道断开，写出抛 BrokenPipeError；
    # 这条诊断丢弃即可，不能让它把正在释放会话的收尾打断。协议通道是 EVENTS_FD，不经这里。
    try:
        sys.stderr.write(f"{redact_secrets(msg)}\n")
        sys.stderr.flush()
    except OSError:
        pass


def _redacting_excepthook(exc_type, exc, tb) -> None:
    """未捕获异常的 fatal 出口：traceback（含被链接的上游异常）由解释器缺省的 `sys.__excepthook__` 写进内存缓冲，整段经
    redact_secrets 后写 stderr。文字与缺省输出逐字相同（除被盖住的凭据），进程的退出方式也与缺省相同：普通异常以 1 退出、core 据退出码
    记 engine_error；未捕获的 KeyboardInterrupt 仍按 SIGINT 结束。后一条是选这种写法的原因——在钩子里自行用 traceback 模块格式化，
    实测会让未捕获的 KeyboardInterrupt 改成以 1 退出（Python 3.13）。
    main() 第一步装上它（见那里的注释）；在那之前的失败只来自模块 import 期（依赖缺失、环境变量取值不合法），文本里没有运行期才拿到的
    地址与令牌，交给解释器的缺省输出。"""
    real = sys.stderr
    buf = io.StringIO()
    sys.stderr = buf
    try:
        sys.__excepthook__(exc_type, exc, tb)
    finally:
        sys.stderr = real
    try:
        real.write(redact_secrets(buf.getvalue()))
        real.flush()
    except OSError:
        pass  # 诊断流已断开（父进程死亡）：fatal 行丢弃，进程仍以缺省方式结束


def _on_signal(signum, frame):
    """SIGTERM/SIGINT 的 flag-only handler（ADR 0024 终止契约）：只置停止标志、**绝不 raise**。

    绝不 raise——避免异步异常落进 playwright greenlet 切换关键区致死循环卡死（sync-over-greenlet + signal-raise 反模式，见 ADR 0024 被拒方案）。
    主流程在 act 边界安全点检测 `_stop`、正常 return 退出 _run_session、_BrowserSession 的退出释放会话（正常退出与异常退出同样释放，
    不靠异常穿透）。SIGTERM/SIGINT 共用（Ctrl-C 亦协作停）。
    **handler 内不做任何 I/O（含 stderr 日志）**：信号可能落在主线程正在 `sys.stderr.write` 的瞬间，handler 里再写
    stderr 会撞 Python BufferedWriter 的非重入锁——`RuntimeError: reentrant call inside <_io.BufferedWriter name='<stderr>'>`
    从 handler 抛出、直接把主流程打崩（rc=1）；worker 常态大量写诊断，这不是理论风险（CI runner 上实际运行抓到）。
    故这里只记信号号 + 置标志，「收到信号」的日志由主流程在安全点补打（见 main 末尾与读 job 早退处）。
    **模块级函数（非 main 内闭包）**：只引用模块级 `_stop`/`_stop_signum`，提到模块级使 `test_interrupt_process.py`
    的 fixture worker 能 import 并装**这同一个真 handler**——回退 raise 模型时进程级测试真变红。
    """
    global _stop_signum
    _stop_signum = signum
    _stop.set()


PARENT_POLL_S = 5.0  # 所属进程核验间隔（ADR 0024 终止契约「父进程消失」条）
PARENT_PID_ENV = "GHERKAI_PARENT_PID"  # 本机启动方（core 的子进程 adapter）传入的所属进程号；未传入（容器主进程）即不启用


def _pid_alive(pid: int) -> bool:
    """所属进程是否存活：空信号送达即存活；没有权限也算存活（进程在、不属于我们）；找不到即已退出。"""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _watch_parent(owner_pid: int, alive=_pid_alive, getppid=os.getppid, interval_s: float = PARENT_POLL_S) -> None:
    """所属进程消失视同 SIGTERM（ADR 0024 终止契约「父进程消失」条）：先立即核验一次，之后每 interval_s 秒核验所属进程是否存活；
    已退出（CLI 被杀死或崩溃）即记 SIGTERM、置停止标志，主流程在安全点协作停止并释放会话。按显式传入的进程号核验而不是只比较父进程号：
    核验对象不随包装进程（uvx）改变，所属进程在装上之前已退出且已被回收的情形首次核验即能发现；启用核验时读到的父进程号仍等于所属进程号时
    另看父进程号是否变化——所属进程一退出父进程号就变、不等回收。边界：经包装进程启动，或所属进程在启用核验前已退出时，所属进程退出后尚未被其
    父进程回收的窗口内空信号仍报告存在，要等回收后才触发，一直不被回收则不触发；仅靠空信号核验时，进程号若在被发现消失前已复用，也会误判存活、
    退化为没有核验时的行为。停止标志已置位时结束（收尾已在进行）。
    在守护线程里运行（见 _start_parent_watchdog）；不是信号处理器，这里写一行诊断是安全的，写失败由 log 吞掉。"""
    global _stop_signum
    direct = getppid() == owner_pid
    while True:
        if not alive(owner_pid) or (direct and getppid() != owner_pid):
            _stop_signum = signal.SIGTERM
            _stop.set()
            log("worker: parent process exited, cooperative stop")
            return
        if _stop.wait(interval_s):
            return


def _start_parent_watchdog() -> None:
    """只在本机启动方传入所属进程号时启用：容器主进程没有这个变量，也没有可核验的所属进程。"""
    raw = os.environ.get(PARENT_PID_ENV, "")
    if not raw.isdigit() or int(raw) <= 0:
        return
    threading.Thread(target=_watch_parent, args=(int(raw),), name="parent-watchdog", daemon=True).start()


_MAX_EVENT_NUMBER = 2 ** 53   # core 读事件里的数字时的上限（ADR 0024「事件的读法」条第 1 项）


def _cost_from_result(r) -> dict | None:
    """报 Nova SDK 原生量 time_worked_s（ADR 0024：engine 只报原生量，core 不算美元）；取不到为 None。

    SDK 给出的值不是 core 读事件时收的取值（非负的有限数，不超过 2 的 53 次方；ADR 0024「事件的读法」条第 1、6 项）时按没有取到处理：
    无穷与非数写出来是 `Infinity`、`NaN`，这一行不是标准 JSON；负数、超出范围的数、布尔或字符串写得出，core 同样拒收这一行（ADR 0037
    决策 7「标准 JSON」条的写的一方：不写出自己读不回的内容）。step_done 的三个出口（AI 断言逐票累加、AI 动作、失败的 act）都经这里取，
    没有取到的那一次不计入 cost，与 SDK 没有给出这个量相同。"""
    md = getattr(r, "metadata", None)
    if md is None:
        return None
    tw = getattr(md, "time_worked_s", None)
    if isinstance(tw, bool) or not isinstance(tw, (int, float)) or not math.isfinite(tw) or not 0 <= tw <= _MAX_EVENT_NUMBER:
        return None
    return {"time_worked_s": tw}


def _collect_traj(r, sink: list[str]) -> None:
    """从 act/act_get 结果的 metadata 收集本次 act 的 trajectory **HTML** 路径（ADR 0027）。

    Nova 每次 act 出一对产物：`act_<id>_<prompt>_trajectory.json`（数据）+ `act_<id>_<prompt>.html`
    （人看的轨迹页）。metadata.trajectory_file_path 给的是 .json；归集索引要指向人能看的 .html，
    故从 json 路径推导 html（去 `_trajectory.json` 加 `.html`）。html 不存在则回退 json。
    收集进 sink（即本 step 的累积器）；step_done 边界报成 step 级 reportRefs（kind=trajectory，下沉，ADR 0027）。
    """
    if _no_artifacts():
        return  # --no-report：不收集、不上报（SDK 仍会写进自己的临时目录，那是 SDK 内部行为）
    md = getattr(r, "metadata", None)
    p = getattr(md, "trajectory_file_path", None) if md else None
    if not p:
        return
    p = str(p)
    if p.endswith("_trajectory.json"):
        html = p[: -len("_trajectory.json")] + ".html"
        if os.path.exists(html):
            p = html
    # 绝对化兜底：reportRef 是 file://<path>，相对路径会成坏 URI（host 被当成路径首段）且跨进程
    # cwd 歧义。SDK 通常已回绝对路径（cli 传绝对 NOVA_LOGS_DIR）；此处再 abspath 一道，防御相对漏网。
    sink.append(os.path.abspath(p))


def _no_artifacts() -> bool:
    """`--no-report` 方式（组合根经 env `GHERKAI_NO_ARTIFACTS=1` 告知，ADR 0037 决策 3）：**不生成、不上报**引擎原生产物。
    Nova Act SDK 没有关闭 trajectory 的开关——不传 logs_directory 时它写进自己 mkdtemp 的临时目录，那是 SDK 内部
    行为、不进项目；本 worker 此时不收集 trajectory、不带 summary、不发任何 reportRef。"""
    return os.environ.get("GHERKAI_NO_ARTIFACTS") == "1"


def _traj_refs(step_traj: list[str]) -> list[dict]:
    """本 step 收集的 trajectory 路径 → step 级 reportRefs（kind=trajectory，ADR 0027 下沉）。

    一个 step 可能多次 act（尤其 N 票 AI 断言）→ 多个 trajectory；label 仅在多个时编号。空列表 → 空。
    ref 经 `_get_uploader().to_report_ref` 得：cloud 上传 S3+删本地报 `s3://`，local no-op 报 `file://`（ADR 0029）。
    """
    n = len(step_traj)
    return [
        {"kind": "trajectory", "ref": _get_uploader().to_report_ref(p),
         "label": (f"trajectory {i + 1}" if n > 1 else "trajectory")}
        for i, p in enumerate(step_traj)
    ]


def _attach_traj_refs(ev: dict, step_traj: list, *, protect_emit: bool = False) -> None:
    """把本 step 的 trajectory 添加到 step_done 事件：安全点提前上传配套 json（ADR 0029）+ reportRefs（ADR 0027 下沉）。

    三个 emit 点（Then 投票/When 动作/except 失败）共用一份（曾三处重复、各自漂移风险）。
    protect_emit=True（失败路径）：上传若是本次失败源，_traj_refs 重建会再抛——吞掉、只丢 reportRefs 链接，
    绝不让调用方的 engine_error step_done 事件发不出去（否则降级成裸 traceback，ADR 0029）。
    """
    if not step_traj:
        return
    try:
        _presend_act_siblings(step_traj)  # act 边界提前上传配套 json（ADR 0029）
        ev["reportRefs"] = _traj_refs(step_traj)  # step 级 trajectory（ADR 0027 下沉）
    except Exception:  # noqa: BLE001
        if not protect_emit:
            raise
        # 失败路径：重建 ref 时 upload 再失败 → 跳过 reportRefs、事件照发


def _presend_act_siblings(step_traj: list[str]) -> None:
    """act 边界的安全点提前上传（ADR 0029 上传时机第三级）：在 step_done 安全点，把本 step 各 act 的
    配套 `_trajectory.json`（数据文件，非 reportRef 指向的 .html）也提前传走，**不等 scope 末 flush**。

    否则中断落在 flush 前时这些 json 随容器盘销毁而丢（Fargate；subprocess 下留本地盘、非真丢）。
    `step_traj` 存的是 .html 路径（`_collect_traj` 已把 json 推成 html）——此处反推配套 json 提前上传。
    复用幂等 `to_report_ref`（distinct key、记 `_uploaded` → scope 末 flush 自动跳过、不重传）；
    no-op（local/未注入落点）时 `to_report_ref` 原样返回不上传。**best-effort：失败吞掉**——提前上传是保险，
    报告链接强保证仍锚在 `_traj_refs`（.html 实时传，失败抛→可观测），不下放到提前上传这一层。
    """
    for html in step_traj:
        if not html.endswith(".html"):
            continue
        js = html[: -len(".html")] + "_trajectory.json"
        if os.path.exists(js):
            try:
                _get_uploader().to_report_ref(os.path.abspath(js))  # 幂等上传+记账；返回值丢弃（json 不进 reportRefs）
            except Exception as e:  # noqa: BLE001  提前上传 best-effort，失败不打断 step
                log(f"引擎轨迹文件未能提前上传（不影响判定与报告链接）：{type(e).__name__}: {e}")


def _act_record(index: int, prompt: str | None, obj, *, vote: bool | None = None,
                error: str | None = None) -> _evidence.ActRecord:
    """一次 AI 调用 → evidence 的 act 输入材料（`obj` 是 act 的结果对象，抛错时是异常对象——两者都带 metadata）。

    trajectory 路径取 `metadata.trajectory_file_path`（json，沿用 `_collect_traj` 的同一来源；**不用**公开属性
    `ActResult.trajectory_file_path`，未开 replayable 时它恒 None，见 ADR 0042 决策一映射表）。抛错的 act 该
    文件通常不存在——那是 SDK 事实，映射侧按 `frames: []` 处理、不报抽取失败。
    """
    md = getattr(obj, "metadata", None)
    p = getattr(md, "trajectory_file_path", None) if md is not None else None
    return _evidence.ActRecord(
        index=index, prompt=prompt, vote=vote, error=error,
        time_worked_s=getattr(md, "time_worked_s", None) if md is not None else None,
        trajectory_path=str(p) if p else None,
    )


def _attach_evidence(ev: dict, *, scope_id: str | None, scenario_id: str, step: dict,
                     acts: list) -> list[str]:
    """产本 step 的 evidence（json + 截图）、即时上传 json、把 ref **追加**进 step_done 的 reportRefs（ADR 0042 决策一）。

    **回传本步写下的截图本地路径**（无则空 list）：它们的字节不在此上传——唯一调用点 `_emit_step_done` 在
    `sink.emit(ev)` **之后**才交给上传器的后台队列（见 `_enqueue_evidence_shots`）。任一环失败 → 空 list
    （没写下就没什么可传）。

    **整体 best-effort、且必须裹在自己的 try 里（ADR 0042 决策二，这是对 0029「reportRef 文件上传失败即抛」开的
    具名例外）**：evidence 是判定的注释，缺了只损排障便利；trajectory 是报告链接本身，其强保证不动。
    调用点须在 `_run_step` 的 act 异常分类路径**之外**——否则一次上传抖动就把已成的 passed 判定翻成
    network_error / engine_error。故这里吞掉一切异常、只留一行日志。
    `status` / `message` 从要 emit 的事件里取（不另算一份，免两份漂；说明已由调用点截到事件的上限之内）。**追加而非赋值**：`_attach_traj_refs`
    是整体赋值，两者各自赋值会互相覆盖 → 本函数须在它之后调、并 extend 同一个列表。
    没有 AI 调用的 step（确定性命中，含内建导航）不产 evidence。
    """
    try:
        if _no_artifacts() or not acts:
            return []  # `--no-report`：不产、不上报（与引擎原生产物同类）
        base = os.environ.get("NOVA_LOGS_DIR")
        if not base:
            return []  # 无产物落点（手动直接运行/脚手架）：SDK 只写它自己的临时目录，evidence 无处安身
        written = _evidence.write_step_evidence(
            base_dir=base, scope_id=scope_id, scenario_id=scenario_id, step_index=step["index"],
            keyword=step.get("keyword"), text=step.get("text"),
            status=ev.get("status"), message=ev.get("message"), acts=acts,
            ref_for=_get_uploader().ref_for,   # 截图只算 URI、不在此传（字节 emit 后进后台队列）
        )
        # evidence.json 的 ref 必须随 step_done 走 → 即时上传拿 ref（小文件，cloud 一次 PutObject；local no-op）
        ref = _get_uploader().to_report_ref(os.path.abspath(written.json_path))
        ev.setdefault("reportRefs", []).append({"kind": "evidence", "ref": ref, "label": "evidence"})
        return [os.path.abspath(sh) for sh in written.screenshots]
    except Exception as e:  # noqa: BLE001  evidence 全链 best-effort：一行日志、判定与事件照发
        log(f"本步证据未能保存（不影响本步判定）：{type(e).__name__}: {e}")
        return []


def _enqueue_evidence_shots(paths: list[str]) -> None:
    """把本步截图交给上传器的后台队列（唯一调用点 `_emit_step_done`，在 `sink.emit` 之后——顺序契约与理由集中在那里）。

    入队本身不阻塞（只是 put + 惰性起线程），但仍整体裹 try：evidence 全链 best-effort（ADR 0042 决策二），
    连一次入队都不许把已发出的判定后面的流程搞崩。字节的收尾由 `_drain_evidence_uploads` 有界排空 + flush 兜。
    """
    if not paths:
        return
    try:
        _get_uploader().enqueue(paths)
    except Exception as e:  # noqa: BLE001
        log(f"本步证据截图未能排入上传队列（不影响本步判定）：{type(e).__name__}: {e}")


def _emit_step_done(sink: EventSink, ev: dict, *, scope_id: str | None, scenario_id: str,
                    step: dict, acts: list) -> None:
    """**有 AI 调用的 step** 判定已成后的唯一收尾出口：产 evidence → 挂 ref → emit → 才把截图交后台队列
    （确定性命中的 step，含内建导航，不产 evidence，判定即 `sink.emit`、不经本函数）。

    三条出口（Then 投票 / When·Given 动作 / except 失败）共用一份——这个顺序是契约（ADR 0042 决策一
    「上传时机分两类」），三处各手写一遍时加第四条出口或调顺序必漂（`_attach_traj_refs` 收口前正是如此）。
    顺序的理由：evidence.json 的 ref 必须随 step_done 走、故它即时上传；截图字节反过来——emit 之前入队就是
    把字节压回判定前面，主流程该做的是发完判定立刻进下一 step。
    **evidence 两环绝不抛**（ADR 0042 决策二：对判定零影响）：`_attach_evidence` / `_enqueue_evidence_shots` 各自整体 try，
    入队只是 put + 惰性起线程。夹在中间的 `sink.emit` **不在此保护内**——事件通道故障不是 best-effort 面（DDB PutItem /
    fd 写失败照旧抛，由调用点的 `except` 归 engine_error），故本函数不是「无异常的收尾动作」，不可放进 finally/清理路径。
    调用点须排在 `_attach_traj_refs` **之后**（那个整体赋值 reportRefs，evidence 只 extend 同一列表），
    失败路径还须在 `acts` 补完 error act 之后。
    说明在产 evidence 之前先按事件的上限截断（`bound_event`，ADR 0024「字段语义」节「单条事件的大小」条）：evidence.json 冗余记下的
    说明因此与 `step_done` 的一致（ADR 0042 决策一）；被截断时完整文字在这里写进日志，sink 再执行一次时值已在上限之内、不重复写。
    """
    ev = bound_event(ev, log)
    shots = _attach_evidence(ev, scope_id=scope_id, scenario_id=scenario_id, step=step, acts=acts)
    sink.emit(ev)
    _enqueue_evidence_shots(shots)


def _drain_evidence_uploads(timeout_s: float, *, flush_follows: bool) -> None:
    """收尾：**有界**等 evidence 截图的后台队列传完（ADR 0042 决策一）。best-effort、绝不抛。

    调用位置守两条：①**在会话释放之后**（ADR 0024「会话释放优先」——AgentCore 会话已释放：
    NovaAct 连接与 AgentCore 会话已随 _BrowserSession 退出释放；异常路径下最外层 with wf 尚在栈上），与安全点提前上传
    （`_presend_act_siblings`）同属 best-effort 的产物保全层（那层在 act 边界提前传、本函数在收尾排空）。
    Nova 没有中断 handler 内的兜底上传（greenlet 使然，见 ADR 0032）；② scope 末排在 `flush_and_cleanup`
    **之前**（队列传完的文件 flush 会跳过，漏网的由它兜）——故 scope 末这一段超时不等于丢：紧随的整目录
    flush 会把剩下的传上去。
    `flush_follows` 由调用点声明「我后面还跟着 flush 吗」（不在这里猜调用栈），超时提示据此分两句：会 flush 的
    只说改由收尾统一上传，不会 flush 的（提前退出路径只排空、不 flush）只说已放弃与不影响什么（与 Midscene 的
    drainArtifactQueue 逐字一致，ADR 0039 面一）。必传、无默认：
    默认值会让新调用点静默拿到一句可能为假的承诺。
    `_uploader_singleton is None` 即本进程从未用过上传器（零 evidence）→ 队列必空，直接返回：此时也不该在
    退出路径上现造上传器，`from_env` 对「半注入」是 fail-loud 的（ADR 0033），会把干净退出变成 traceback。
    """
    try:
        u = _uploader_singleton
        if u is None or not u.enabled:
            return  # 无队列（零 evidence）/ 本机 no-op 路径（截图就在本地，无需上传）
        if not u.drain(timeout_s):
            log("部分证据截图未能在收尾预算内传完（剩余的改由收尾统一上传；判定与报告不受影响）" if flush_follows
                else "部分证据截图未能在收尾预算内传完（已放弃，不影响判定结果；仍可看引擎原生报告）")
    except Exception as e:  # noqa: BLE001  收尾路径绝不因它改变退出码
        log(f"证据截图收尾上传未能完成（判定与报告不受影响）：{type(e).__name__}: {e}")


def _run_step(nova, scenario_id: str, step: dict, votes_n: int, sink: EventSink,
              *, scope_id: str | None = None) -> str:
    """派发执行一个 step，发出 step_done 事件（带本 step 的 trajectory + evidence reportRefs），返回 status。

    sink：事件出口（ADR 0024 I/O 边缘可注入接口，参数注入使测试可注 fake）——本函数所有事件经 sink.emit 吐。

    votes_n：AI 断言（Then）投票次数（来自 job.assertionVotes，ADR 0014）；1 表示不做抖动检测。
    trajectory 收集在**本 step 局部**（每次 AI act 一个），随该 step 的 step_done 报出 step 级 reportRefs
    （ADR 0027 下沉：act 挂到其所属 step，不再聚合到 scenario 级）。确定性命中的 step（含内建导航）不调 act、无 trajectory。

    scope_id：只为写进 evidence 的自包含头（ADR 0042 决策一），由 main 经 `_run_scenario` 透传；
    缺省 None → evidence 该字段为 null（schema 逐字段容缺），判定与事件不受影响。

    派发优先级（ADR 0022/0020/0024）：
      ① 确定性注册表命中（含内建导航条目；精确 handler，不投票、可复现；关键字不符或带多行参数 → error）
      ② Then → AI 断言 + 投票 / When·Given → AI 动作（默认 catch-all）
    """
    idx = step["index"]
    keyword = step["keyword"]
    text = step["text"]
    step_traj: list[str] = []  # 本 step 的 trajectory 路径（act 逐个收进来）
    acts: list = []  # 本 step 各 AI 调用的 evidence 材料（ADR 0042 决策一：一个 act 对应一次 act/act_get）
    inflight: str | None = None  # 已发出、尚未拿到结果的 act 的指令：抛错时据它补一条 error act（其余时刻为 None）
    tw_total = 0.0  # 本 step 已真实计费的 time_worked_s 累计（多票逐票加；except 分支也要报——费用不随异常蒸发，ADR 0024）

    sink.emit({"type": "step_started", "scenarioId": scenario_id, "stepIndex": idx})  # step 时长起点
    try:
        # ① 确定性注册表（ADR 0022；内建导航也是其中一条，ADR 0020 第 3 条）：命中走精确 handler、不投票；
        #    AssertionError→failed，其它→error。命中但关键字不在条目声明里（ADR 0050 决策 1）→ error、不转 AI、不顺延。
        try:
            hit = _deterministic.match(text, keyword)
        except (_deterministic.DeterministicKeywordMismatch, _deterministic.DeterministicConflict) as reg_err:
            # 关键字不符与命中多条都是注册表层面的写法 / 配置错误：直接记 engine_error；消息与异常文本的失败原因同一种
            # 取法（首个非空行、封顶 300 个码点）但不带异常类型名（类型名是内部指代，ADR 0039）。与 Midscene 侧一致。
            sink.emit({"type": "step_done", "scenarioId": scenario_id, "stepIndex": idx,
                       "status": "error", "errorType": "engine_error", "message": _one_line(str(reg_err))})
            return "error"
        # 命中之后按当前目标取句柄（ADR 0050 决策 1）：本引擎只有桌面路径 desktop/web；命中的模式在这个目标上没有句柄（只写了
        # webdriver 条目的 Python step）→ 走 AI、不调用任何 handler、不记 error、不顺延到别的模式（ADR 0049 决策 9）。
        selected = _deterministic.select_handler(hit, "desktop", "web") if hit is not None else None
        if selected is not None:
            if step.get("argument") is not None:
                # 确定性 handler 不接收多行参数（ADR 0024）：带了即记 error，不静默忽略
                sink.emit({"type": "step_done", "scenarioId": scenario_id, "stepIndex": idx,
                           "status": "error", "errorType": "engine_error",
                           "message": f"确定性 step 不接受多行参数（DataTable / DocString）：{text}"})
                return "error"
            handler, groups = selected[1], hit.groups
            ctx = _DeterministicCtx(nova)
            try:
                ret = handler(ctx, **groups)
                if inspect.isawaitable(ret):
                    # Nova 引擎是同步 worker：async handler 的断言不会被执行（返回 coroutine 即静默判 passed）。
                    # 显式报错而非静默假阳性——确定性 handler 必须同步（与 Nova SDK 同步模型一致）。
                    raise TypeError(
                        f"确定性 handler 不能是 async（Nova 引擎同步执行）：{getattr(handler, '__name__', handler)!r}"
                    )
            except AssertionError as ae:
                # 断言的说明整段都是判定的原因（expect 的实际值、调用记录在首行之后）：取全部行折成一行、不按码点截断，长度只受
                # 事件说明的上限约束（EventSink.emit 处理）；处理之后为空串时用 worker 自己的一句（ADR 0042 决策一「一行化规则」取行表）
                sink.emit({
                    "type": "step_done", "scenarioId": scenario_id, "stepIndex": idx,
                    "status": "failed", "errorType": "assertion_failed",
                    "message": _one_line(str(ae), None, lines="all") or f"确定性断言未过：{text}",
                })
                return "failed"
            sink.emit({"type": "step_done", "scenarioId": scenario_id, "stepIndex": idx, "status": "passed"})
            return "passed"

        if keyword == "Then":
            # AI 断言 + N 次投票（ADR 0014/0024）；votes_n=1 即单次判定（仍发 votes 标记这是 AI 断言）
            instruction = _instruction(text, step)  # 自然语言 + 多行参数（DataTable/DocString，ADR 0024）
            votes = []  # N 票 time_worked_s 逐票累加进 tw_total（修：原 last_cost 只算最后一票，votes>1 时欠计 (N-1)/N）
            for _ in range(votes_n):
                if _stop.is_set():
                    break  # 停止信号（ADR 0024 flag-only）：多票途中收到 → 不再投后续票
                # act 套 timeout（ADR 0024 act 有界返回）：到点抛 ActTimeoutError（可 catch、归 timeout）
                inflight = instruction
                r = nova.act_get(instruction, BOOL_SCHEMA, timeout=ACT_TIMEOUT_S)
                vote = bool(r.matches_schema and r.parsed_response)
                votes.append(vote)
                c = _cost_from_result(r)  # 每票各自的原生量（Nova 每 act 独立报，对称累加而非覆盖）
                if c and c.get("time_worked_s") is not None:
                    tw_total += c["time_worked_s"]
                _collect_traj(r, step_traj)  # N 票各一个 trajectory，都挂本 step
                acts.append(_act_record(len(acts), instruction, r, vote=vote))  # 票源同一表达式（ADR 0042 决策一）
                inflight = None
            if len(votes) < votes_n:
                # 票没投满（只可能因循环顶 _stop 提前 break）→ **不 emit 带 verdict 的 step_done**：
                # 用部分票 + 完整 votes_n 分母算 passed 会把「外部中止」误标成确定的断言判定（如 1/3→failed、
                # 甚至 0/1），污染中止 run 的 RunReport。对齐 _run_scenario 停止语义「停止是外部中止、非执行事实、
                # worker 不越权标注」——直接 return，交上层安全点协作退出、未执行完的 step 由 core 按派生态处理。
                # **判据是票不完整、不是此刻 _stop**（ADR 0024：安全点丢弃未完成单元的判定，但不丢弃已成的
                # 执行事实）：停止信号落在最后一票的 act 期间时该票已带回判定，verdict 与已真实发生的
                # time_worked_s 都是执行事实，照常 emit（对称 When/Given 分支）、再由上层安全点退出。
                return "aborted"
            yes = sum(votes)
            passed = yes > votes_n / 2
            ev = {
                "type": "step_done", "scenarioId": scenario_id, "stepIndex": idx,
                "status": "passed" if passed else "failed",
                "votes": {"yes": yes, "total": votes_n},
            }
            if tw_total > 0:
                ev["cost"] = {"time_worked_s": tw_total}  # 全 N 票合计
            _attach_traj_refs(ev, step_traj)
            if not passed:
                ev["errorType"] = "assertion_failed"
                ev["message"] = f"AI 断言未过多数票（{yes}/{votes_n}）：{text}"
            # 收尾出口排在 _attach_traj_refs 与 message 之后（evidence 冗余 step_done 的 status/message 以自包含）。
            _emit_step_done(sink, ev, scope_id=scope_id, scenario_id=scenario_id, step=step, acts=acts)
            return "passed" if passed else "failed"

        # When / Given（非 URL）→ AI 动作（无 votes）
        # act 套 timeout（ADR 0024 act 有界返回）：到点抛 ActTimeoutError（可 catch、归 timeout）
        instruction = _instruction(text, step)
        inflight = instruction
        r = nova.act(instruction, timeout=ACT_TIMEOUT_S)
        _collect_traj(r, step_traj)
        acts.append(_act_record(len(acts), instruction, r))  # 动作步不投票 → vote=None（ADR 0042 决策一）
        inflight = None
        ev = {"type": "step_done", "scenarioId": scenario_id, "stepIndex": idx, "status": "passed"}
        cost = _cost_from_result(r)
        if cost and cost.get("time_worked_s") is not None:
            # 这次 act 已计费：之后挂 trajectory（云端即时上传）或发事件时若抛错，except 分支据 tw_total 仍能报出这笔费用（ADR 0024）
            tw_total += cost["time_worked_s"]
        if cost:
            ev["cost"] = cost
        _attach_traj_refs(ev, step_traj)
        _emit_step_done(sink, ev, scope_id=scope_id, scenario_id=scenario_id, step=step, acts=acts)
        return "passed"

    except Exception as e:
        # 失败的 act 最需要看 trajectory——Nova 的 ActError 也带 metadata.trajectory_file_path，同一 helper
        # 收集（ADR 0027：失败 act 的产物不丢）。**但那条路径给的 `_trajectory.json` 通常不存在**：SDK 的写盘
        # 闸门是「act 正常返回且有 step」，抛错时只落 `.html`（`_collect_traj` 正是取 .html、故仍有效；唯一例外
        # 是 schema 不匹配——结果已就绪才抛，json 仍写）。evidence 侧据此把 error act 记成 frames []（ADR 0042 决策一）。
        _collect_traj(e, step_traj)
        # 诊断分类细化（ADR 0028）：act 中途若是网络瞬时故障（CDP 闪断等），标 network_error 比笼统
        # engine_error 更准——便于排查"是网络抖动还是 AI 真出错"。**仅分类、不触发重试/恢复**：act 不幂等，
        # schedule 的 job 级重试要求三个条件同时成立（network_error、本次零 step_done、job 目标不是设备；ADR 0028、
        # ADR 0051 决策 2），本分支自己就会 emit step_done，core 侧 saw_step 随之为 True，门槛自然不满足；且本失败走
        # step_done 事件流（非退出码 80），core 侧 is_network=False。
        # 故"act 中途恢复"仍是 defer（ADR 0028），这里只把失败原因记准。
        ev = {
            "type": "step_done", "scenarioId": scenario_id, "stepIndex": idx,
            "status": "error", "errorType": _classify_act_error(e), "message": _error_text(e),
        }
        # 失败 act 的费用已经发生（ADR 0024「失败的 act 同样带 cost」）：SDK 异常对象同样带 metadata.time_worked_s，加上
        # 本 step 已投完的票；曾整块丢掉 → total_time_worked_s 对所有出错 step 系统性低报。
        c = _cost_from_result(e)
        tw = tw_total + float((c or {}).get("time_worked_s") or 0.0)
        if tw > 0:
            ev["cost"] = {"time_worked_s": tw}
        # 失败 act 的 trajectory 最该留（ADR 0027/0028）——protect_emit：上传再失败也绝不吞 engine_error 事件
        _attach_traj_refs(ev, step_traj, protect_emit=True)
        # 抛错的那次 AI 调用也进 evidence（ADR 0042 决策一 error act 契约：error 非空、prompt/time_worked_s 仍填、
        # frames 为空）。inflight 非空表示异常出自某次 act/act_get；为空则异常在确定性 handler/指令拼装等处，无 act 可记。
        if inflight is not None:
            acts.append(_act_record(len(acts), inflight, e, error=ev["message"]))
        _emit_step_done(sink, ev, scope_id=scope_id, scenario_id=scenario_id, step=step, acts=acts)
        return "error"


# 只剥 ASCII 空白（与 Midscene 的 unquote 同集合）——不用裸 strip()：Python strip 剥 U+001C-1F/U+0085
# 而 JS trim 不剥、却剥 U+FEFF(BOM)，两个引擎分叉（BOM 能穿透 gherkin 进 text）。显式同集合保对称。
_ASCII_WS = " \t\r\n\f\v"


def _unquote(text: str) -> str:
    """step 自然语言外层若整体被引号包裹（QA 写 When "搜索 X"），剥掉外引号喂引擎。"""
    t = text.strip(_ASCII_WS)
    if len(t) >= 2 and t[0] == '"' and t[-1] == '"':
        return t[1:-1]
    return t


def _clean_cell(c: str) -> str:
    """单元格清洗（与 Midscene cleanCell 同一规则）：cell 内 | 与换行会破坏 markdown 表格行结构
    → | 转义成 \\|、换行压成空格，使每个 cell 仍占一格、表格结构忠实。"""
    return str(c).replace("|", "\\|").replace("\r\n", " ").replace("\r", " ").replace("\n", " ")


def _argument_text(arg: dict | None) -> str:
    """把 step 的多行参数（DataTable/DocString，ADR 0024/0025）拼成附加文本，接在 step 指令后喂 AI。

    - dataTable：rows（二维字符串数组）拼回 markdown 表格（| 分隔，还原 QA 在 .feature 写的样子，LLM 友好）。
    - docString：content 多行文本原样。
    两个引擎（Nova/Midscene）须同一拼法，保同一 feature 行为对称（ADR 0024）。
    注：rows 单元恒为字符串（core/wire 只发字符串）；_clean_cell 的 str() 仅防御，正常管线不可达非字符串。
    """
    if not arg:
        return ""
    kind = arg.get("kind")
    if kind == "dataTable":
        rows = arg.get("rows") or []
        if not rows:
            return ""
        return "\n".join("| " + " | ".join(_clean_cell(c) for c in row) + " |" for row in rows)
    if kind == "docString":
        return arg.get("content") or ""
    return ""


def _instruction(text: str, step: dict) -> str:
    """喂 AI 的完整指令由去引号的 step 自然语言与（可选）多行参数拼成（ADR 0024：text(+argument) 一起喂引擎）。"""
    base = _unquote(text)
    extra = _argument_text(step.get("argument"))
    return f"{base}\n{extra}" if extra else base


def _run_scenario(nova, scenario_id: str, steps: list[dict], votes_n: int, sink: EventSink,
                  *, scope_id: str | None = None) -> tuple[list[str], bool]:
    """scope 内串行执行一个 scenario 的 steps，上游 error 后**短路**后续 step（ADR 0031 决定六 / 0028）。

    短路：scenario 内一旦某 step `status==error`（导航 SSL 失败等），后续 step 不再调 AI——
    ① 节省费用（不再调用后续 AI 断言）；② 不在损坏环境（SSL 错误页）上得出误导性假失败。被跳过的 step 发独立
    `step_skipped` 事件（非 step_done；core 据此本地赋 StepResult(SKIPPED, shortcircuited=True)）。
    判据锁 `status==error`（不看 error_type）——两个引擎对称、network/engine 错都触发。

    **短路只作用于本 scenario**（不跨 scenario：下一 scenario 可能导航到新页恢复，独立测试用例不该被牵连；
    跨 job 的中止是 fail-fast 的职责，两者正交，ADR 0031 决定六）。返回 `(statuses, completed)`：statuses 是各步 status——
    被跳过步**不进** statuses，故不参与 _aggregate；scenario 判定由那个 error step 决定（与后面短路了几步无关）。
    completed 表示本 scenario 是否完整执行：每个 step 都已执行或因短路发了 step_skipped，中途既没有因循环顶的 _stop
    提前结束、也没有 step 返回 "aborted"。它是 scenario 级中止护栏的判据（见 _emit_scenario_done_unless_stopped）。

    scope_id：只为透传给 evidence 的自包含头（ADR 0042 决策一），对派发/判定无影响。
    """
    statuses: list[str] = []
    shortcircuit = False
    for st in steps:
        if _stop.is_set():
            return statuses, False  # 停止信号（ADR 0024 flag-only）：不再执行后续 step，交上层协作式退出释放会话。
            # 不发 step_skipped（那是 error 短路的语义、表"因上游故障跳过"）；停止是外部中止、非执行事实，
            # 未执行的 step 由 core 侧按 aborted/pending 派生态处理（wire 不传，ADR 0031），worker 不越权标注。
        if shortcircuit:
            sink.emit({"type": "step_skipped", "scenarioId": scenario_id, "stepIndex": st["index"]})
            continue
        status = _run_step(nova, scenario_id, st, votes_n, sink, scope_id=scope_id)
        if status == "aborted":
            return statuses, False  # step 被外部中止（投票途中收到 _stop）：不进 statuses、不参与 _aggregate，
            # 与循环顶 _stop 检查同语义（外部中止非执行事实）。下轮循环顶的 _stop 检查也会结束循环，这里提前收。
        statuses.append(status)
        if status == "error":
            shortcircuit = True  # 本 scenario 后续 step 短路（不跨 scenario）
    return statuses, True


def _aggregate(statuses: list[str]) -> str:
    if any(s == "error" for s in statuses):
        return "error"
    if any(s == "failed" for s in statuses):
        return "failed"
    return "passed"


class _WorkflowGuard:
    """Workflow 的 with 外壳：进入照常（失败即抛，此时没有会话）；退出时 SDK 要向 Nova Act 服务更新工作流运行的状态，这一次 RPC
    的失败只记日志、不改变退出码——结局只是 SDK 的记账，判定在 gherkai 的事件与退出码里（ADR 0024「Nova worker」条已知边界）。
    不这样兜，建连重试耗尽后紧接着的这次 RPC 在同一次断网里再失败，就会把退出码 80 顶成带 traceback 的 1。"""

    def __init__(self, wf) -> None:
        self._wf = wf

    def __enter__(self):
        return self._wf.__enter__()

    def __exit__(self, *exc_info) -> bool:
        try:
            return bool(self._wf.__exit__(*exc_info))
        except Exception as e:  # noqa: BLE001
            log(f"worker: workflow run status update failed (verdict and exit code unaffected): {type(e).__name__}: {e}")
            return False


def _nova_logs_dir() -> str | None:
    """trajectory 落点（ADR 0027）：cli 经环境变量 NOVA_LOGS_DIR 传入 reports/<run_id>/nova-trajectories；无则用 SDK 默认临时目录
    （会被系统清理）；`--no-report` 方式不落产物。Nova 的 validate_path 要求该目录**已存在**，故先 mkdir。"""
    logs_dir = None if _no_artifacts() else (os.environ.get("NOVA_LOGS_DIR") or None)
    if logs_dir:
        os.makedirs(logs_dir, exist_ok=True)
    return logs_dir


# ---- 浏览器会话的请求名（ADR 0051 决策 3 的会话名规则；决策 4：桌面请求名的长度上限取 100）----
# 规则的主实现是 Midscene worker 的 src/device/session-name.mts（Device Farm 远程访问会话的名字与两个桌面 worker 的请求名共用这条
# 规则）；本 worker 是 Python 写的，按同一规则另有这一份，改规则两处同改，单测用同一组期望值。
# 形态 gherkai:<run_id>:<scope 哈希>:<尝试序号>:<scope_id 编码>。哈希取完整 scope_id 的 SHA-256 前 16 位小写十六进制；编码段把
# A-Z a-z 0-9 . _ - 之外的字符按 UTF-8 字节编成大写 %XX（冒号、百分号、~ 也编码，编码段里因此没有分隔符）；超长只截编码段，按完整
# 字符截、不切开 %XX，其余四段永不截断。桌面没有按名列举，名字的用处是让人在控制台按名核对结果未知的尝试属于哪次运行的哪个
# scope：固定名做不到；不传名时 SDK 生成随机名，Start 在途未返回时 worker 拿不到它。
SESSION_NAME_PREFIX = "gherkai"
AGENTCORE_SESSION_NAME_MAX = 100  # AgentCore 对会话名只限长度 1 到 100、不限字符集
# 本次运行的编号：云端由 RunTask overrides 注入，本机由起 worker 的宿主经 worker env 注入，两条路径同名（ADR 0024「run_id + scope_id
# 注入 worker」条）。
RUN_ID_ENV = "RUN_ID"
_SCOPE_HASH_HEX_LENGTH = 16
_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-")
# 缺 RUN_ID 是起 worker 一方的装配错误，与版本无关（job 行的协议版本在这之前已核过）：说明只陈述缺了什么、worker 应由谁启动，
# 不要求对齐发行版本（ADR 0037 决策 7 总则 2）。
MISSING_RUN_ID_MESSAGE = (f"缺少环境变量 {RUN_ID_ENV}（本次运行的编号），无法为浏览器会话命名。worker 应由 gherkai 命令行工具或"
                          "云端后端启动，两者都会设置该变量。")


def session_request_name(run_id: str, scope_id: str, attempt: int, *, max_length: int = AGENTCORE_SESSION_NAME_MAX) -> str:
    """StartBrowserSession 的请求名（规则见上）。`attempt` 是尝试序号（非负整数，起始值由调用方定）；`max_length` 缺省取 AgentCore
    的上限 100。参数不合法、或固定四段已放不下上限时报 ValueError（它们永不截断）。"""
    if not run_id:
        raise ValueError("会话名缺少本次运行的编号")
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 0:
        raise ValueError(f"会话名的尝试序号须为非负整数，收到 {attempt!r}")
    if isinstance(max_length, bool) or not isinstance(max_length, int) or max_length < 1:
        raise ValueError(f"会话名长度上限须为正整数，收到 {max_length!r}")
    scope_hash = hashlib.sha256(utf8_bytes(scope_id)).hexdigest()[:_SCOPE_HASH_HEX_LENGTH]  # 孤立代理码元：scope_id 来自 JSON，正常不会出现
    head = f"{SESSION_NAME_PREFIX}:{run_id}:{scope_hash}:{attempt}:"
    if len(head) > max_length:
        # 正常不会发生：run_id 由 gherkai 生成、二十余字符。出现即说明运行编号的形态变了，名字无法按规则生成。
        raise ValueError(f"本次运行的编号过长（{len(run_id)} 个字符），会话名超过 {max_length} 个字符的上限")
    room = max_length - len(head)
    segment: list[str] = []
    for ch in scope_id:  # 按码点逐字符编码，截断以字符为单位
        unit = ch if ch in _UNRESERVED else "".join(f"%{b:02X}" for b in utf8_bytes(ch))
        if len(unit) > room:
            break
        segment.append(unit)
        room -= len(unit)
    return head + "".join(segment)


# 停止信号到达时 Start 仍在途：再等这段时间让它返回，以便取得会话 id 并发出 Stop（ADR 0049 决策 5 桌面收尾路径里「等在途
# StartBrowserSession」那一段；结果未知时发 attempted 的规则见 ADR 0051 决策 4；与 Midscene 的 INFLIGHT_SETTLE_MS 同值）；到点仍未返回
# 即按结果未知的尝试处置（见 _BrowserSession._start）。这一段只在没有 act 在途时出现，不与
# 「单 act 上界 + NOVA_GRACE_MARGIN_S」的 grace 下限叠加：它加上 Stop 预算与截图排空仍在 30 秒余量之内。
START_SETTLE_S = 1.5
_START_POLL_S = 0.05  # 等待 Start 期间检查停止标志的间隔：handler 只置标志（ADR 0024 flag-only），须由主线程自行检查


class _StartUnresolved(Exception):
    """停止信号到达时 Start 仍在途、等待窗口内没有返回：attempted 事件已发、已记为释放失败，没有可用的会话。
    `_run_session` 捕获它、按停止路径正常返回，不进建连重试判定。"""


class _StoppedAfterStart(Exception):
    """Start 返回后、取连接头之前停止信号已置位（通常是停止时 Start 在途、在等待窗口内返回）：会话已建起、session_opened 已发，
    不再取连接头、不建 NovaAct 连接，`_BrowserSession.__enter__` 释放会话并发 session_closed 后抛出它。`_run_session` 捕获它、
    按停止路径正常返回，不进建连重试判定。"""


# AgentCore 浏览器会话的 sessionTimeoutSeconds（ADR 0024 终止契约「泄漏兜底」条）：按 job 的墙钟预算加余量设定，收紧泄漏会话的计费上界；
# 余量盖住超时催停后的收尾。三个数与 Midscene 桌面 worker 同值，由 engines/fixtures/browser-session-timeout.json 对拍。
BROWSER_SESSION_TIMEOUT_MARGIN_S = 120
BROWSER_SESSION_TIMEOUT_MIN_S = 60
BROWSER_SESSION_TIMEOUT_MAX_S = 28800


def browser_session_timeout_s(timeout_s) -> int | None:
    """job 的墙钟预算（秒，可为小数）→ 会话超时秒数：向上取整加余量、夹在服务允许的区间；预算为空时返回 None（不传、保持服务默认）；
    core 不再产出空预算，这个分支为协议仍允许的取值保留（ADR 0054 决策十）。"""
    if timeout_s is None:
        return None
    value = math.ceil(float(timeout_s)) + BROWSER_SESSION_TIMEOUT_MARGIN_S
    return max(BROWSER_SESSION_TIMEOUT_MIN_S, min(BROWSER_SESSION_TIMEOUT_MAX_S, value))


class _BrowserSession:
    """worker 自持的一次 AgentCore 浏览器会话（ADR 0028「Nova 会话由 worker 自己持有」；ADR 0024 终止契约「Nova worker」条）。

    进入：Start（带请求名，job 有墙钟预算时另带会话存活上限，见 browser_session_timeout_s；不带 profile 配置、默认浏览器标识）→
    会话 id 立刻在手、发 session_opened → 取 CDP 连接头 → 进 NovaAct（只给 CDP 地址与连接头、不传 browser_auth：会话从干净状态起步，
    退出时不存回浏览器状态，与 Midscene 对称）。Start 之前失败就是建连失败、没有会话要释放；Start 之后任何一步失败（连写日志那一行
    都可能抛：stderr 管道已关）都先释放再抛。发出 session_opened 之后、取连接头之前是一个安全点（ADR 0024 flag-only）：停止信号已
    置位即释放会话、抛 _StoppedAfterStart，不建没有预算上限的 NovaAct 连接。
    退出：先关 NovaAct 连接（它的 __exit__ 收到真实的 exc_info，对称 with 语义；本 worker 自己持有 Workflow，SDK 不据它标记结局）、
    再 Stop 会话（套 SESSION_STOP_BUDGET_S 的预算），两步都执行、失败只记进 release_errors——绝不抛，也绝不抑制 body 的异常，外层建连
    循环因此只会看到建连与 body 的异常，释放失败只体现为退出码 1（ADR 0051 决策 5）。仅捕获 Exception：KeyboardInterrupt / SystemExit
    照常传播，内层传播时外层的 Stop 仍执行。
    会话事件（ADR 0051 决策 4；形状以 core 的 wire.py 校验为准）：session_opened 在 Start 返回后、取连接头与进 NovaAct 之前发出（origin
    为 created，sessionId 与 name 都取 AgentCore 会话 id，不带 device）；退出时在 Stop 之后发恰一条 session_closed（不带 observedS 与
    providerMinutes）：Stop 成功即 confirmed，失败或超过预算即 unconfirmed；关 NovaAct 连接出错不影响确认，只让退出码为 1。每条收尾
    路径（正常收尾、停止信号、会话预热失败、建连重试丢弃的 attempt）都经这里的退出，所以每个会话恰有一对。Start 在线程里发、主线程
    同时看停止标志：停止信号到达时再等 START_SETTLE_S，仍未返回即发一对 attempted（sessionId 为 null，name 取请求名）、记为释放失败
    （退出码 1），抛 _StartUnresolved。
    曾依赖 SDK 的 cdp_session 上下文管理器：Stop 藏在它的 __enter__ / finally 里，无法套预算、__enter__ 内 Stop 失败不可观测、body 异常
    被包装改头换面——都在真 SDK 上核过，理由与证据在 ADR 0028。也曾起会话带 SDK 缺省的 default profile、把会话提供者作 browser_auth，
    退出时存回服务端，状态跨 scope、跨 run 延续——被拒理由同在 ADR 0028 该条。"""

    def __init__(self, *, region: str, logs_dir: str | None, sink: EventSink, scope_id: str, request_name: str,
                 session_timeout_s: int | None = None) -> None:
        self._region, self._logs_dir = region, logs_dir
        self._session_timeout_s = session_timeout_s  # None 即不传、保持服务默认（见 browser_session_timeout_s）
        self._sink, self._scope_id = sink, scope_id
        self.request_name = request_name          # 这次 Start 携带的会话名（attempted 事件的 name）
        self.session_id: str | None = None       # AgentCore 浏览器会话 id（血缘，进会话事件、scope_started / scope_done）
        self.nova_session_id: str | None = None  # Nova Act 服务侧的会话 id（SDK 把 trajectory 目录按它命名）
        self.nova = None
        self.release_errors: list[BaseException] = []
        self._client = None
        self._nova_cm = None
        self._nova_entered = False
        self._opened = False  # session_opened 已送出：只有它送出了才发配对的 session_closed

    def __enter__(self):
        self._client = BrowserClient(region=self._region)
        if not self._start():
            self._report_unresolved_start()
            raise _StartUnresolved()
        try:
            self.session_id = str(self._client.session_id)
            # 血缘先行（ADR 0051 决策 4；ADR 0028 血缘窗口条）：会话自 Start 返回起即在计费，建连与预热被打断时 core 也记得到它
            self._sink.emit({"type": "session_opened", "scopeId": self._scope_id, "sessionId": self.session_id,
                             "name": self.session_id, "origin": "created"})
            self._opened = True
            log(f"worker: AgentCore browser session started: {self.session_id}")
            if _stop.is_set():  # 停止已置位（通常是 Start 在等待窗口内返回）：不取连接头、不建 NovaAct 连接，下面的 except 释放会话
                raise _StoppedAfterStart()
            ws_url, headers = self._client.generate_ws_headers()  # 要取凭证，可能撞网络错——会话已建起，失败也走释放
            self._nova_cm = NovaAct(
                cdp_endpoint_url=ws_url, cdp_headers=headers,
                starting_page="about:blank", logs_directory=self._logs_dir,
                # tty=False：worker 是 cli spawn 的子进程，stdout/stderr 是管道而非交互终端。SDK 默认 tty=True 会喷逐帧刷新的思考
                # 动画（💭 . / 💭 .. / 🎬 …），在管道里成了刷屏噪声；关掉后输出干净的逐行日志。SDK 文档亦推荐非 tty 场景置 False。
                tty=False,
            )
            self.nova = self._nova_cm.__enter__()
            self._nova_entered = True
            self.nova_session_id = self.nova.get_session_id()
            # 两种 id 写在同一行：排障时从 job 记录的 AgentCore 会话 id 找到按 Nova Act 会话 id 命名的轨迹目录（ADR 0028 卡死现场一条）
            log(f"worker: AgentCore session {self.session_id} uses Nova Act session {self.nova_session_id} (trajectory directory name)")
        except BaseException:
            self._release(sys.exc_info())  # with 语义下 __enter__ 失败不会调 __exit__：Start 之后失败由这里释放
            raise
        return self.nova

    def __exit__(self, *exc_info) -> bool:
        self._release(exc_info)
        return False

    def _start(self) -> bool:
        """在线程里发 StartBrowserSession（带请求名），主线程等它返回：返回 True 表示 Start 已返回，它抛的异常在主线程原样抛出。
        停止信号到达时再等 START_SETTLE_S，仍未返回即返回 False；那个线程是守护线程、留给进程退出回收，不拖住退出。"""
        outcome: dict = {}
        done = threading.Event()

        def _run() -> None:
            try:
                kwargs = {"session_timeout_seconds": self._session_timeout_s} if self._session_timeout_s is not None else {}
                self._client.start(name=self.request_name, **kwargs)
            except BaseException as e:  # noqa: BLE001  线程里只收集，由主线程抛出
                outcome["exc"] = e
            finally:
                done.set()

        threading.Thread(target=_run, name="agentcore-start", daemon=True).start()
        while not done.wait(_START_POLL_S):
            if _stop.is_set():
                if not done.wait(START_SETTLE_S):
                    return False
                break
        if "exc" in outcome:
            raise outcome["exc"]
        return True

    def _report_unresolved_start(self) -> None:
        """Start 在途、等待窗口内没有返回：服务端可能已建会话，id 却不在手里（ADR 0051 决策 4 与设备的待核尝试同义；ADR 0028 血缘
        窗口条）。发一对 attempted 事件，core 据此判 release_failed、给出会话名；记为释放失败让退出码为 1。会话若已建立，由 AgentCore
        会话超时回收。"""
        log(f"worker: 收到停止信号时浏览器会话的创建请求仍未返回，无法确认会话是否已建立（会话名 {self.request_name}），可能仍在计费；"
            "请在 Amazon Bedrock AgentCore 控制台按会话名核对，退出码将为 1")
        self.release_errors.append(TimeoutError(f"StartBrowserSession 在停止时仍未返回（会话名 {self.request_name}）"))
        self._emit({"type": "session_opened", "scopeId": self._scope_id, "sessionId": None, "name": self.request_name,
                    "origin": "attempted"})
        self._emit({"type": "session_closed", "scopeId": self._scope_id, "sessionId": None, "name": self.request_name,
                    "release": "unconfirmed"})

    def _release(self, exc_info) -> None:
        try:
            if self._nova_entered:
                self._step("浏览器会话", lambda: self._nova_cm.__exit__(*exc_info))
        finally:
            stopped = self._step("AgentCore 会话", lambda: stop_session_within_budget(self._client, SESSION_STOP_BUDGET_S))
            if self._opened:  # 确认只认 StopBrowserSession 成功返回（ADR 0051 决策 4）
                self._emit({"type": "session_closed", "scopeId": self._scope_id, "sessionId": self.session_id,
                            "name": self.session_id, "release": "confirmed" if stopped else "unconfirmed"})

    def _step(self, label: str, fn) -> bool:
        try:
            fn()
            return True
        except Exception as e:  # noqa: BLE001
            self.release_errors.append(e)
            log(f"worker: {label}释放出错（退出码将为 1）：{type(e).__name__}: {e}")
            return False

    def _emit(self, ev: dict) -> None:
        """收尾段的会话事件：发出失败不抛（释放绝不抛，也不抑制 body 的异常），记进 release_errors 让退出码为 1——事件没送到，
        core 那边看到的就是没有确认停止的会话。"""
        try:
            self._sink.emit(ev)
        except Exception as e:  # noqa: BLE001
            self.release_errors.append(e)
            log(f"worker: 会话事件 {ev['type']} 未能发出（退出码将为 1）：{type(e).__name__}: {e}")


def stop_session_within_budget(client, budget_s: float) -> None:
    """worker 自己持有的 StopBrowserSession（ADR 0028「会话泄漏防护」）：在线程里调 BrowserClient.stop，超过预算即按释放失败抛出
    ——退化网络下 Stop 可能挂很久，等满会撞 SIGKILL；超时的线程留给进程退出回收（会话可能泄漏，由退出码 1 让它可观测）。
    Stop 自身抛出的异常原样抛给调用方记录。模块级函数：单测可直驱。"""
    session_id = client.session_id
    outcome: dict = {}

    def _run() -> None:
        try:
            client.stop()
        except BaseException as e:  # noqa: BLE001  线程里只收集，由主线程决定怎么报
            outcome["exc"] = e

    t = threading.Thread(target=_run, name="agentcore-stop", daemon=True)
    t.start()
    t.join(budget_s)
    if t.is_alive():
        raise TimeoutError(f"StopBrowserSession 超过 {budget_s:g} 秒未返回（会话 {session_id} 可能泄漏）")
    if "exc" in outcome:
        raise outcome["exc"]


def _emit_scenario_done_unless_stopped(sink: EventSink, scenario_id: str, statuses: list[str], completed: bool) -> bool:
    """scenario 运行结束后的 scenario_done 出口 + 中止护栏（模块级、供单测直驱）。

    返回 True 表示中止（调用方应停止本 session、不再执行后续 scenario）。**判据是单元完成度、不是此刻的停止标志**
    （ADR 0024：安全点丢弃未完成单元的判定，但不丢弃已成的执行事实），与 step 级投票的判据（票是否投满）一致：
    - 未完成（`completed` 为 False，`_run_scenario` 因停止信号提前结束、只带回**部分 statuses**）：绝不 emit
      scenario_done，返回 True。用部分 statuses 算判定会把没执行完的 scenario 标成确定 passed（假阳性——
      `_aggregate([])` 与 `_aggregate(["passed"])` 都得 "passed"），违反「停止是外部中止、非执行事实、worker 不越权
      标注」（ADR 0031/0024）；未完成 scenario 交 core 按派生态处理。
    - 已完成：照常 emit scenario_done，再返回此刻的停止标志。停止信号落在最后一个 step 的 act 期间时，act 照常返回、
      step_done 照常发出，scenario 的判定已是执行事实；此时若吞掉 scenario_done，core 按在途 scenario 处理、不合成
      记录（ADR 0031），这个已完整执行的 scenario 就会从 JobResult 里消失。
    """
    if not completed:
        return True
    sink.emit({"type": "scenario_done", "scenarioId": scenario_id, "status": _aggregate(statuses)})
    return _stop.is_set()


import socket
import ssl

# 网络专用退出码（ADR 0028）：与 core/gherkai_core/wire.py 的 EX_WORKER_NETWORK 同值（协议层单一事实源，两 Engine adapter 共用翻译）。
EX_WORKER_NETWORK = 80

# match 查询入口拒绝输入时的退出码（ADR 0036 决策 4）：与 steps 加载失败同为「还没开始执行就被拒」的通用非 0（取值理由见
# user_steps.EX_STEPS_LOAD 的注释）；组合根只看是否非 0（WorkerSelfDescribeError），不按取值分支。
EX_MATCH_INPUT = EX_STEPS_LOAD

# 建连重试参数（ADR 0028）：仅裹幂等的建连段，act 永不重试。退避手写（不用 botocore 内部 retry，
# 否则 SIGTERM 穿不透）；总退避预算 ~3.5s < schedule 默认 grace 5s。
_CONNECT_ATTEMPTS = 4
_BACKOFF_S = [0.5, 1.0, 2.0]  # attempt 失败后的退避：固定退避、不加 jitter（本地 smoke 单 worker、无雷群效应；
                              # 总预算 ~3.5s < grace，见上）


def _backoff_interrupted(attempt: int) -> bool:
    """建连重试的退避（ADR 0028 + 0024 flag-only）。返回 True 表示退避中收到停止信号（应停止重连）。

    用 `_stop.wait(backoff)` 而非 `time.sleep(backoff)`：SIGTERM/SIGINT handler `set` 标志后 wait 立即
    返回 True（flag-only 下 time.sleep 不被打断、会睡满，PEP 475）——使建连退避期间收到信号能即时协作停。
    抽成模块级函数供单测直驱（否则 test 只测 stdlib Event.wait、不碰本退避路径，是假绿）。
    """
    backoff = _BACKOFF_S[min(attempt, len(_BACKOFF_S) - 1)]
    return _stop.wait(backoff)


# boto ClientError 的瞬时/节流错误码集（ADR 0028）——**对齐 botocore 权威常量、借判据不借 API**：
# 以 TransientRetryableChecker._TRANSIENT_ERROR_CODES + ThrottledRetryableChecker._THROTTLED_ERROR_CODES
# 为基线，另**有意增补** ServiceUnavailable / ServiceUnavailableException（botocore 那两个常量集里没有——
# 它靠 _TRANSIENT_STATUS_CODES 的 503 兜；我们照抄了那组状态码，但服务端不带 HTTP 状态只给错误码时兜不住，故显式补）。
# AgentCore 起会话（start_browser_session）是 boto3 调用，服务端瞬时不可用/限流抛 ClientError（直接继承
# Exception、混着永久错），故按错误码细分、不整类当瞬时。内联这张稳定的错误码表而非硬构造 botocore RetryContext 去
# 调它的 is_retryable（那要请求栈内部对象、跨版本脆，且我们 catch 到的是被 Nova SDK 包两层的异常、没有 RetryContext）。
_BOTO_TRANSIENT_CODES = frozenset({
    "RequestTimeout", "RequestTimeoutException", "PriorRequestNotComplete",  # 瞬时
    "Throttling", "ThrottlingException", "ThrottledException", "RequestThrottledException",  # 节流
    "TooManyRequestsException", "ProvisionedThroughputExceededException", "TransactionInProgressException",
    "RequestLimitExceeded", "BandwidthLimitExceeded", "LimitExceededException", "RequestThrottled",
    "SlowDown", "EC2ThrottledException", "ServiceUnavailable", "ServiceUnavailableException",
})
_BOTO_TRANSIENT_STATUS = frozenset({500, 502, 503, 504})


def _is_transient_client_error(e: BaseException) -> bool:
    """boto ClientError 是否服务端瞬时（按错误码/HTTP 状态码细分，ADR 0028）。非 ClientError 返回 False。"""
    if not isinstance(e, ClientError):
        return False
    resp = getattr(e, "response", None) or {}
    code = (resp.get("Error") or {}).get("Code")
    if code in _BOTO_TRANSIENT_CODES:
        return True
    status = (resp.get("ResponseMetadata") or {}).get("HTTPStatusCode")
    return status in _BOTO_TRANSIENT_STATUS  # 5xx（500/502/503/504）；4xx 客户端错/其余 → 永久


def _is_transient_network(e: BaseException, *, connecting: bool = False) -> bool:
    """是否网络/SSL 瞬时故障（可重试，ADR 0028）。

    白名单匹配**具体**瞬时类型，不用宽 OSError 兜底——ssl.SSLError 与 socket.gaierror 都继承 OSError，
    宽匹配会把永久错也当瞬时重试。gaierror 按 errno 细分：EAI_AGAIN(临时) 当瞬时、其余(EAI_NONAME 等永久) 否决
    （对齐 Midscene 的 EAI_AGAIN 白名单，保两个引擎对 DNS 临时抖动恢复力对称，ADR 0028）。
    boto `ClientError` 按错误码/HTTP 状态码细分（节流/5xx 瞬时、4xx/ValidationException 永久，见 _is_transient_client_error）。

    **遍历异常链**（__cause__/__context__）：Nova/boto SDK 常把底层瞬时错包成自有异常（如 NovaAct 进入阶段：
    nova-act 的 ClientError 先被 SDK 翻成自有错误类、再被包成 StartFailed；Playwright 侧的失败先后被包成两层 StartFailed），
    只看最外层会漏判——任一层命中白名单即判瞬时（用 id 集防环）。

    **connecting=True（仅建连阶段传，ADR 0028）**：额外把 Playwright `TargetClosedError`
    （`CDPSession.send: Target ... has been closed`）判瞬时。它是 CDP/websocket 连接被网络断掉后的
    **下游症状**异常——Playwright 把底层 socket 故障吞掉、只抛这个不继承 OSError/__cause__ 为 None 的“干净”异常，
    白名单无从穿透（实际运行复现：会话已起、NovaAct 进入阶段撞网络断）。因它语义模糊
    （网络断/会话正常关/浏览器真崩同报一句），**只在建连阶段认**（scope_started 未 emit、act 无副作用、重试安全，
    是已有重试域的物理边界）；act 中途（connecting=False）不认，守“拿不准→不归 network”铁律。
    """
    transient: tuple[type[BaseException], ...] = (
        ssl.SSLError, ConnectionError, TimeoutError, socket.timeout,
        EndpointConnectionError, ConnectionClosedError, ConnectTimeoutError, ReadTimeoutError, ProtocolError,
    )
    _pw_closed_by_name = False
    if connecting:  # 建连阶段额外认 Playwright 连接被关（下游症状，见 docstring）
        # 精确匹配 TargetClosedError（不用其基类 Error——那会把参数错/协议错等永久错也当瞬时，违背不宽兜底）。
        # 私有路径 _impl._errors（sync_api 未顶层导出它）；导入失败则按类名兜底（防 SDK 版本挪位）。
        try:
            from playwright._impl._errors import TargetClosedError as _PWClosed
            transient += (_PWClosed,)
        except ImportError:
            _pw_closed_by_name = True

    seen: set[int] = set()
    cur: BaseException | None = e
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, socket.gaierror):
            # DNS 解析失败：按 errno 细分（gaierror 同时覆盖临时与永久，不能一律否决）——
            # EAI_AGAIN(临时，可重试，对齐 Midscene 的 EAI_AGAIN 白名单) → 瞬时；其余(EAI_NONAME 等永久) 否决。
            return cur.args[0] == socket.EAI_AGAIN if cur.args else False
        if _is_transient_client_error(cur):  # boto ClientError 节流/5xx（AgentCore 起会话瞬时故障，ADR 0028）
            return True
        if isinstance(cur, transient):
            return True
        if _pw_closed_by_name and type(cur).__name__ == "TargetClosedError":
            # 按名兜底也须在**链内**判（真实包装链里 TargetClosedError 外面还包着两层 StartFailed，
            # 最外层不是它——曾只查最外层 e，兜底形同虚设：私有路径一挪位建连 CDP 断连即误判 engine_error 不重试）。
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _error_text(e: BaseException) -> str:
    """异常 → 一行「类型: 信息」，作 step_done 的 message 与 evidence 的 act.error（ADR 0042 决策三/决策一）。

    Nova SDK 异常的 str() 是多行 repr（`ActTimeoutError(\n message = …\n metadata = ActMetadata(…)\n)` 再拖一段
    反馈链接），整段进 message 会把 run 文本 / explain / jobs json 的「原因」撑成十几行——实际运行暴露。SDK 异常带
    `.message`（一句可读的错误说明），按 `_one_line` 处理后不是空串时取它，否则取 str() 按同一规则压成的一行。message 是一句原因、
    不是堆栈，完整对象在 worker 日志里。

    类名可以带空白与换行（用 type() 建的异常类），拼进前缀之前同样按一行化规则取全部行、不截断地折成一行；折成空串时按没有类型
    处理：只留信息，信息也为空时写 `Error`（与 Midscene 的 errorText 同一规则）。这里只处理显示的文字，异常分类照旧按异常本身判断。
    """
    msg = getattr(e, "message", None)
    first = (_one_line(msg) if isinstance(msg, str) else "") or _one_line(str(e))
    name = _one_line(type(e).__name__, None, lines="all")
    if not name:
        return first or "Error"
    return f"{name}: {first}" if first else name


# 一行化规则的空白字符集 W（ADR 0042 决策一「一行化规则」）：Python isspace 集合与 JS `\s` 集合之并，与 Midscene
# lib/error-text.mts 的字符类逐字相同。行与空白都不用语言缺省：splitlines 多认 U+000B、U+0085、U+2028 等作行分隔，
# isspace 与 JS 的 `\s` 各有对方没有的字符，按缺省写的两侧对同一段文本给出不同的一行。
_ONE_LINE_W = r"[\x09-\x0d\x1c-\x20\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]"
_ONE_LINE_BREAK = re.compile(r"\r\n|\r|\n")
_ONE_LINE_W_RUN = re.compile(_ONE_LINE_W + "+")
_ONE_LINE_W_ONLY = re.compile(_ONE_LINE_W + "*")


def _one_line(text: str, limit: int | None = 300, *, lines: Literal["first", "all"] = "first") -> str:
    """多行文本 → 一行原因；`_error_text`、注册表层面的 error 消息与确定性断言的说明共用（ADR 0042 决策一「一行化规则」四步）。

    先对整段原文脱敏；分行只认 CR、LF 与 CRLF，`lines="first"` 取首个含 W 以外字符的行（没有则为空串），`lines="all"` 不切分、
    整段进下一步；W 的连续段折成一个空格、只去首尾的空格；`limit` 为 None 时不截断，否则按码点取前 `limit` 个，截断恰在词间空格
    之后时去掉末尾的空格。
    """
    # 脱敏在分行、折叠与截断之前：W 里有脱敏停止字符之外的字符（U+0085、U+FEFF 等），先折叠时它们变成空格、令牌的后半段露在
    # 外面；截在 userinfo 中间会丢掉 `@`、让出口处的规则失效（ADR 0042 决策一「一行化规则」第 1 步，ADR 0035 决策 5）
    text = redact_secrets(text)
    if lines == "all":
        picked = text
    else:
        picked = next((ln for ln in _ONE_LINE_BREAK.split(text) if not _ONE_LINE_W_ONLY.fullmatch(ln)), "")
    out = _ONE_LINE_W_RUN.sub(" ", picked).strip(" ")
    if limit is None:
        return out
    out = out[:limit]
    return out[:-1] if out.endswith(" ") else out


def _classify_act_error(e: BaseException) -> str:
    """把 act/act_get 中途异常映射到规范化 errorType（ADR 0024/0028）。优先级：
    网络瞬时 > Nova SDK 异常树（timeout/guardrail/…）> engine_error 兜底。
    **仅诊断分类、不影响重试/恢复**（act 不幂等，恢复仍 defer，ADR 0028）。
    Nova SDK 异常树现成且结构化（act_errors.py），把 timeout/guardrail 从笼统 engine_error 拆出，
    便于排查与未来按类型处置（ADR 0024「errorType 已实现但粗粒度，留待细化」的兑现）。"""
    if _is_transient_network(e):
        return "network_error"
    if isinstance(e, ActTimeoutError):
        return "timeout"
    if isinstance(e, (ActGuardrailsError, ActStateGuardrailError)):
        return "guardrail"
    return "engine_error"  # 其余执行故障（含未细分的 ActError 子类）仍归 engine_error



# 本 worker 支持的测试目标（ADR 0049 决策 1、9）：Nova Act SDK 只驱动 Playwright 浏览器，没有设备路径，故只有桌面网页；
# 不带 max_session_s（浏览器会话不施加会话级上限，ADR 0049 决策 2）。**单一来源**：能力自述整条拷出，建会话前的自检
# （ADR 0049 决策 7）也核它，不在自检里另写一份。键名是协议面的 snake_case（ui_kinds），与 Midscene 侧逐字相同。
WORKER_TARGETS: tuple[dict, ...] = ({"device": "desktop", "ui_kinds": ["web"]},)


def _capabilities() -> dict[str, object]:
    """本 worker 的能力声明（`--capabilities` 的 stdout，ADR 0036「5.」）。

    `min_grace_s` 是 grace 硬约束的下限（ADR 0024），取单 act 上界 `ACT_TIMEOUT_S`（组合根注入的
    `NOVA_ACT_TIMEOUT_S`，缺省 120）+ 收尾余量 `NOVA_GRACE_MARGIN_S`（见 `lib/constants.py` 那个常量的
    注释：会话释放 + 截图队列排空，已真容器标定）。**worker 自己算、组合根只查询**（ADR 0024「引擎自报
    下限」）：SIGTERM 落长 act 中途时，协作停要等这一次 in-flight act 有界返回才退出 _run_session 释放会话，
    这两段预算都只有 worker 知道；组合根持任何引擎特定的下限常量都会漂移。
    `deterministic_steps` 是此刻注册表的清单（ADR 0036「2.」）：内建脚手架（模块顶 import 的副作用）+
    `main()` 顶部加载的使用方 step——与实际运行派发用的是同一张表，故复用 `list_registry()`、不另拼一份。
    `model_id` 是这个 worker 起 job 时真会传给 `Workflow(model_id=...)` 的那个 id（`lib/constants.py` 的
    MODEL_ID：缺省锁定的 GA 版本，或 env `NOVA_MODEL_ID` 的 opt-in 覆盖值——见 ADR 0004「模型版本选择策略」）。
    **同一个常量、不另写字面量**：自述与实际运行必须报同一个值，否则「doctor 显示的模型」就成了第二事实源。
    `targets` 是本 worker 支持的测试目标（ADR 0049 决策 1；单一来源 `WORKER_TARGETS`，建会话前的自检也核它）。
    加键不加入口（如将来的 browser 后端能力）——故返回 dict、消费侧按键取；`run` 的前置检查因此只需
    spawn 一次，同一份自述同时给出「steps 加载成功 / 清单 / grace 下限 / 目标 / 模型」（ADR 0036「5.」）。
    """
    return {
        "schema_version": WORKER_PROTOCOL_VERSION,  # 协议版本一个数、两个方向各带（ADR 0024）
        "engine": _evidence.ENGINE,  # 与 evidence 里报的引擎名同源，不另写字面量
        "min_grace_s": ACT_TIMEOUT_S + NOVA_GRACE_MARGIN_S,
        "targets": [{**t, "ui_kinds": list(t["ui_kinds"])} for t in WORKER_TARGETS],  # ADR 0049 决策 1（与 Midscene 侧同样整条拷出）
        "deterministic_steps": _deterministic.list_registry(),  # 同一张注册表（ADR 0036「2.」真值单一）
        "model_id": MODEL_ID,  # 与下面 Workflow(model_id=...) 同一常量（ADR 0004「模型版本选择策略」）
        SESSION_WARMUP_KEY: True,  # 支持隧道会话预热（ADR 0051 决策 13；0049 决策 1）：本机 --expose-local 的执行前预检据此放行
    }


def main() -> int:
    # 写出的文本一律按 UTF-8、不随本机的编码（lib/output_encoding.py；ADR 0037 决策 7「标准 JSON」条）：三种模式共用的最早一处，先于
    # 下面任何一条输出，含未捕获异常的出口与加载使用方 steps 时的诊断。在这之前只有模块导入期的失败，由解释器按缺省的写法写出。
    write_utf8_output()
    # fatal 出口先于下面的一切（ADR 0035 决策 5 的出口清单）：之后任何未捕获异常的 traceback 都经脱敏再写 stderr。装在这里而不是包入口，
    # 是因为 python -m、console script 与直接运行本模块三条入口都经 main()；与下面装信号处理一样，是本进程级的设置。
    sys.excepthook = _redacting_excepthook
    # 使用方确定性 step 目录（ADR 0037 决策 4）：内建脚手架已在模块顶 import 期注册完，这里把使用方的叠上去。
    # 位置是**契约的一部分**：先于下面任何一条路径（job 模式 / 两个非 job 入口 --capabilities 自述 /
    # --match-steps 查询），故自述报的注册表与实际运行派发用的是同一张表（ADR 0036「真值单一」不因定制而破）；
    # `--capabilities` 同样在这之后，故 steps 加载失败在它上面也 fail-loud（ADR 0037 决策 4）。
    # worker 只认 env、不解析约定（目录取哪个值、写进 definition 全在组合根，见 `user_steps` 模块文档）。
    # 加载失败 fail-loud（绝不静默跳过——跳过意味着把确定性 step 静默换成 AI catch-all、run 可能假「通过」）。
    steps_dir = os.environ.get("GHERKAI_STEPS_DIR")
    try:
        loaded = load_user_steps(steps_dir)
    except UserStepsError as e:
        log(f"worker: {e}")
        return EX_STEPS_LOAD
    if loaded:
        # 一行 stderr 确认「目录被读到了、读了几个文件」（与 Midscene worker 的 user-steps 诊断行措辞一致）：
        # 「写了 steps 却全走 AI」的头号原因是目录没被注入，没这行使用方分不清是没读到还是没命中。
        log(f"worker: 已加载使用方 steps {len(loaded)} 个文件（{steps_dir}）")

    # 批量 match 查询（ADR 0036「4.」，plan 命中标注）：stdin 是一个 JSON 数组（读到 EOF 为止），每项为 `{keyword, text}`
    # （keyword 为 null 时不核对关键字）。stdout 输出逐条命中结果。匹配语义留在 worker（CLI 零复刻）；不建会话、零 AWS。
    # 读的是 stdin 的原始字节，解码、文本预检与解析和 job 行同一读法（见 match_query）：解释器的文本流按区域设置解码，POSIX 区域设置
    # 下会把不是 UTF-8 的字节换成代理码元放行。输入不是 UTF-8 文本、超出文本预检的上限、不是 JSON 或条目形状不合，都是输入不合本
    # worker 的协议版本的形态：在这里显式捕获、stderr 写一句只陈述事实的产品语言并以非零退出、stdout 不出结果——不交给上面的
    # excepthook（那条出口会写出回溯）。
    if "--match-steps" in sys.argv:
        try:
            probes = _deterministic.match_query(sys.stdin.buffer.read())
        except _deterministic.MatchInputError:
            log(f"worker: {_deterministic.MATCH_INPUT_MISMATCH}")
            return EX_MATCH_INPUT
        print(json.dumps(probes, ensure_ascii=False))
        return 0
    # 引擎能力自述（ADR 0036「5.」，唯一的自述入口）：不建会话、不读 stdin、零费用。确定性清单是本对象的
    # `deterministic_steps` 键，**没有 `--list-deterministic` 别名**（加键不加入口，见 ADR 0036「5.」）——
    # 落到这里之下即 job 模式，认不出的 flag 会去读 stdin、不会静默给出半份自述。
    if "--capabilities" in sys.argv:
        print(json.dumps(_capabilities(), ensure_ascii=False))
        return 0

    # flag-only handler 装在 job 模式的首句（模块级 _on_signal，SIGTERM/SIGINT 共用，只置 _stop、绝不 raise，
    # ADR 0024）——必须先于 JobSource.read()：S3 态下 read 含一次网络往返，曾装在其后，窗口内 SIGTERM 走
    # 默认处置直接杀进程（非 0 退出）→ adapter 误归 engine_error（ADR 0024 已根治场景的残余窗口）。
    # （上面的 steps 加载在此之前、仍走默认处置：那段是纯本机文件 import、无会话无网络，被杀不泄漏也不误归因。）
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)  # Ctrl-C 也走 flag-only（原走默认 KeyboardInterrupt 同样撞 greenlet）
    _start_parent_watchdog()  # 所属进程消失视同 SIGTERM（ADR 0024）：与信号处理器同一时点装上，读 job 期间的窗口同样覆盖

    # I/O 边缘可注入接口（ADR 0024）：job 入口 / 事件出口从内联收进 lib 组件，subprocess 态即读 stdin、写 EVENTS_FD。
    line = JobSource.from_env().read()
    if _stop.is_set():
        log(f"worker: signal {_stop_signum} received before job start, cooperative stop")
        return 0  # 读 job 期间已收到停止信号（对齐 _run_session 顶的检查）：零事件、正常退出，core 判 error 不误归因
    sink = EventSink.from_env(log=log)  # main 级单例（对称 _uploader）；作参数注入 _run_scenario/_run_step。说明被截断时的原文经 log 写出
    # 建会话前的自检（ADR 0049 决策 7；ADR 0024「worker 协议版本与 job 行的键」）是读 job 行的唯一入口：原始字节解码之后先过文本预检
    # （嵌套层数与数字长度的上限），再读成 JSON 对象，先核 schemaVersion、后核 job 行的形态（必有键、取值、整数按字面量），最后用与
    # 能力自述同一份 WORKER_TARGETS 核对目标与 job 墙钟预算（worker 不按 timeoutS 计时、不自停；除这里的自检外，它只用来设定浏览器
    # 会话的存活上限，见 browser_session_timeout_s）。
    # 别的版本写出的 job 行连 scope / scenarios 的形状都不保证，所以主流程只读通过了自检的 job。不满足即按执行前失败的统一规则
    # （ADR 0051 决策 4）发 scope_done{status: error, errorType: precheck_failed}、不发 scope_started、不建会话、以 0 退出——零会话费用；
    # core 据此合成 SKIPPED 明细并按 scope 级 error 判定。scopeId 读不出时记 unknown（与 Midscene 侧同一兜底）。
    checked = precheck_job(line, WORKER_TARGETS)
    if isinstance(checked, Refusal):
        log(f"worker: precheck failed — {checked.message}")
        sink.emit({"type": "scope_done", "scopeId": checked.scope_id, "status": "error", "errorType": "precheck_failed",
                   "message": checked.message})
        return 0
    job = checked
    scope = job["scope"]
    scenarios = job["scenarios"]
    # definition 完整性判据（ADR 0035「边界与不变量」；ADR 0051 决策 13）：隧道模式下额外请求头与会话预热地址成对下发——收到请求头却没有
    # 预热地址，是后端丢了要到达 worker 的字段（数据版本相同时，版本比对发现不了这种缺失，这里是 worker 一侧的最后一道），按执行前失败发
    # scope_done{precheck_failed}、不建会话、零会话费用；说明只陈述事实。
    warmup_url = os.environ.get(SESSION_WARMUP_URL_ENV) or None
    extra_headers = os.environ.get(EXTRA_HTTP_HEADERS_ENV) or None  # 完整性判据与下方会话里的注入读同一个值
    if extra_headers and not warmup_url:
        log(f"worker: precheck failed — {INCOMPLETE_DEFINITION_MESSAGE}")
        sink.emit({"type": "scope_done", "scopeId": scope["id"], "status": "error", "errorType": "precheck_failed",
                   "message": INCOMPLETE_DEFINITION_MESSAGE})
        return 0
    # 浏览器会话的请求名带本次运行的编号（ADR 0051 决策 4）。缺失是起 worker 一方的装配错误：在建会话之前报出、以 1 退出、不发事件；
    # 放在自检之后，执行前被拒的 job 不需要它。
    run_id = os.environ.get(RUN_ID_ENV)
    if not run_id:
        log(f"worker: {MISSING_RUN_ID_MESSAGE}")
        return 1
    # AI 断言投票次数（ADR 0014/0024）：可省键，缺省（键不在或为 null）读作 1，表示单次判定；给出时是 1 到 5 的整数（自检已核）
    votes_n = job.get("assertionVotes")
    if votes_n is None:
        votes_n = 1
    session_id = None  # AgentCore 浏览器会话 id（血缘，进 scope_started / scope_done；ADR 0051 决策 4 对 sessionId 的定义）
    nova_session_id = None  # Nova Act 服务侧的会话 id：只用于定位 SDK 落盘的 session_summary.json（路径按它拼）
    warmup_failure: _warmup.WarmupFailure | None = None  # 会话预热的归因（ADR 0051 决策 13）：非 None 即不发 scope_started、经 scope_done 传递
    release_error: BaseException | None = None  # 释放阶段（关 NovaAct 连接、Stop AgentCore 会话）抛出的异常：只记录、不冒泡、不清零，让退出码为 1
    network_exhausted = False  # 建连重试耗尽（ADR 0028）：置位 + 正常退出 with → return EX_WORKER_NETWORK

    ensure_workflow_definition(WORKFLOW_DEF, region=REGION, description="Nova Act worker")
    wf = Workflow(model_id=MODEL_ID, boto_session_kwargs={"region_name": REGION}, workflow_definition_name=WORKFLOW_DEF)
    # 建连重试状态（ADR 0028）：started 一旦 True（会话已起、即将 emit scope_started，在 emit 之前置位），
    # 任何后续异常都不再当「可重试建连失败」——act 已可能执行、有副作用，绝不重试。
    started = False

    def _run_session(attempt: int) -> None:
        """建连 + 执行完所有 scenarios（`attempt` 是建连重试循环的序号，从 0 起）。建连段异常可被外层重试；从 emit scope_started 起不可。

        停止（_stop）在此协作式生效：scope_started 之前与 scenario 循环顶检测 → 正常 return 出本函数 → with 退出释放会话（ADR 0024
        flag-only，不靠异常穿透）。会话的建立与释放全在 _BrowserSession 里（Start → 发 session_opened → 取连接头 → 进 NovaAct；
        关 NovaAct → Stop 套预算 → 发 session_closed），释放失败只记进它的 release_errors、不冒泡、不进建连重试判定；本函数只管
        scope 的执行次序。
        """
        nonlocal session_id, nova_session_id, started, warmup_failure, release_error
        session_id = None  # 只算本次 attempt 建起的会话（血缘进 scope_started / scope_done）
        if _stop.is_set():
            return  # 建连前已收到停止信号（含建连早期 SIGTERM——Workflow() 构造期到达，见 ADR 0024）→ 正常退出、不建连
        # 每次 Start 一个新的尝试序号（从 1 起，与日志里的 attempt 编号一致）：同名会话可以并行存在，序号是名字的一部分（ADR 0051 决策 3）
        browser = _BrowserSession(region=REGION, logs_dir=_nova_logs_dir(), sink=sink, scope_id=scope["id"],
                                  request_name=session_request_name(run_id, scope["id"], attempt + 1),
                                  session_timeout_s=browser_session_timeout_s(job.get("timeoutS")))
        try:
            with browser as nova:  # Start 之前失败 → 建连域异常、可重试；Start 之后失败 → 先释放再抛
                session_id, nova_session_id = browser.session_id, browser.nova_session_id
                # 额外请求头（ADR 0035，如 ngrok-skip-browser-warning）：组合根经 env 注入，context 级
                # 对所有请求（含 SDK 之后新开的 page）生效。纯 CDP 命令、无回调——不触碰 SDK 的
                # route/greenlet 面（nova.page 是 SDK 公开属性，_DeterministicCtx 同源用法）。
                if extra_headers:
                    nova.page.context.set_extra_http_headers(json.loads(extra_headers))
                # 隧道会话预热（ADR 0051 决策 13）：第一个 scenario 之前导航预热地址一次换会话 cookie，不按 scenario 重做。失败不发
                # scope_started、正常 return 让 with 退出释放会话，归因经 scope_done 传递（见 main 尾）；预热自己吞掉导航异常、
                # 不进外层的建连重试域、不退 EX_WORKER_NETWORK（ADR 0028 分类红线）。
                if warmup_url:
                    try:
                        warmup_failure = _warmup.warmup_session(nova.page, warmup_url, log=log, sleep=_stop.wait, stop=_stop.is_set)
                    except _warmup.WarmupStopped:
                        return  # 停止信号（ADR 0024 flag-only）：正常 return 释放会话，main 尾按 _stop 走停止路径
                    if warmup_failure is not None:
                        log(f"worker: tunnel warmup failed — {warmup_failure.error_type}: {warmup_failure.message}")
                        return
                    log("worker: tunnel warmup ready")  # 就绪也留一行：真实执行的核对与排障都要看得见预热发生过（离开预热页在 warmup_session 内）
                # 停止信号在建 NovaAct 连接、设置请求头或预热期间到达：不发 scope_started（它表示被测对象已就绪、下一事件是首个
                # scenario_started，ADR 0051 决策 4），正常 return 让 with 退出释放会话并发 session_closed
                if _stop.is_set():
                    return
                # 血缘已在 Start 返回时随 session_opened 先行回传；scope_started 带执行所用的会话 id（ADR 0051 决策 4、ADR 0024
                # sessionId 条）——超时/SIGTERM 中途打断时 scope_done 不会 emit，core 仍从这两条事件取到血缘。
                # started 先于 emit 置位（ADR 0028）：emit 自身抛错时结果不确定（DDB 写入可能已在服务端提交、只是读超时），按已越过
                # 重试域边界处理、不进建连重试——否则事件通道的故障会被判成瞬时网络错，再建一个计费会话，还可能发出第二条 scope_started。
                started = True  # 越过此点表示会话已起、act 即将执行，退出建连重试域（ADR 0028）
                sink.emit({"type": "scope_started", "scopeId": scope["id"], "sessionId": session_id})  # 三级时长起点
                # scope 内串行执行 scenarios，共享同一会话（ADR 0019/0024）
                for sc in scenarios:
                    if _stop.is_set():
                        return  # 停止信号（ADR 0024 flag-only）：正常 return 出本函数 → with 退出释放会话
                    sid = sc["id"]
                    sink.emit({"type": "scenario_started", "scenarioId": sid})
                    # trajectory 现由每个 _run_step 挂进各自 step_done 的 step 级 reportRefs（ADR 0027 下沉）——
                    # 不再在 scenario 级聚合；scenario_done 不带 reportRefs（协议字段保留、向后兼容）。
                    # scope 内 step 短路（上游 error 跳过后续、发 step_skipped，ADR 0031 决定六）在 _run_scenario 内。
                    # scope_id 透传到 step：evidence 的头里带它（文件自包含，ADR 0042 决策一）
                    statuses, completed = _run_scenario(nova, sid, sc["steps"], votes_n, sink, scope_id=scope["id"])
                    # scenario_done 出口 + 中止护栏（模块级 _emit_scenario_done_unless_stopped，供单测直驱）：判据是 scenario
                    # 是否完整执行。未完成时不 emit（部分 statuses 会算出假 passed）；已完成时照常 emit，即使停止标志已置位。
                    # 返回 True（未完成，或已完成而停止标志已置位）即停本 session。
                    if _emit_scenario_done_unless_stopped(sink, sid, statuses, completed):
                        return
        except _StartUnresolved:
            return  # 停止信号到达时 Start 仍未返回：attempted 事件已发、已记为释放失败；main 尾按 _stop 走停止路径（退出码 1）
        except _StoppedAfterStart:
            return  # Start 返回后停止已置位：会话已释放、session_closed 已发；main 尾按 _stop 走停止路径（退出码按释放结果取 0 或 1）
        finally:
            if browser.release_errors and release_error is None:
                release_error = browser.release_errors[0]  # 释放失败只让退出码为 1，不清零（ADR 0051 决策 5）

    with _WorkflowGuard(wf):
        outer = get_current_workflow()
        set_current_workflow(wf)
        try:
            # 建连重试循环（ADR 0028）：仅裹建连段；emit scope_started 之前即置 started=True，此后不再重试。
            # 每次 attempt 用全新的 _BrowserSession（BrowserClient / NovaAct），它的退出清掉本次部分建起的会话、为它发 session_closed
            # （丢弃的 attempt 确认停止后不影响退出码，没能确认即退出码 1，ADR 0051 决策 4）。
            for attempt in range(_CONNECT_ATTEMPTS):
                if _stop.is_set():
                    break  # 停止信号（ADR 0024 flag-only）：不再重试建连 → 走下方的停止路径（退出码按释放结果取 0 或 1）
                try:
                    _run_session(attempt)
                    break  # 成功（运行结束，或 _run_session 内因 _stop 协作式 return）
                except Exception as e:  # noqa: BLE001  建连域或 body 的异常（释放异常不会到这里：_run_session 只记录它们）
                    # connecting=True：本分支即建连域（started=True 时下句直接 raise，走不到判定），
                    # 故额外认 Playwright TargetClosedError（连接被网络断的下游症状，ADR 0028）。
                    if started or not _is_transient_network(e, connecting=True):
                        raise  # 会话已起 / 非瞬时网络错 → 不重试，原样冒泡
                    if attempt >= _CONNECT_ATTEMPTS - 1:
                        log(f"worker: 建连重试耗尽（{attempt + 1} 次），网络/SSL 瞬时故障：{e}")
                        network_exhausted = True  # 置位 + 跳出 → 正常退出 with 后 return EX_WORKER_NETWORK（不 raise 穿透）
                        break
                    log(f"worker: 建连失败（attempt {attempt + 1}），退避后重试：{e}")
                    # 手写退避（ADR 0028 + 0024 flag-only）：_backoff_interrupted 用 _stop.wait，收到信号即唤醒。
                    if _backoff_interrupted(attempt):
                        break  # 退避中收到停止信号 → 不再重连
        except BaseException:
            # 异常退出路径（ADR 0042 决策一第三条）：AgentCore 会话已在 _run_session 内随 _BrowserSession 的退出释放
            # （先关 NovaAct 连接、再 Stop AgentCore 会话；最外层 with wf 仍在栈上、与会话无关），此处
            # 只给在途截图同一份有界预算再传一把（best-effort，不改变冒泡的异常与退出码）。
            _drain_evidence_uploads(EVIDENCE_DRAIN_EXIT_S, flush_follows=False)
            raise
        finally:
            set_current_workflow(outer)

    # 停止信号（ADR 0024 flag-only）：_run_session 已退出（_BrowserSession 释放了会话、发了 session_closed）。协作式退出：不发送 scope_done、
    # 不 flush，退出码按释放结果取 0 或 1（Start 在途未返回而发了 attempted 事件时同样是 1，ADR 0051 决策 5）。
    if _stop.is_set():
        log(f"worker: signal {_stop_signum} received, cooperative stop — session shutdown complete")
        _drain_evidence_uploads(EVIDENCE_DRAIN_EXIT_S, flush_follows=False)  # 会话已释放，再给在途截图一小段有界预算（ADR 0042 决策一）
        return 1 if release_error is not None else 0  # 停止路径同样让释放失败可观测（ADR 0051 决策 5：退出码 1 表示有会话未确认停止）
    if network_exhausted:
        # 建连重试耗尽（ADR 0028）：会话已释放，各 attempt 的会话事件已随各自的释放发出。以网络专用退出码退出，core 据此记
        # network_error。不发送 scope_done。
        # 某次 attempt 的释放失败优先于网络分类（ADR 0028：泄漏可观测性压过网络分类）——退出码 1，core 记 error、不按网络重试。
        if release_error is not None:
            log("worker: connect retries exhausted, but a session release failed earlier — exiting with code 1")
        else:
            log("worker: connect retries exhausted, exiting with network code")
        _drain_evidence_uploads(EVIDENCE_DRAIN_EXIT_S, flush_follows=False)  # 同上（这条路径多半也传不动，有界即可）
        return 1 if release_error is not None else EX_WORKER_NETWORK
    if warmup_failure is not None:
        # 会话预热失败（ADR 0051 决策 13、决策 4）：会话已随 _BrowserSession 退出释放、session_closed 已发；按执行前失败发 scope 级 error、
        # 以 0 退出（释放 → session_closed → scope_done，ADR 0051 决策 5 桌面执行前失败的次序）。
        sink.emit({"type": "scope_done", "scopeId": scope["id"], "sessionId": session_id, "status": "error",
                   "errorType": warmup_failure.error_type, "message": warmup_failure.message})
        return 1 if release_error is not None else 0  # 释放失败让退出码为 1（桌面靠它让泄漏可观测）

    # scope 级 reportRef：Nova SDK 落的 session_summary.json（session_id/time_worked_s/act_count 等）作
    # kind=summary（引擎特有富信息载体、非人看报告，经不透明指针给 agent，ADR 0027）。SDK 把它落在
    # NOVA_LOGS_DIR/<Nova Act 会话 id>/session_summary.json（多拼一层以 Nova Act 会话 id 命名的子目录，不是血缘用的 AgentCore id），且仅 act_count>0 时写——
    # 故文件存在才带（纯确定性/零耗时 scope 不写）。用 os.environ 重取 base（logs_dir 是 _run_session 局部）。
    scope_refs: list[dict] = []
    base = None if _no_artifacts() else os.environ.get("NOVA_LOGS_DIR")
    if base and nova_session_id:
        summary = os.path.abspath(os.path.join(base, nova_session_id, "session_summary.json"))
        if os.path.exists(summary):
            # ref 经 uploader：cloud 上传 S3+删本地报 s3://，local no-op 报 file://（ADR 0029）。
            # **scope 级 summary 上传 best-effort：失败吞+log、不带 summary ref、不拖垮 scope_done**（ADR 0032）——
            # session_summary 是"锦上添花的数字汇总"（引擎特有富信息、非人看报告，ADR 0027），此刻 scope 判定
            # 已 emit 完，不该因它上传失败（多为 S3 网络瞬时）把已执行完的 scope 拖成裸 traceback/engine_error。
            # 对齐同文件提前上传/flush 的 best-effort。**与 step 内 trajectory 的强保证不同**：trajectory 是判定现场
            # 证据（`to_report_ref` 失败抛、可观测）、summary 只是数字汇总，故此处降级、不动 to_report_ref 本身。
            try:
                scope_refs.append({"kind": "summary", "ref": _get_uploader().to_report_ref(summary), "label": "Nova session summary"})
            except Exception as e:  # noqa: BLE001
                log(f"引擎会话汇总未能上传（不影响判定与报告，报告里少一个汇总链接）：{type(e).__name__}: {e}")
    ev = {"type": "scope_done", "scopeId": scope["id"], "sessionId": session_id}
    if scope_refs:
        ev["reportRefs"] = scope_refs
    sink.emit(ev)
    # scope 末：整目录 flush 剩余产物（trajectory .json / log 等，已实时传的 reportRef 文件跳过）+ 全成功删本地
    # （ADR 0029）。no-op（local/未注入落点）时直接返回、不碰本地。仅正常完成路径走到此；停止信号/网络耗尽的
    # 提前 return（见上）不 flush——中断产物保留本地（见 ADR 0028）。
    if base:
        # 先排空后台截图队列（ADR 0042 决策一：flush 只兜漏网的、已传的按已传集合跳过），再整目录 flush。
        _drain_evidence_uploads(EVIDENCE_DRAIN_SCOPE_END_S, flush_follows=True)
        _get_uploader().flush_and_cleanup(base)
    return 1 if release_error is not None else 0  # 正常路径的释放失败同样以退出码 1 暴露（判定已 emit；对称 Midscene 的 cleanupFailed）


if __name__ == "__main__":
    sys.exit(main())
