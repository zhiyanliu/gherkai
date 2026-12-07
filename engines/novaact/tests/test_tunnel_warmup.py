"""隧道会话预热（ADR 0051 决策 13；ADR 0035「边界与不变量」）——Nova worker 侧。

纯逻辑部分（三种可见结果的归因、有界重试）用假 page 覆盖；main 级从 worker 的入口执行、用假会话驱动，验「完整性判据在建会话之前」
「预热在 scope_started 之前」「失败经 scope_done 传递、会话已释放、不退 EX_WORKER_NETWORK」。真边界（AgentCore 浏览器上 Set-Cookie 真写进
cookie 库、业务请求真带上）在跳板机上真实执行核对。
"""
from __future__ import annotations

import io
import json
import signal
import sys
from pathlib import Path

import pytest

from gherkai_worker_novaact import run_scope as rs
from gherkai_worker_novaact.lib import constants as C
from gherkai_worker_novaact.lib import tunnel_warmup as W
from gherkai_worker_novaact.lib.event_sink import EventSink

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "cli" / "tests"))
from _exits import (Exit, Raised, WorkerExit, json_lines, main_exit, novaact_worker_exit, outcome, process_exit,  # noqa: E402
                    typed, worker_env)

FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "tunnel-warmup.json"
WARMUP_URL = "https://t.ngrok-free.app/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=" + "a" * 32

# 预热被拒的两句（与 engines/fixtures/tunnel-warmup.json 的 messages 相同）：令牌被拒与会话 cookie 没有通过校验
_AUTH_REQUIRED = ("隧道会话预热被拒绝：访问令牌或会话 cookie 不被边缘节点接受——后端与命令行工具的隧道配置不一致，或隧道已重建；"
                  "请核对隧道配置后重新提交这次运行")
_DENIED = ("隧道会话预热被拒绝：边缘节点没有收到有效的隧道会话 cookie——浏览器可能没有保存或没有带上它，或隧道在预热期间重建；"
           "请确认隧道仍在、浏览器允许安全 cookie，必要时换浏览器或设备后重新提交")


def test_edge_contract_constants_match_the_cross_language_fixture():
    fx = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert C.WARMUP_TITLES == fx["titles"]
    assert (C.SESSION_WARMUP_URL_ENV, C.EXTRA_HTTP_HEADERS_ENV, C.SESSION_WARMUP_KEY) == (fx["env"]["warmup_url"], fx["env"]["extra_http_headers"], fx["capability_key"])
    # 四条产品语言的消息也同源：两个 worker 对同一种失败给同一句话（排障文档只写一遍）
    assert (C.INCOMPLETE_DEFINITION_MESSAGE, C.WARMUP_AUTH_REQUIRED_MESSAGE, C.WARMUP_DENIED_MESSAGE, C.WARMUP_ERROR_MESSAGE) == (
        fx["messages"]["incomplete_definition"], fx["messages"]["auth_required"], fx["messages"]["denied"],
        fx["messages"]["error_template"])
    assert len(fx["messages"]) == 4  # fixture 多出一句而 worker 没跟上时这条断言失败
    # 两个 worker 都等于夹具，这里核一次即覆盖两侧：处置照 ADR 0051 决策 4 的归因表，不引使用者去对齐版本（ADR 0037 决策 7 总则 2）
    assert not [m for m in fx["messages"].values() if "版本" in m]


def test_official_event_sample_carries_the_actual_warmup_message(driven, monkeypatch):
    """core 的官方事件样本里会话预热失败那一条取本 worker 主流程实际发出的事件：以预热页标题 DENIED 标记（会话 cookie 没有通过校验）
    驱动 main()，事件经真实的事件出口写到标准输出。main() 以 0 结束，整份标准输出与样本的三行（session_opened、session_closed、
    scope_done）逐行相同，只有 scopeId 与会话 id 换成这一次的值；标准错误恰是会话建起的两行与预热失败的一行，DENIED 那一句在测试里写出。
    预热的说明改了而样本没跟上、或主流程写进事件的不是那一句时这条失败，core 的协议核对与 CLI 的字段变异护栏才不会读着 worker 早已不再
    写出的句子。"""
    trace, box = driven
    box["page"] = _FakePage([200], ["gherkai-tunnel-denied"])
    monkeypatch.setenv(C.EXTRA_HTTP_HEADERS_ENV, '{"ngrok-skip-browser-warning": "1"}')
    monkeypatch.setenv(C.SESSION_WARMUP_URL_ENV, WARMUP_URL)
    got = _main()
    samples = json.loads((Path(__file__).resolve().parents[3] / "core" / "tests" / "fixtures" / "official_worker_events.json")
                         .read_text(encoding="utf-8"))
    seq = next(s for s in samples["sequences"] if s["name"] == "novaact-warmup-failed")
    # 样本的 job 是 scope tunnel、会话 01JD3V9H8G7F6D5S4A3Q2W1E0R；这一次的 job 是 scope x、假会话 sess-fake
    expected = "".join(entry["line"].replace('"scopeId": "tunnel"', '"scopeId": "x"').replace("01JD3V9H8G7F6D5S4A3Q2W1E0R", "sess-fake") + "\n"
                       for entry in seq["lines"])
    assert (got, trace) == (
        Exit(0, expected, _SESSION_LOGS + f"worker: tunnel warmup failed — precheck_failed: {_DENIED}\n"), _WARMUP_FAILED_TRACE)


class _Resp:
    def __init__(self, status):
        self.status = status


class _FakePage:
    """每次 goto 按序给出一个结果（int 状态码 / None / 异常实例）；title 按序给出，最后一个值一直保持。"""

    def __init__(self, statuses, titles):
        self._statuses = list(statuses)
        self._titles = list(titles)
        self.gotos: list[str] = []
        self.context = type("Ctx", (), {"set_extra_http_headers": staticmethod(lambda h: None)})()  # 建会话后注额外请求头的面

    def goto(self, url, **kw):
        self.gotos.append(url)
        s = self._statuses.pop(0) if self._statuses else None  # 预热后离开到 about:blank 的那次导航不消耗预设状态
        if isinstance(s, BaseException):
            raise s
        return None if s is None else _Resp(s)

    def title(self):
        if len(self._titles) > 1:
            return self._titles.pop(0)
        return self._titles[0] if self._titles else ""


def _clock():
    """假时钟：每读一次前进 5 秒——等标记的 10 秒预算两次就到。"""
    t = [0.0]

    def monotonic():
        t[0] += 5.0
        return t[0]

    return monotonic


def _warm(page):
    return W.warmup_session(page, WARMUP_URL, log=lambda s: None, sleep=lambda s: None, monotonic=_clock())


def test_ready_marker_is_success_after_one_navigation_then_leaves_the_page():
    page = _FakePage([200], ["gherkai-tunnel-warmup", C.WARMUP_TITLES["ready"]])
    assert _warm(page) is None and page.gotos == [WARMUP_URL, "about:blank"]  # 就绪后离开预热页：令牌不留在当前地址


def test_failing_to_leave_the_warmup_page_only_logs():
    """离开预热页失败只记日志：会话已换到 cookie，判定不受影响（ADR 0051 决策 13）。"""
    lines: list[str] = []

    class _StuckPage(_FakePage):
        def goto(self, url, **kw):
            if url == "about:blank":
                self.gotos.append(url)
                raise ConnectionError("reset")
            return super().goto(url, **kw)

    page = _StuckPage([200], ["gherkai-tunnel-warmup", C.WARMUP_TITLES["ready"]])
    assert (W.warmup_session(page, WARMUP_URL, log=lines.append, sleep=lambda s: None, monotonic=_clock()), page.gotos, lines) == (
        None, [WARMUP_URL, "about:blank"], ["worker: tunnel warmup page could not be left: reset"])


@pytest.mark.parametrize("statuses, titles, message", [
    ([401], ["gherkai-tunnel-auth-required"], _AUTH_REQUIRED),  # 令牌错：预热路径直接 401 页
    ([200], [C.WARMUP_TITLES["auth_required"]], _AUTH_REQUIRED),
    ([200], [C.WARMUP_TITLES["denied"]], _DENIED),               # 会话 cookie 未通过校验：脚本对校验路径得到 401
])
def test_denied_and_auth_required_are_deterministic_rejections_without_retry(statuses, titles, message):
    """两种拒绝都是 precheck_failed、不重试，但各给自己的一句：令牌被拒与会话 cookie 未通过校验的处置不同。"""
    page = _FakePage(statuses, titles)
    assert typed((_warm(page), page.gotos)) == typed((W.WarmupFailure(error_type="precheck_failed", message=message), [WARMUP_URL]))


def test_error_marker_retries_then_ready():
    page = _FakePage([200, 200], [C.WARMUP_TITLES["error"], C.WARMUP_TITLES["ready"]])
    assert _warm(page) is None and page.gotos == [WARMUP_URL, WARMUP_URL, "about:blank"]


def test_navigation_exceptions_are_swallowed_into_engine_error_not_raised():
    """导航抛网络类异常：不向上抛（外层的建连重试域看不到它、不会以退出码 80 收场），有界重试后归 engine_error。"""
    page = _FakePage([ConnectionError("reset"), TimeoutError("slow"), ConnectionError("reset")], [""])
    assert typed((outcome(_warm, page), page.gotos)) == typed((W.WarmupFailure(
        error_type="engine_error",
        message="隧道会话预热未能确认就绪（已尝试 3 次）：预热导航失败：reset——隧道可能已拆除，或浏览器到隧道入口的网络不通；请确认隧道仍在后重新提交"),
        [WARMUP_URL, WARMUP_URL, WARMUP_URL]))


def test_no_marker_within_budget_is_engine_error():
    page = _FakePage([200, 200, 200], ["gherkai-tunnel-warmup"])
    assert typed(_warm(page)) == typed(W.WarmupFailure(
        error_type="engine_error",
        message=("隧道会话预热未能确认就绪（已尝试 3 次）：预热页面在 10 秒内没有给出任何标记（响应状态 200，页面标题 gherkai-tunnel-warmup）"
                 "——隧道可能已拆除，或浏览器到隧道入口的网络不通；请确认隧道仍在后重新提交")))
    # 没有响应对象、空标题：说「未知」「空」，不把 None / 空字符串字面量塞进产品消息
    assert typed(_warm(_FakePage([None, None, None], [""]))) == typed(W.WarmupFailure(
        error_type="engine_error",
        message=("隧道会话预热未能确认就绪（已尝试 3 次）：预热页面在 10 秒内没有给出任何标记（响应状态 未知，页面标题 空）"
                 "——隧道可能已拆除，或浏览器到隧道入口的网络不通；请确认隧道仍在后重新提交")))


def test_stop_signal_interrupts_warmup_before_navigation_and_during_marker_wait():
    """停止信号（ADR 0024 flag-only）：预热的退避与等标记都看 stop，收到即抛 WarmupStopped——不算失败、不发 scope_done。
    预热最坏要一两分钟（3 次导航各 30 秒超时加 10 秒等标记），不能让 SIGTERM 等满它再撞 SIGKILL。"""
    page = _FakePage([200], ["gherkai-tunnel-warmup"])
    got = outcome(W.warmup_session, page, WARMUP_URL, log=lambda s: None, sleep=lambda s: None, monotonic=_clock(), stop=lambda: True)
    assert (got, page.gotos) == (Raised(W.WarmupStopped, ""), [])  # 导航之前就停

    flag = {"stop": False}

    class _StopAfterGoto(_FakePage):
        def goto(self, url, **kw):
            flag["stop"] = True  # 导航期间收到信号
            return super().goto(url, **kw)

    page2 = _StopAfterGoto([200], ["gherkai-tunnel-warmup"])
    got2 = outcome(W.warmup_session, page2, WARMUP_URL, log=lambda s: None, sleep=lambda s: None, monotonic=lambda: 0.0,
                   stop=lambda: flag["stop"])
    assert (got2, page2.gotos) == (Raised(W.WarmupStopped, ""), [WARMUP_URL])  # 等标记的预算远没到（假时钟不动），是停止信号让它退出


def test_stop_signal_during_backoff_is_honored_before_the_next_navigation():
    """退避期间（sleep 即 _stop.wait）收到停止信号：下一次导航之前就抛 WarmupStopped——否则还要再等一次最长 30 秒的导航，
    而且那次若恰好 READY 就会照发 scope_started、直到 scenario 边界才停。"""
    flag = {"stop": False}

    def sleep_then_stop(seconds):
        flag["stop"] = True  # 退避中信号到达（真实里是 _stop.wait 被唤醒后返回）

    page = _FakePage([200, 200], [C.WARMUP_TITLES["error"]])
    got = outcome(W.warmup_session, page, WARMUP_URL, log=lambda s: None, sleep=sleep_then_stop, monotonic=_clock(),
                  stop=lambda: flag["stop"])
    assert (got, page.gotos) == (Raised(W.WarmupStopped, ""), [WARMUP_URL])


# ---- main 级：从 worker 的入口执行，SDK 面换成假会话（对称 test_evidence 的 main_fakes）----

def _traced_sink(trace: list):
    """事件出口的类：真实的 EventSink（driven 去掉了 EVENTS_FD 与 EVENTS_DDB_TABLE，事件与真实进程里一样逐行写到标准输出），每发一条之前
    另在 trace 里记 ("emit", 类型)：用例据此核事件与 SDK 调用的先后。"""

    class _TracedSink(EventSink):
        def emit(self, event):
            trace.append(("emit", event["type"]))
            super().emit(event)

    return _TracedSink


class _FakeWorkflow:
    """SDK 的 Workflow 的替身（给 with wf 用）：进入记 ("workflow_enter",)，退出记 ("workflow_exit", 收到的异常类型)。真实的 Workflow
    进入时向 Nova Act 服务建一次工作流运行、退出时更新它的状态。"""

    def __init__(self, trace):
        self._trace = trace

    def __enter__(self):
        self._trace.append(("workflow_enter",))
        return self

    def __exit__(self, *exc_info):
        self._trace.append(("workflow_exit", exc_info[0]))
        return False


class _FakeBrowserClient:
    """BrowserClient 的替身：构造时收下 region；start 在 trace 里记 ("session_start", region, 关键字参数) 并给出会话 id，stop 记
    ("session_stop",)。box["stop_excs"] / box["ws_headers_excs"] 按调用次序给异常（None 表示成功）；box["start_hook"] 在 start 时调用
    （置停止信号或抛建连失败）。"""

    def __init__(self, trace, box, *, region):
        self._trace, self._box, self._region = trace, box, region
        self.session_id = None
        self.identifier = None

    def start(self, **kw):
        hook = self._box.get("start_hook")
        if hook is not None:
            hook()
        self._trace.append(("session_start", self._region, kw))
        self.identifier, self.session_id = "aws.browser.v1", "sess-fake"
        return self.session_id

    def generate_ws_headers(self):
        excs = self._box.setdefault("ws_headers_excs", [])
        exc = excs.pop(0) if excs else None
        if exc is not None:
            raise exc
        return ("ws://fake", {})

    def stop(self):
        self._trace.append(("session_stop",))
        excs = self._box.setdefault("stop_excs", [])
        exc = excs.pop(0) if excs else None
        if exc is not None:
            raise exc
        self.session_id = self.identifier = None
        return True


class _FakeNovaAct:
    def __init__(self, page, trace, **kw):
        self.page = page
        self._trace = trace
        trace.append(("nova_init",))

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self._trace.append(("nova_exit",))
        return False

    def get_session_id(self):
        return "nova-sess-fake"  # Nova Act 服务侧的 id，只给 SDK 产物目录；血缘用的是 BrowserClient 给的 "sess-fake"


# main() 读的 job（scenarios 空），经标准输入交给它
_JOB = {"schemaVersion": 2, "scope": {"id": "x", "name": "x"}, "scenarios": [], "target": {"device": "desktop", "uiKind": "web"},
        "engine": "novaact", "assertionVotes": 1, "timeoutS": None, "deviceRequest": None}


def _job_line(job: dict) -> bytes:
    """job 行：JobSource 读标准输入的首行字节。"""
    return json.dumps(job, ensure_ascii=False).encode("utf-8") + b"\n"


def _main(job: dict = _JOB):
    """以 job 模式从 worker 的入口执行一次 main()，job 经标准输入交给它；返回整份出口。"""
    return main_exit(rs.main, [], stdin=_job_line(job))


def _desktop_job() -> dict:
    """engines/fixtures/job-lines.json 里的桌面 job（引擎就是 novaact，scope 是 web）。"""
    return json.loads((Path(__file__).resolve().parents[2] / "fixtures" / "job-lines.json").read_text(encoding="utf-8"))["jobs"]["desktop"]


@pytest.fixture
def driven(monkeypatch, tmp_path):
    """main() 的 SDK 面全换成替身：事件经真实的事件出口写到标准输出；Nova Act 控制面的调用（确保工作流定义、构造与进出 Workflow）、
    会话、NovaAct 与预热的进出连同每条事件按先后记进 trace。返回 (trace, box)；box["workflow"] 是构造 Workflow 时交出的替身。"""
    trace: list = []
    box: dict = {"page": _FakePage([200], [C.WARMUP_TITLES["ready"]]), "workflow": _FakeWorkflow(trace)}
    monkeypatch.setattr(rs.signal, "signal", lambda s, h: None)
    monkeypatch.setattr(rs, "ensure_workflow_definition", lambda *a, **k: trace.append(("ensure_workflow_definition", a, k)))

    def workflow(*a, **k):
        trace.append(("workflow", a, k))
        return box["workflow"]

    monkeypatch.setattr(rs, "Workflow", workflow)
    monkeypatch.setattr(rs, "get_current_workflow", lambda: None)
    monkeypatch.setattr(rs, "set_current_workflow", lambda w: None)
    monkeypatch.setattr(rs, "NovaAct", lambda **k: _FakeNovaAct(box["page"], trace, **k))

    box["stop_excs"] = []  # 按次给 Stop 的异常（None 表示成功）；用例按需设置
    monkeypatch.setattr(rs, "BrowserClient", lambda **k: _FakeBrowserClient(trace, box, **k))
    monkeypatch.setattr(rs, "EventSink", _traced_sink(trace))
    real_warmup = W.warmup_session  # 先取真函数再打桩：桩里不能再经模块属性引用（那已是桩自己）

    def stub(page, url, *, log, sleep=None, stop=lambda: False):
        trace.append(("warmup", url, sleep, stop))  # 地址与生产接线一并记下（见 _WARMUP）
        return real_warmup(page, url, log=log, sleep=lambda s: None, monotonic=_clock(), stop=stop)

    monkeypatch.setattr(W, "warmup_session", stub)
    # 模块级的两项状态取全新进程里的初值：收到的信号号（停止那一行日志写它）与产物上传器（按这里的环境重新构造）
    monkeypatch.setattr(rs, "_stop_signum", None)
    monkeypatch.setattr(rs, "_uploader_singleton", None)
    # 模块导入时读环境变量得出的两项取全新进程在这里的环境下的值：region（各包共用的测试环境把 AWS_REGION 定为 us-east-1）与模型 id
    # （不设 NOVA_MODEL_ID 时的锁定值）
    monkeypatch.setattr(rs, "REGION", "us-east-1")
    monkeypatch.setattr(rs, "MODEL_ID", "nova-act-v1.0")
    monkeypatch.setenv("NOVA_LOGS_DIR", str(tmp_path))
    monkeypatch.setenv("RUN_ID", "20260629T141207Z-a3f9c1")  # 起 worker 的一方总会注入它（浏览器会话的请求名要用）
    # 事件经标准输出写出：不注入事件通道的描述符与事件表（注入了即写到那个描述符或 DynamoDB）
    monkeypatch.delenv("EVENTS_FD", raising=False)
    monkeypatch.delenv("EVENTS_DDB_TABLE", raising=False)
    monkeypatch.delenv("ARTIFACT_S3_BUCKET", raising=False)
    monkeypatch.delenv(C.EXTRA_HTTP_HEADERS_ENV, raising=False)
    monkeypatch.delenv(C.SESSION_WARMUP_URL_ENV, raising=False)
    rs._stop.clear()
    yield trace, box
    rs._stop.clear()


def _signal_arrives():
    """停止信号到达：与真实进程里一样经 worker 的信号处理器（记下信号号、置停止标志）。"""
    rs._on_signal(signal.SIGTERM, None)


def _start(attempt: int, scope: str = "x") -> tuple:
    """trace 里的一次 Start：客户端按 driven 固定的 region 构造，Start 只带请求名（没有 profile 配置、用默认浏览器标识，会话从干净状态
    起步，ADR 0028「Nova 会话由 worker 自己持有」）。请求名是 gherkai:<run_id>:<scope_id 的 SHA-256 前 16 位>:<尝试序号>:<scope_id>，
    规则见 test_session_events.py。"""
    scope_hash = {"x": "2d711642b726b044", "web": "4b5e57f6eb2f42b9"}[scope]
    return ("session_start", "us-east-1", {"name": f"gherkai:20260629T141207Z-a3f9c1:{scope_hash}:{attempt}:{scope}"})


# trace 里的一次预热：预热地址，与生产接线——退避与等标记都用 _stop.wait、停止判据是 _stop.is_set，停止信号才能唤醒它（ADR 0024
# flag-only）；绑定方法每次取都是新对象，比较相等而不是同一
_WARMUP = ("warmup", WARMUP_URL, rs._stop.wait, rs._stop.is_set)

# scope x 上的会话事件与 scope 事件（每个建起的会话都有一对会话事件，字段与配对规则见 test_session_events.py）
_OPENED = {"type": "session_opened", "scopeId": "x", "sessionId": "sess-fake", "name": "sess-fake", "origin": "created"}
_STARTED = {"type": "scope_started", "scopeId": "x", "sessionId": "sess-fake"}
_CLOSED = {"type": "session_closed", "scopeId": "x", "sessionId": "sess-fake", "name": "sess-fake", "release": "confirmed"}
_CLOSED_UNCONFIRMED = {"type": "session_closed", "scopeId": "x", "sessionId": "sess-fake", "name": "sess-fake", "release": "unconfirmed"}
_DONE = {"type": "scope_done", "scopeId": "x", "sessionId": "sess-fake"}
_DONE_AUTH_REQUIRED = {"type": "scope_done", "scopeId": "x", "sessionId": "sess-fake", "status": "error", "errorType": "precheck_failed",
                       "message": _AUTH_REQUIRED}

# 标准错误里的几行：会话建起的两行、预热被令牌拒绝的一行、停止路径收尾的一行
_SESSION_STARTED_LOG = "worker: AgentCore browser session started: sess-fake\n"
_SESSION_LOGS = (_SESSION_STARTED_LOG
                 + "worker: AgentCore session sess-fake uses Nova Act session nova-sess-fake (trajectory directory name)\n")
_AUTH_REQUIRED_LOG = f"worker: tunnel warmup failed — precheck_failed: {_AUTH_REQUIRED}\n"
_STOP_LOG = "worker: signal 15 received, cooperative stop — session shutdown complete\n"

# trace 里 Nova Act 控制面的两次调用：确保账户里有这个工作流定义、构造 Workflow（region 与模型 id 取 driven 固定的值）
_DEFINE = ("ensure_workflow_definition", ("gherkai-worker",), {"region": "us-east-1", "description": "Nova Act worker"})
_WORKFLOW = ("workflow", (), {"model_id": "nova-act-v1.0", "boto_session_kwargs": {"region_name": "us-east-1"},
                              "workflow_definition_name": "gherkai-worker"})


def _in_workflow(inner: list, *, raised: type | None = None, after: list = ()) -> list:
    """trace 里的一次 job：确保工作流定义、构造并进入 Workflow，inner 是 Workflow 之内的调用；退出 Workflow 时它收到的异常类型是 raised
    （None 即正常退出），after 是退出之后的调用。"""
    return [_DEFINE, _WORKFLOW, ("workflow_enter",), *inner, ("workflow_exit", raised), *after]


# 无隧道、一切顺利时的事件与调用次序
_NORMAL_EVENTS = [_OPENED, _STARTED, _CLOSED, _DONE]
_NORMAL_TRACE = _in_workflow([_start(1), ("emit", "session_opened"), ("nova_init",), ("emit", "scope_started"), ("nova_exit",),
                              ("session_stop",), ("emit", "session_closed")],
                             after=[("emit", "scope_done")])
# 预热失败（被拒，或导航有界重试之后仍失败）之后的调用次序，两种失败相同：先释放会话（关 NovaAct 连接、Stop、发 session_closed），
# 退出 Workflow，再发 scope_done（ADR 0051 决策 5）
_WARMUP_FAILED_TRACE = _in_workflow([_start(1), ("emit", "session_opened"), ("nova_init",), _WARMUP, ("nova_exit",), ("session_stop",),
                                     ("emit", "session_closed")],
                                    after=[("emit", "scope_done")])

_INCOMPLETE_DEFINITION_EVENT = ('{"type": "scope_done", "scopeId": "web", "status": "error", "errorType": "precheck_failed", '
                                '"message": "后端没有传来会话预热地址，没有执行这个 job。"}\n')
_INCOMPLETE_DEFINITION_STDERR = "worker: precheck failed — 后端没有传来会话预热地址，没有执行这个 job。\n"


def test_headers_without_warmup_url_is_precheck_failed_before_any_session(driven, monkeypatch):
    """夹具里的桌面 job，有额外请求头、没有预热地址：main() 以 0 结束，标准输出恰是那一条 scope_done{precheck_failed}，标准错误恰是一行
    说明；SDK 的调用边界（Nova Act 控制面的工作流定义与 Workflow、BrowserClient 与 NovaAct）上一次调用也没有，即没有建会话、零会话费用。"""
    trace, _ = driven
    monkeypatch.setenv(C.EXTRA_HTTP_HEADERS_ENV, '{"ngrok-skip-browser-warning": "1"}')
    assert (_main(_desktop_job()), trace) == (
        Exit(0, _INCOMPLETE_DEFINITION_EVENT, _INCOMPLETE_DEFINITION_STDERR), [("emit", "scope_done")])


def test_headers_without_warmup_url_main_entry_writes_only_the_refusal_event_to_stdout(tmp_path):
    """真子进程（不设 EVENTS_FD，事件回落到 stdout）：夹具里的桌面 job，有额外请求头、没有预热地址，以 0 退出，标准输出恰是那一条
    scope_done{precheck_failed}（多出的任何一行交给 core 都是协议违约），标准错误恰是一行说明。凭证给假值、AWS 端点指向本机一个不通的
    端口：判据若排到了建会话之后，请求只会在本机被拒绝，标准输出也不再是这一行。Midscene 侧 tunnel-warmup.test.mts 在它的真入口上做
    同样的核对。"""
    env = worker_env(HOME=str(tmp_path), AWS_CONFIG_FILE=str(tmp_path / "absent"), AWS_SHARED_CREDENTIALS_FILE=str(tmp_path / "absent"),
                     AWS_REGION="us-east-1", AWS_ACCESS_KEY_ID="test-access-key", AWS_SECRET_ACCESS_KEY="test-secret-key",
                     AWS_ENDPOINT_URL="http://127.0.0.1:9", RUN_ID="20260629T141207Z-a3f9c1",
                     GHERKAI_EXTRA_HTTP_HEADERS='{"ngrok-skip-browser-warning": "1"}')
    got = novaact_worker_exit(stdin=json.dumps(_desktop_job(), ensure_ascii=False) + "\n", env=env, cwd=tmp_path)
    assert got == WorkerExit(0, _INCOMPLETE_DEFINITION_EVENT, _INCOMPLETE_DEFINITION_STDERR)


def test_warmup_ready_navigates_once_before_scope_started(driven, monkeypatch):
    """预热就绪：预热恰一次、随即离开预热页（令牌不留在当前地址），都在 scope_started 之前；scope_done 不带 status。"""
    trace, box = driven
    monkeypatch.setenv(C.EXTRA_HTTP_HEADERS_ENV, '{"ngrok-skip-browser-warning": "1"}')
    monkeypatch.setenv(C.SESSION_WARMUP_URL_ENV, WARMUP_URL)
    got = _main()
    assert (got.code, json_lines(got.out), got.err, trace, box["page"].gotos) == (
        0, _NORMAL_EVENTS, _SESSION_LOGS + "worker: tunnel warmup ready\n",
        _in_workflow([_start(1), ("emit", "session_opened"), ("nova_init",), _WARMUP, ("emit", "scope_started"), ("nova_exit",),
                      ("session_stop",), ("emit", "session_closed")],
                     after=[("emit", "scope_done")]),
        [WARMUP_URL, "about:blank"])


def test_warmup_rejected_releases_session_then_reports_scope_level_error(driven, monkeypatch):
    """预热被令牌拒绝：以 0 结束（不是 EX_WORKER_NETWORK、不是 worker fatal），scope_done 带 precheck_failed 与会话 id；先释放会话再发
    事件（ADR 0051 决策 5）。"""
    trace, box = driven
    box["page"] = _FakePage([401], ["gherkai-tunnel-auth-required"])
    monkeypatch.setenv(C.EXTRA_HTTP_HEADERS_ENV, '{"ngrok-skip-browser-warning": "1"}')
    monkeypatch.setenv(C.SESSION_WARMUP_URL_ENV, WARMUP_URL)
    got = _main()
    assert (got.code, json_lines(got.out), got.err, trace) == (
        0, [_OPENED, _CLOSED, _DONE_AUTH_REQUIRED], _SESSION_LOGS + _AUTH_REQUIRED_LOG, _WARMUP_FAILED_TRACE)


@pytest.mark.parametrize("statuses, titles", [
    ([401], [""]),                                  # 令牌错：预热导航直接得到 401
    ([200], ["gherkai-tunnel-auth-required"]),      # 预热页标题是 AUTH REQUIRED 标记
], ids=["status_401", "auth_required_title"])
def test_rejected_warmup_token_reports_the_fixed_sentence_after_releasing_the_session(driven, monkeypatch, statuses, titles):
    """夹具里的桌面 job 带额外请求头与预热地址，会话建起之后预热的令牌被拒：main() 以 0 结束，标准输出依次是 session_opened、
    session_closed、scope_done 三行，scope_done 带 precheck_failed 与令牌被拒那一句（与 engines/fixtures/tunnel-warmup.json 的
    messages.auth_required 相同，不提版本）；标准错误恰是会话建起的两行与预热失败的一行。"""
    trace, box = driven
    box["page"] = _FakePage(statuses, titles)
    monkeypatch.setenv(C.EXTRA_HTTP_HEADERS_ENV, '{"ngrok-skip-browser-warning": "1"}')
    monkeypatch.setenv(C.SESSION_WARMUP_URL_ENV, WARMUP_URL)
    assert (_main(_desktop_job()), trace) == (
        Exit(0,
             '{"type": "session_opened", "scopeId": "web", "sessionId": "sess-fake", "name": "sess-fake", "origin": "created"}\n'
             '{"type": "session_closed", "scopeId": "web", "sessionId": "sess-fake", "name": "sess-fake", "release": "confirmed"}\n'
             '{"type": "scope_done", "scopeId": "web", "sessionId": "sess-fake", "status": "error", "errorType": "precheck_failed", '
             f'"message": "{_AUTH_REQUIRED}"}}\n',
             _SESSION_LOGS + _AUTH_REQUIRED_LOG),
        _in_workflow([_start(1, "web"), ("emit", "session_opened"), ("nova_init",), _WARMUP, ("nova_exit",), ("session_stop",),
                      ("emit", "session_closed")],
                     after=[("emit", "scope_done")]))


def test_warmup_navigation_failures_end_as_engine_error_with_exit_0(driven, monkeypatch):
    """预热的导航每次都抛网络错：有界重试之后经 scope_done 报 engine_error、以 0 结束；预热的导航失败不进建连重试域，没有重建会话。"""
    trace, box = driven
    box["page"] = _FakePage([ConnectionError("reset")] * 3, [""])
    monkeypatch.setenv(C.EXTRA_HTTP_HEADERS_ENV, '{"ngrok-skip-browser-warning": "1"}')
    monkeypatch.setenv(C.SESSION_WARMUP_URL_ENV, WARMUP_URL)
    got = _main()
    reason = "隧道会话预热未能确认就绪（已尝试 3 次）：预热导航失败：reset——隧道可能已拆除，或浏览器到隧道入口的网络不通；请确认隧道仍在后重新提交"
    assert (got.code, json_lines(got.out), got.err, trace) == (
        0,
        [_OPENED, _CLOSED,
         {"type": "scope_done", "scopeId": "x", "sessionId": "sess-fake", "status": "error", "errorType": "engine_error", "message": reason}],
        (_SESSION_LOGS
         + "worker: tunnel warmup navigation failed (attempt 1): 预热导航失败：reset\n"
         "worker: tunnel warmup navigation failed (attempt 2): 预热导航失败：reset\n"
         "worker: tunnel warmup navigation failed (attempt 3): 预热导航失败：reset\n"
         f"worker: tunnel warmup failed — engine_error: {reason}\n"),
        _WARMUP_FAILED_TRACE)


def test_warmup_precedes_scope_started_and_scenarios(driven, monkeypatch):
    """次序：预热导航 → scope_started → scenario_started → 执行 → scenario_done → scope_done；预热只做一次，不按 scenario 重做。"""
    trace, box = driven

    class _TracingPage(_FakePage):
        def goto(self, url, **kw):
            trace.append(("goto", url))
            return super().goto(url, **kw)

    box["page"] = _TracingPage([200], [C.WARMUP_TITLES["ready"]])
    monkeypatch.setattr(rs, "_run_scenario",
                        lambda nova, sid, steps, votes_n, sink, *, scope_id: trace.append(("run_scenario", sid)) or (["passed"], True))
    monkeypatch.setenv(C.EXTRA_HTTP_HEADERS_ENV, '{"ngrok-skip-browser-warning": "1"}')
    monkeypatch.setenv(C.SESSION_WARMUP_URL_ENV, WARMUP_URL)
    got = _main({
        "schemaVersion": 2, "scope": {"id": "x", "name": "x"},
        "scenarios": [{"id": "x:1", "name": "s", "steps": [{"index": 0, "keyword": "Given", "text": "a"}]},
                      {"id": "x:2", "name": "t", "steps": [{"index": 0, "keyword": "Given", "text": "b"}]}],
        "target": {"device": "desktop", "uiKind": "web"}, "engine": "novaact", "assertionVotes": 1,
        "timeoutS": None, "deviceRequest": None})
    assert (got.code, json_lines(got.out), got.err, trace) == (
        0,
        [_OPENED, _STARTED,
         {"type": "scenario_started", "scenarioId": "x:1"}, {"type": "scenario_done", "scenarioId": "x:1", "status": "passed"},
         {"type": "scenario_started", "scenarioId": "x:2"}, {"type": "scenario_done", "scenarioId": "x:2", "status": "passed"},
         _CLOSED, _DONE],
        _SESSION_LOGS + "worker: tunnel warmup ready\n",
        _in_workflow([_start(1), ("emit", "session_opened"), ("nova_init",), _WARMUP, ("goto", WARMUP_URL), ("goto", "about:blank"),
                      ("emit", "scope_started"),
                      ("emit", "scenario_started"), ("run_scenario", "x:1"), ("emit", "scenario_done"),
                      ("emit", "scenario_started"), ("run_scenario", "x:2"), ("emit", "scenario_done"),
                      ("nova_exit",), ("session_stop",), ("emit", "session_closed")],
                     after=[("emit", "scope_done")]))


def test_release_failure_after_warmup_rejection_exits_1_without_reconnecting(driven, monkeypatch):
    """预热失败后释放会话出错：不进建连重试域（不重建会话）、归因不被覆盖、scope_done 照发、退出码 1 让泄漏可观测
    （ADR 0051 决策 5 与 13；对照 Midscene 的 cleanupFailed）。出错的是关 NovaAct 连接；Stop 成功，会话本身确认已停。"""
    trace, box = driven
    box["page"] = _FakePage([401], ["gherkai-tunnel-auth-required"])

    class _LeakyNovaAct(_FakeNovaAct):
        def __exit__(self, *a):
            super().__exit__(*a)
            raise RuntimeError("stop session failed")

    monkeypatch.setattr(rs, "NovaAct", lambda **k: _LeakyNovaAct(box["page"], trace, **k))
    monkeypatch.setenv(C.EXTRA_HTTP_HEADERS_ENV, '{"ngrok-skip-browser-warning": "1"}')
    monkeypatch.setenv(C.SESSION_WARMUP_URL_ENV, WARMUP_URL)
    got = _main()
    assert (got.code, json_lines(got.out), got.err, trace) == (
        1, [_OPENED, _CLOSED, _DONE_AUTH_REQUIRED],
        _SESSION_LOGS + _AUTH_REQUIRED_LOG + "worker: 浏览器会话释放出错（退出码将为 1）：RuntimeError: stop session failed\n",
        _WARMUP_FAILED_TRACE)


def test_stop_during_warmup_releases_session_quietly_with_exit_0(driven, monkeypatch):
    """预热途中收到停止信号：正常 return 释放会话、除这个会话的一对会话事件外不发任何事件、退出码 0——与 scenario 边界的协作停走同一
    条路径（ADR 0024 flag-only）。"""
    trace, box = driven

    class _StopPage(_FakePage):
        def goto(self, url, **kw):
            _signal_arrives()
            return super().goto(url, **kw)

    box["page"] = _StopPage([200], ["gherkai-tunnel-warmup"])
    monkeypatch.setenv(C.EXTRA_HTTP_HEADERS_ENV, '{"ngrok-skip-browser-warning": "1"}')
    monkeypatch.setenv(C.SESSION_WARMUP_URL_ENV, WARMUP_URL)
    got = _main()
    assert (got.code, json_lines(got.out), got.err, trace) == (
        0, [_OPENED, _CLOSED], _SESSION_LOGS + _STOP_LOG,
        _in_workflow([_start(1), ("emit", "session_opened"), ("nova_init",), _WARMUP, ("nova_exit",), ("session_stop",),
                      ("emit", "session_closed")]))


# 每个建起的会话都有一对会话事件（Start 返回后发 session_opened、释放后发 session_closed，ADR 0051 决策 4）
PAIR = ["session_opened", "session_closed"]


def _events_in_memory(monkeypatch, trace: list) -> list:
    """事件不经事件出口：main() 发出的每条事件记进返回的列表，另在 trace 里记 ("emit", 类型)。"""
    events: list = []

    class _Sink:
        def emit(self, ev):
            events.append(ev)
            trace.append(("emit", ev["type"]))

        def flush(self):
            pass

    monkeypatch.setattr(rs, "EventSink", type("E", (), {"from_env": staticmethod(lambda *, log: _Sink())}))
    return events


def _stdin(job: dict):
    """直接调用 main() 时读 job 的 stdin 替身：JobSource 读 sys.stdin.buffer 的首行字节。"""
    return type("S", (), {"buffer": io.BytesIO(_job_line(job))})()


def test_release_failure_with_stop_after_warmup_rejection_still_exits_1(driven, monkeypatch):
    """预热被拒、释放会话出错、同时停止信号已置位：停止路径不发判定事件，但退出码仍是 1——释放失败不能被停止分支的 return 0 吞掉
    （ADR 0051 决策 5：退出码 1 表示有会话未确认停止，桌面只靠它让泄漏可观测）。"""
    trace, box = driven
    events = _events_in_memory(monkeypatch, trace)

    class _StopPage(_FakePage):
        def goto(self, url, **kw):
            rs._stop.set()  # 导航期间收到信号；响应 401 → 预热判拒
            return super().goto(url, **kw)

    class _LeakyNovaAct(_FakeNovaAct):
        def __exit__(self, *a):
            super().__exit__(*a)
            raise RuntimeError("stop session failed")

    box["page"] = _StopPage([401], ["gherkai-tunnel-auth-required"])
    monkeypatch.setattr(rs, "NovaAct", lambda **k: _LeakyNovaAct(box["page"], trace, **k))
    monkeypatch.setattr(rs.sys, "stdin", _stdin(_JOB))
    monkeypatch.setenv(C.EXTRA_HTTP_HEADERS_ENV, '{"ngrok-skip-browser-warning": "1"}')
    monkeypatch.setenv(C.SESSION_WARMUP_URL_ENV, WARMUP_URL)
    assert rs.main() == 1
    assert [e["type"] for e in events] == PAIR and trace.count(("nova_init",)) == 1


def test_release_failure_after_stopped_warmup_exits_1_without_reconnecting(driven, monkeypatch):
    """预热被停止信号打断后释放会话抛网络类异常：不是建连失败——不进建连重试域（不重建会话）、不发判定事件、退出码 1。
    此前这条路径会被当成瞬时网络错进退避、再被循环顶的停止检查放过，以 0 退出把释放失败吞掉。"""
    trace, box = driven
    events = _events_in_memory(monkeypatch, trace)

    class _StopPage(_FakePage):
        def goto(self, url, **kw):
            rs._stop.set()  # 导航期间收到信号；页面无标记 → WarmupStopped
            return super().goto(url, **kw)

    class _LeakyNovaAct(_FakeNovaAct):
        def __exit__(self, *a):
            super().__exit__(*a)
            raise ConnectionError("reset")

    box["page"] = _StopPage([200], ["gherkai-tunnel-warmup"])
    monkeypatch.setattr(rs, "NovaAct", lambda **k: _LeakyNovaAct(box["page"], trace, **k))
    monkeypatch.setattr(rs.sys, "stdin", _stdin(_JOB))
    monkeypatch.setenv(C.EXTRA_HTTP_HEADERS_ENV, '{"ngrok-skip-browser-warning": "1"}')
    monkeypatch.setenv(C.SESSION_WARMUP_URL_ENV, WARMUP_URL)
    assert rs.main() == 1
    assert [e["type"] for e in events] == PAIR and trace.count(("nova_init",)) == 1


def test_no_tunnel_env_is_zero_change(driven):
    """没有隧道的环境变量：不预热、不导航，事件与调用次序照常。会话事件、scope_started 与 scope_done 带的 sessionId 都是 AgentCore 浏览器
    会话 id（ADR 0051 决策 4），不是 Nova Act 服务侧的会话 id。"""
    trace, box = driven
    got = _main()
    assert (got.code, json_lines(got.out), got.err, trace, box["page"].gotos) == (0, _NORMAL_EVENTS, _SESSION_LOGS, _NORMAL_TRACE, [])


def _stop_fails(box, *excs):
    """按次给 Stop 的异常：第 n 次 Stop 抛 excs[n-1]（None 表示成功），之后都成功。"""
    box["stop_excs"] = list(excs)


def _stop_is_set():
    return rs._stop.is_set()


def test_release_failure_of_the_agentcore_session_after_connect_failure_is_not_a_connect_failure(driven, monkeypatch):
    """AgentCore 会话已建起、NovaAct 进入时抛网络错、随后释放会话又抛：释放异常不冒泡、不进建连重试判定；建连失败照常重试，
    重试成功后判定照发，但退出码为 1 让第一个会话的泄漏可观测（ADR 0024 释放优先、失败可观测；ADR 0051 决策 5）。
    此前释放异常顶替建连异常冒泡、又带着原来的网络错当 __context__ 被判成瞬时错——重试成功后整次以 0 退出，泄漏没有任何信号。"""
    trace, box = driven
    _stop_fails(box, RuntimeError("stop failed"))
    real_factory = {"n": 0}

    def nova_factory(**k):
        real_factory["n"] += 1
        if real_factory["n"] == 1:
            raise ConnectionError("reset")  # 第一次建连失败
        return _FakeNovaAct(box["page"], trace, **k)

    monkeypatch.setattr(rs, "NovaAct", nova_factory)
    monkeypatch.setattr(rs, "_backoff_interrupted", lambda attempt: _stop_is_set())
    got = _main()
    assert (got.code, json_lines(got.out), got.err, trace) == (
        1, [_OPENED, _CLOSED_UNCONFIRMED] + _NORMAL_EVENTS,
        (_SESSION_STARTED_LOG
         + "worker: AgentCore 会话释放出错（退出码将为 1）：RuntimeError: stop failed\n"
         "worker: 建连失败（attempt 1），退避后重试：reset\n"
         + _SESSION_LOGS),
        # 重试建了第二个会话、两个都走到释放
        _in_workflow([_start(1), ("emit", "session_opened"), ("session_stop",), ("emit", "session_closed"),
                      _start(2), ("emit", "session_opened"), ("nova_init",), ("emit", "scope_started"), ("nova_exit",), ("session_stop",),
                      ("emit", "session_closed")],
                     after=[("emit", "scope_done")]))


def test_release_failure_of_the_agentcore_session_with_stop_exits_1_without_retry(driven, monkeypatch):
    """同一窗口里停止信号已置位：不再重试、不发判定事件，退出码 1——释放失败不能被停止分支吞成 0。"""
    trace, box = driven
    events = _events_in_memory(monkeypatch, trace)
    _stop_fails(box, ConnectionError("stop reset"))

    def nova_factory(**k):
        rs._stop.set()
        raise ConnectionError("reset")

    monkeypatch.setattr(rs, "NovaAct", nova_factory)
    monkeypatch.setattr(rs, "_backoff_interrupted", lambda attempt: _stop_is_set())
    monkeypatch.setattr(rs.sys, "stdin", _stdin(_JOB))
    assert rs.main() == 1
    assert [e["type"] for e in events] == PAIR and events[1]["release"] == "unconfirmed"
    assert [t[0] for t in trace].count("session_start") == 1


def test_connect_failure_with_stop_and_no_session_exits_0(driven, monkeypatch):
    """建连期间收到停止信号且建连抛网络错、会话正常释放：这是建连失败不是释放失败——按停止路径以 0 退出、只有这个会话的一对会话事件。
    守住「只有释放阶段抛出才记 release_error」：把建连异常也记成释放失败会向桌面误报有会话未确认停止。"""
    trace, box = driven

    def nova_factory(**k):
        _signal_arrives()
        raise ConnectionError("reset")

    monkeypatch.setattr(rs, "NovaAct", nova_factory)
    monkeypatch.setattr(rs, "_backoff_interrupted", lambda attempt: _stop_is_set())
    got = _main()
    assert (got.code, json_lines(got.out), got.err, trace) == (
        0, [_OPENED, _CLOSED], _SESSION_STARTED_LOG + "worker: 建连失败（attempt 1），退避后重试：reset\n" + _STOP_LOG,
        _in_workflow([_start(1), ("emit", "session_opened"), ("session_stop",), ("emit", "session_closed")]))


def test_release_failure_outranks_network_exhaustion(driven, monkeypatch):
    """首个会话释放失败、随后建连重试耗尽：退出码 1 而不是 80——泄漏可观测性压过网络分类（ADR 0028），core 不按网络故障重试。
    建连共尝试 4 次，每次建起的会话各一对会话事件，没有判定事件。"""
    trace, box = driven
    _stop_fails(box, RuntimeError("stop failed"))
    monkeypatch.setattr(rs, "NovaAct", lambda **k: (_ for _ in ()).throw(ConnectionError("reset")))
    monkeypatch.setattr(rs, "_backoff_interrupted", lambda attempt: False)
    got = _main()
    assert (got.code, json_lines(got.out), got.err, trace) == (
        1, [_OPENED, _CLOSED_UNCONFIRMED, _OPENED, _CLOSED, _OPENED, _CLOSED, _OPENED, _CLOSED],
        (_SESSION_STARTED_LOG
         + "worker: AgentCore 会话释放出错（退出码将为 1）：RuntimeError: stop failed\n"
         "worker: 建连失败（attempt 1），退避后重试：reset\n"
         + _SESSION_STARTED_LOG
         + "worker: 建连失败（attempt 2），退避后重试：reset\n"
         + _SESSION_STARTED_LOG
         + "worker: 建连失败（attempt 3），退避后重试：reset\n"
         + _SESSION_STARTED_LOG
         + "worker: 建连重试耗尽（4 次），网络/SSL 瞬时故障：reset\n"
         "worker: connect retries exhausted, but a session release failed earlier — exiting with code 1\n"),
        _in_workflow([_start(1), ("emit", "session_opened"), ("session_stop",), ("emit", "session_closed"),
                      _start(2), ("emit", "session_opened"), ("session_stop",), ("emit", "session_closed"),
                      _start(3), ("emit", "session_opened"), ("session_stop",), ("emit", "session_closed"),
                      _start(4), ("emit", "session_opened"), ("session_stop",), ("emit", "session_closed")]))


def test_agentcore_release_failure_after_warmup_rejection_exits_1_with_both_layers_released(driven, monkeypatch):
    """预热被拒之后 Stop 失败：以 1 结束，session_closed 为 unconfirmed（会话未确认停止）、scope_done 照发；关 NovaAct 连接与 Stop
    两层都走到释放。"""
    trace, box = driven
    _stop_fails(box, RuntimeError("stop failed"))
    box["page"] = _FakePage([401], ["gherkai-tunnel-auth-required"])
    monkeypatch.setenv(C.EXTRA_HTTP_HEADERS_ENV, '{"ngrok-skip-browser-warning": "1"}')
    monkeypatch.setenv(C.SESSION_WARMUP_URL_ENV, WARMUP_URL)
    got = _main()
    assert (got.code, json_lines(got.out), got.err, trace) == (
        1, [_OPENED, _CLOSED_UNCONFIRMED, _DONE_AUTH_REQUIRED],
        _SESSION_LOGS + _AUTH_REQUIRED_LOG + "worker: AgentCore 会话释放出错（退出码将为 1）：RuntimeError: stop failed\n",
        _WARMUP_FAILED_TRACE)


def test_agentcore_release_failure_after_stopped_warmup_exits_1_with_both_layers_released(driven, monkeypatch):
    """预热被停止信号打断之后 Stop 失败：以 1 结束，session_closed 为 unconfirmed（会话未确认停止）；关 NovaAct 连接与 Stop 两层都
    走到释放。"""
    trace, box = driven
    events = _events_in_memory(monkeypatch, trace)
    _stop_fails(box, RuntimeError("stop failed"))

    class _Page(_FakePage):
        def goto(self, url, **kw):
            rs._stop.set()  # 导航期间收到信号；页面无标记 → WarmupStopped
            return super().goto(url, **kw)

    box["page"] = _Page([200], ["gherkai-tunnel-warmup"])
    monkeypatch.setattr(rs.sys, "stdin", _stdin(_JOB))
    monkeypatch.setenv(C.EXTRA_HTTP_HEADERS_ENV, '{"ngrok-skip-browser-warning": "1"}')
    monkeypatch.setenv(C.SESSION_WARMUP_URL_ENV, WARMUP_URL)
    assert rs.main() == 1
    assert [e["type"] for e in events] == PAIR
    assert events[1]["release"] == "unconfirmed"  # Stop 失败：会话未确认停止
    assert trace.count(("nova_exit",)) == 1 and trace.count(("session_stop",)) == 1  # 两层都走到释放


def test_base_exception_from_the_inner_release_still_releases_the_agentcore_session(driven, monkeypatch, capsys):
    """NovaAct 的 __exit__ 抛 KeyboardInterrupt：异常照常传播（不记为释放失败），但外层 AgentCore 会话仍被释放；Workflow 收到这个异常。
    scope_done 之前中断，没有判定事件。入口抛出 KeyboardInterrupt 时共用入口让用例失败，这一条直接调用 main()、两条流从 capsys 读。"""
    trace, box = driven

    class _InterruptingNovaAct(_FakeNovaAct):
        def __exit__(self, *a):
            super().__exit__(*a)
            raise KeyboardInterrupt()

    monkeypatch.setattr(rs, "NovaAct", lambda **k: _InterruptingNovaAct(box["page"], trace, **k))
    monkeypatch.setattr(rs.sys, "stdin", _stdin(_JOB))
    with pytest.raises(KeyboardInterrupt):
        rs.main()
    cap = capsys.readouterr()
    assert (json_lines(cap.out), cap.err, trace) == (
        [_OPENED, _STARTED, _CLOSED], _SESSION_LOGS,
        _in_workflow([_start(1), ("emit", "session_opened"), ("nova_init",), ("emit", "scope_started"), ("nova_exit",),
                      ("session_stop",), ("emit", "session_closed")],
                     raised=KeyboardInterrupt))


def test_release_failure_on_the_normal_path_keeps_the_verdict_and_exits_1(driven, monkeypatch):
    """正常路径（无隧道）释放 AgentCore 会话失败：判定照发（scope_started、scope_done），退出码 1——对称 Midscene 的 cleanupFailed。"""
    trace, box = driven
    _stop_fails(box, RuntimeError("stop failed"))
    got = _main()
    assert (got.code, json_lines(got.out), got.err, trace) == (
        1, [_OPENED, _STARTED, _CLOSED_UNCONFIRMED, _DONE],
        _SESSION_LOGS + "worker: AgentCore 会话释放出错（退出码将为 1）：RuntimeError: stop failed\n", _NORMAL_TRACE)


def test_ws_headers_failure_after_start_then_stop_failure_is_observable(driven, monkeypatch):
    """会话已 Start、取 CDP 连接头撞网络错、Stop 又失败：此前这段藏在 SDK 的上下文管理器 __enter__ 里，Stop 失败被当成建连失败重试、
    泄漏没有任何信号；worker 自己持有 Stop 后它进 release_error——重试成功后判定照发、退出码 1。"""
    trace, box = driven
    box["ws_headers_excs"] = [ConnectionError("credentials endpoint timed out")]
    _stop_fails(box, RuntimeError("stop failed"))
    monkeypatch.setattr(rs, "_backoff_interrupted", lambda attempt: _stop_is_set())
    got = _main()
    assert (got.code, json_lines(got.out), got.err, trace) == (
        1, [_OPENED, _CLOSED_UNCONFIRMED] + _NORMAL_EVENTS,
        (_SESSION_STARTED_LOG
         + "worker: AgentCore 会话释放出错（退出码将为 1）：RuntimeError: stop failed\n"
         "worker: 建连失败（attempt 1），退避后重试：credentials endpoint timed out\n"
         + _SESSION_LOGS),
        _in_workflow([_start(1), ("emit", "session_opened"), ("session_stop",), ("emit", "session_closed"),
                      _start(2), ("emit", "session_opened"), ("nova_init",), ("emit", "scope_started"), ("nova_exit",), ("session_stop",),
                      ("emit", "session_closed")],
                     after=[("emit", "scope_done")]))


def test_ws_headers_failure_with_successful_stop_is_a_plain_connect_failure(driven, monkeypatch):
    """同一窗口里 Stop 成功：就是普通的建连失败——重试成功后以 0 退出，不多记释放失败。"""
    trace, box = driven
    box["ws_headers_excs"] = [ConnectionError("credentials endpoint timed out")]
    monkeypatch.setattr(rs, "_backoff_interrupted", lambda attempt: _stop_is_set())
    got = _main()
    assert (got.code, json_lines(got.out), got.err, trace) == (
        0, [_OPENED, _CLOSED] + _NORMAL_EVENTS,
        _SESSION_STARTED_LOG + "worker: 建连失败（attempt 1），退避后重试：credentials endpoint timed out\n" + _SESSION_LOGS,
        _in_workflow([_start(1), ("emit", "session_opened"), ("session_stop",), ("emit", "session_closed"),
                      _start(2), ("emit", "session_opened"), ("nova_init",), ("emit", "scope_started"), ("nova_exit",), ("session_stop",),
                      ("emit", "session_closed")],
                     after=[("emit", "scope_done")]))


def test_novaact_gets_only_the_cdp_endpoint_and_headers_without_browser_auth(driven, monkeypatch, tmp_path):
    """会话从干净状态起步：NovaAct 只拿 Start 之后取到的 CDP 地址与连接头，不传 browser_auth——SDK 因此既不在进入时加载、
    也不在退出时存回浏览器状态，cookie 与 localStorage 不跨 scope、不跨 run 延续（与 Midscene 对称）。"""
    trace, box = driven
    seen = {}

    def nova_factory(**k):
        seen.update(k)
        return _FakeNovaAct(box["page"], trace, **k)

    monkeypatch.setattr(rs, "NovaAct", nova_factory)
    got = _main()
    assert (got.code, json_lines(got.out), got.err, trace, seen) == (
        0, _NORMAL_EVENTS, _SESSION_LOGS, _NORMAL_TRACE,
        {"cdp_endpoint_url": "ws://fake", "cdp_headers": {}, "starting_page": "about:blank", "logs_directory": str(tmp_path), "tty": False})


def test_stop_timeout_is_a_release_failure():
    """Stop 超过预算：按释放失败抛出（消息点名会话可能泄漏），不等满——退化网络下等满会撞 SIGKILL。"""
    import threading as _t

    class _Hanging:
        session_id = "sess-hang"

        def stop(self):
            _t.Event().wait(0.5)

    assert outcome(rs.stop_session_within_budget, _Hanging(), 0.05) == Raised(
        TimeoutError, "StopBrowserSession 超过 0.05 秒未返回（会话 sess-hang 可能泄漏）")

    class _Failing:
        session_id = "sess-x"

        def stop(self):
            raise RuntimeError("AccessDenied")

    assert outcome(rs.stop_session_within_budget, _Failing(), 1.0) == Raised(RuntimeError, "AccessDenied")


def test_stop_timeout_in_main_exits_1_with_the_verdict_kept(driven, monkeypatch):
    """main 里 Stop 超过预算：判定照发、session_closed 为 unconfirmed（会话未确认停止）、退出码 1。"""
    trace, box = driven
    import threading as _t

    class _HangingClient(_FakeBrowserClient):
        def stop(self):
            self._trace.append(("session_stop",))
            _t.Event().wait(0.3)

    monkeypatch.setattr(rs, "BrowserClient", lambda **k: _HangingClient(trace, box, **k))
    monkeypatch.setattr(rs, "SESSION_STOP_BUDGET_S", 0.05)
    got = _main()
    assert (got.code, json_lines(got.out), got.err, trace) == (
        1, [_OPENED, _STARTED, _CLOSED_UNCONFIRMED, _DONE],
        (_SESSION_LOGS
         + "worker: AgentCore 会话释放出错（退出码将为 1）：TimeoutError: StopBrowserSession 超过 0.05 秒未返回（会话 sess-fake 可能泄漏）\n"),
        _NORMAL_TRACE)


def test_workflow_status_update_failure_on_exit_does_not_change_the_exit_code(driven, monkeypatch):
    """Workflow 退出时 SDK 向 Nova Act 服务更新运行状态，这次 RPC 失败只记日志：判定照发、退出码不变（结局只是 SDK 的记账）。"""
    trace, box = driven

    class _ExitRaises(_FakeWorkflow):
        def __exit__(self, *exc_info):
            super().__exit__(*exc_info)
            raise ConnectionError("nova act endpoint unreachable")

    box["workflow"] = _ExitRaises(trace)
    got = _main()
    assert (got.code, json_lines(got.out), got.err, trace) == (
        0, _NORMAL_EVENTS,
        (_SESSION_LOGS
         + "worker: workflow run status update failed (verdict and exit code unaffected): ConnectionError: nova act endpoint unreachable\n"),
        _NORMAL_TRACE)


def test_session_summary_is_located_by_the_nova_act_session_id(driven, monkeypatch, tmp_path):
    """SDK 把 session_summary.json 落在以 Nova Act 服务侧会话 id 命名的目录下；血缘 id 是 AgentCore 的，两种 id 不同，定位目录要用前者。"""
    trace, box = driven
    (tmp_path / "nova-sess-fake").mkdir()
    (tmp_path / "nova-sess-fake" / "session_summary.json").write_text("{}", encoding="utf-8")
    got = _main()
    assert (got.code, json_lines(got.out), got.err, trace) == (
        0,
        [_OPENED, _STARTED, _CLOSED,
         {"type": "scope_done", "scopeId": "x", "sessionId": "sess-fake",
          "reportRefs": [{"kind": "summary", "ref": f"file://{tmp_path}/nova-sess-fake/session_summary.json",
                          "label": "Nova session summary"}]}],
        _SESSION_LOGS, _NORMAL_TRACE)


# 下面几条用例的入口抛出异常：共用入口这时不返回出口，把至此写出的两条流写回测试进程，用例从 capsys 读（见 _exits.py 的模块头）。
# 它们都在 Start 之后、进 NovaAct 之前抛出，Workflow 之内的调用是 Start、发 session_opened、Stop、发 session_closed
_START_THEN_RELEASE_TRACE = [_start(1), ("emit", "session_opened"), ("session_stop",), ("emit", "session_closed")]


def test_failure_right_after_start_still_stops_the_session(driven, monkeypatch, capsys):
    """Start 成功之后、NovaAct 之前的任何一步抛出（这里让取 CDP 连接头抛一个非网络错）：会话仍被 Stop 一次，异常照常按建连域处理。"""
    trace, box = driven
    box["ws_headers_excs"] = [RuntimeError("headers failed")]
    got = outcome(_main)
    cap = capsys.readouterr()
    assert (got, json_lines(cap.out), cap.err, trace) == (
        Raised(RuntimeError, "headers failed"), [_OPENED, _CLOSED], _SESSION_STARTED_LOG,
        _in_workflow(_START_THEN_RELEASE_TRACE, raised=RuntimeError))


def test_hanging_stop_does_not_hold_the_process_open(tmp_path):
    """Stop 挂住时进程要按预算退出：靠守护线程（非守护线程会在解释器退出时被 join，主线程按时返回 1 之后进程照样卡到 Stop 返回）。
    这是进程退出的真实行为，进程内的单测看不到，所以起真子进程量它的墙钟。"""
    import time

    code = (
        "import threading\n"
        "from gherkai_worker_novaact.run_scope import stop_session_within_budget\n"
        "class C:\n"
        "    session_id = 's'\n"
        "    def stop(self):\n"
        "        threading.Event().wait(30)\n"
        "try:\n"
        "    stop_session_within_budget(C(), 0.1)\n"
        "except TimeoutError:\n"
        "    raise SystemExit(1)\n"
    )
    t0 = time.monotonic()
    assert process_exit([sys.executable, "-c", code], timeout=20) == WorkerExit(1, "", "")
    assert time.monotonic() - t0 < 10  # 远小于 30 秒的 Stop：进程没有等它


def _traceback_entries(error: BaseException) -> list:
    """异常最终的回溯上的各项：从最外一帧起，依次到抛出点。"""
    entries, tb = [], error.__traceback__
    while tb is not None:
        entries.append(tb)
        tb = tb.tb_next
    return entries


def test_workflow_guard_passes_the_real_exception_to_the_sdk(driven, monkeypatch, capsys):
    """Workflow 的 __exit__ 照常收到真实异常信息（SDK 的 Workflow 据 exc_type 标记运行结局）：守住外壳只兜异常、不吞 exc_info。"""
    trace, box = driven
    seen = {}

    class _Recording(_FakeWorkflow):
        def __exit__(self, *exc_info):
            seen["exc_info"] = exc_info
            return super().__exit__(*exc_info)

    box["workflow"] = _Recording(trace)
    monkeypatch.setattr(rs, "_is_transient_network", lambda e, connecting=False: False)
    monkeypatch.setattr(rs, "NovaAct", lambda **k: (_ for _ in ()).throw(RuntimeError("boom")))
    got = outcome(_main)
    cap = capsys.readouterr()
    # SDK 收到的异常类型与异常对象就是 main() 抛出的那一个；回溯是那个异常最终回溯上的一段（从 with 所在的那一帧起，到抛出点为止）
    exc_type, exc, tb = seen["exc_info"]
    assert (got, json_lines(cap.out), cap.err, trace, (exc_type, exc), [t for t in _traceback_entries(got.error) if t is tb]) == (
        Raised(RuntimeError, "boom"), [_OPENED, _CLOSED], _SESSION_STARTED_LOG,
        _in_workflow(_START_THEN_RELEASE_TRACE, raised=RuntimeError), (RuntimeError, got.error), [tb])


def test_log_failure_right_after_start_still_stops_the_session(driven, monkeypatch, capsys):
    """Start 成功后写「session started」那一行日志就抛（stderr 管道已关）：会话仍被 Stop 一次——这一行曾在释放保护区之外。
    那一行没有写出，标准错误是空的。"""
    trace, box = driven
    real_log = rs.log

    def flaky_log(msg):
        if "browser session started" in msg:
            raise BrokenPipeError("stderr closed")
        real_log(msg)

    monkeypatch.setattr(rs, "log", flaky_log)
    monkeypatch.setattr(rs, "_is_transient_network", lambda e, connecting=False: False)
    got = outcome(_main)
    cap = capsys.readouterr()
    assert (got, json_lines(cap.out), cap.err, trace) == (
        Raised(BrokenPipeError, "stderr closed"), [_OPENED, _CLOSED], "", _in_workflow(_START_THEN_RELEASE_TRACE, raised=BrokenPipeError))
