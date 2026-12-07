"""桌面会话事件与浏览器会话的请求名（ADR 0051 决策 3、4；ADR 0028「会话已起 ⟷ scope_started 已 emit」之间的血缘窗口条）。

Nova worker 对每个建起的 AgentCore 浏览器会话成对发 session_opened / session_closed：Start 返回后、取连接头与进 NovaAct 之前发
session_opened（origin 为 created，sessionId 与 name 都取会话 id，不带 device）；每条收尾路径（正常收尾、停止信号、会话预热失败、
建连重试丢弃的 attempt）都为每个会话发恰一条 session_closed，Stop 成功即 confirmed、失败或超过预算即 unconfirmed，桌面不带
observedS 与 providerMinutes。停止信号到达时 Start 仍在途、等待窗口内没有返回，发一对 attempted 事件（sessionId 为 null，name 取
请求名）并以退出码 1 结束；在窗口内返回、或停止信号落在 Start 返回之后与 scope_started 之前，会话照样成对、不发 scope_started
（它表示被测对象已就绪，ADR 0051 决策 4）。每次 Start 都带请求名，规则与 Midscene worker 的会话名模块相同、上限 100。

事件形状以 core/gherkai_core/wire.py 的校验为准：worker 包零 core 依赖，这里逐条重述那几条校验（下面的 _wire_shape_error），
不 import core。下面的假 SDK 只覆盖 worker 自己的次序与配对逻辑；Start 与 Stop 在真实 AgentCore 上的返回时机不在 mock 之内，
桌面真实执行核对见 tools/e2e_harness.py。

文件末尾两例核 job 的 assertionVotes 经主入口与真实的 step 派发交到 AI 断言这一步：给出时借同一套 main 级替身；缺省时读作 1，那一例
起真实的 worker 子进程，只把会话与 SDK 换成替身，比它的整份出口。
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path

import pytest

from gherkai_worker_novaact import run_scope as rs
from gherkai_worker_novaact.lib import constants as C
from gherkai_worker_novaact.lib import tunnel_warmup as W

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "cli" / "tests"))
from _exits import CallExit, Exit, Raised, WorkerExit, main_exit, novaact_worker_exit, outcome, raised_exit, typed, worker_env  # noqa: E402

RUN = "20260629T141207Z-a3f9c1"
CHECKOUT_HASH = "c7761e58969f7edd"  # sha256("checkout") 的前 16 位，另算后写死（与 Midscene 侧会话名单测同一组期望值）
CJK_SCOPE = "登录 流程/a~b:c"
CJK_HASH = "ab5bc226428ff117"
CJK_ENCODED = "%E7%99%BB%E5%BD%95%20%E6%B5%81%E7%A8%8B%2Fa%7Eb%3Ac"
SCOPE_ID = "features/登录.feature"
SCOPE_HASH = "7fc784e2aab2f3cb"  # sha256(SCOPE_ID) 的前 16 位，另算后写死
SCOPE_ENCODED = "features%2F%E7%99%BB%E5%BD%95.feature"
WARMUP_URL = "https://t.ngrok-free.app/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=" + "a" * 32


def _h(scope_id: str) -> str:
    """会话名的哈希段：scope id 按 UTF-8 编码之后 sha256 的前 16 位。"""
    return hashlib.sha256(scope_id.encode("utf-8")).hexdigest()[:16]


# ---- 请求名的规则（与 Midscene 侧同一组用例）----

def test_request_name_has_five_segments_in_order():
    assert rs.session_request_name(RUN, "checkout", 1) == f"gherkai:{RUN}:{CHECKOUT_HASH}:1:checkout"
    assert rs.session_request_name(RUN, "checkout", 0) == f"gherkai:{RUN}:{CHECKOUT_HASH}:0:checkout"
    assert rs.session_request_name(RUN, "checkout", 27) == f"gherkai:{RUN}:{CHECKOUT_HASH}:27:checkout"
    # 这条超过桌面的 100 字符上限，按 Device Farm 的 256 上限比对完整编码（截断另有用例）
    assert rs.session_request_name(RUN, CJK_SCOPE, 2, max_length=256) == f"gherkai:{RUN}:{CJK_HASH}:2:{CJK_ENCODED}"


def test_request_name_percent_encodes_everything_outside_the_unreserved_set():
    cases = [
        ("AZaz09._-", "AZaz09._-"),
        ("!'()*~", "%21%27%28%29%2A%7E"),  # urllib.parse.quote 缺省放行的 ~ 这里也编码
        ("a:b%c d+e/f", "a%3Ab%25c%20d%2Be%2Ff"),  # 冒号与百分号也编码，编码段里没有分隔符
        ("é", "%C3%A9"),
        ("😀", "%F0%9F%98%80"),
        (CJK_SCOPE, CJK_ENCODED),
    ]
    assert [rs.session_request_name(RUN, scope_id, 1, max_length=256) for scope_id, _ in cases] == [
        f"gherkai:{RUN}:{_h(scope_id)}:1:{encoded}" for scope_id, encoded in cases]


def test_lone_surrogate_is_encoded_as_the_replacement_character_like_the_midscene_side():
    """JSON 里的孤立代理码元：按 U+FFFD 编码与求哈希（Node 的 utf8 编码就是这样做的），不在 Python 侧抛 UnicodeEncodeError。"""
    name = rs.session_request_name(RUN, "a\ud800", 1)
    assert name == f"gherkai:{RUN}:{hashlib.sha256('a�'.encode()).hexdigest()[:16]}:1:a%EF%BF%BD"


def test_request_name_is_capped_at_100_and_only_the_last_segment_is_truncated():
    assert typed(rs.AGENTCORE_SESSION_NAME_MAX) == 100
    long = "scope-" * 80
    head = f"gherkai:{RUN}:{_h(long)}:3:"  # 固定四段共 51 个字符
    assert rs.session_request_name(RUN, long, 3) == head + long[:49]
    assert rs.session_request_name(RUN, long, 3, max_length=256) == head + long[:205]
    exact = "a" * 49  # 编码段恰好把会话名占满到 100 个字符
    assert rs.session_request_name(RUN, exact, 1) == f"gherkai:{RUN}:{_h(exact)}:1:{exact}"


def test_truncation_keeps_whole_characters_and_never_splits_a_percent_escape():
    scope_id = "流程" * 60  # 每个字符编码成 9 个字符
    # 固定四段之后还剩 49 个字符：放得下 5 个完整的编码字符，第 6 个不切开
    assert rs.session_request_name(RUN, scope_id, 1) == (
        f"gherkai:{RUN}:{_h(scope_id)}:1:" + "%E6%B5%81%E7%A8%8B" * 2 + "%E6%B5%81")
    head = f"gherkai:{RUN}:{_h('ab😀')}:1:"
    assert rs.session_request_name(RUN, "ab😀", 1, max_length=len(head) + 5) == f"{head}ab"


def test_hash_always_covers_the_full_scope_id():
    a, b = "x" * 300 + "-a", "x" * 300 + "-b"
    # 编码段截断之后相同，哈希段按完整的 scope id 算，两个名字因此不同
    assert (rs.session_request_name(RUN, a, 1), rs.session_request_name(RUN, b, 1)) == (
        f"gherkai:{RUN}:{_h(a)}:1:{'x' * 49}", f"gherkai:{RUN}:{_h(b)}:1:{'x' * 49}")


def test_fixed_segments_that_do_not_fit_and_invalid_arguments_are_rejected():
    assert outcome(rs.session_request_name, "r" * 120, "checkout", 1) == Raised(
        ValueError, "本次运行的编号过长（120 个字符），会话名超过 100 个字符的上限")
    head = f"gherkai:{RUN}:{CHECKOUT_HASH}:1:"
    assert rs.session_request_name(RUN, "checkout", 1, max_length=len(head)) == head  # 固定四段恰好占满时编码段为空
    assert [outcome(rs.session_request_name, RUN, "checkout", bad) for bad in (-1, 1.5, True)] == [
        Raised(ValueError, "会话名的尝试序号须为非负整数，收到 -1"),
        Raised(ValueError, "会话名的尝试序号须为非负整数，收到 1.5"),
        Raised(ValueError, "会话名的尝试序号须为非负整数，收到 True"),
    ]
    assert outcome(rs.session_request_name, "", "checkout", 1) == Raised(ValueError, "会话名缺少本次运行的编号")
    assert [outcome(rs.session_request_name, RUN, "checkout", 1, max_length=bad) for bad in (0, -5)] == [
        Raised(ValueError, "会话名长度上限须为正整数，收到 0"),
        Raised(ValueError, "会话名长度上限须为正整数，收到 -5"),
    ]


# ---- main 级：假 SDK 驱动 ----

_SESSION_ID_MAX_BYTES = 255  # ADR 0024「字段语义」节 sessionId 条的长度上限
_SESSION_ID_PROBLEM = "sessionId 既不缺省，也不是按 UTF-8 至多 255 字节的非空字符串"


def _wire_shape_error(ev: dict) -> str | None:
    """core/gherkai_core/wire.py 对会话标识与会话事件的核对逐条重述（ADR 0024「事件的读法」条第 2、11、12、14 项），外加桌面专属的
    两条（不带 device，不带 observedS 与 providerMinutes）：返回第一条不合的说明，都合时返回 None。

    这四种事件的 scopeId 是非空字符串；sessionId 在四处同一个取值范围：缺省，或非空、按 UTF-8 至多 255 字节的字符串。
    session_opened 的 origin 与 sessionId 联合核：attempted 不带标识，created 必带标识。"""
    t = ev["type"]
    if t not in ("session_opened", "session_closed", "scope_started", "scope_done"):
        return None
    if not (isinstance(ev.get("scopeId"), str) and ev["scopeId"]):
        return "scopeId 不是非空字符串"
    sid = ev.get("sessionId")
    if not (sid is None or (isinstance(sid, str) and sid and len(sid.encode("utf-8")) <= _SESSION_ID_MAX_BYTES)):
        return _SESSION_ID_PROBLEM
    if t not in ("session_opened", "session_closed"):
        return None
    if not (isinstance(ev.get("name"), str) and ev["name"]):
        return "name 不是非空字符串"  # name 是配对键的回退，必须非空
    if t == "session_opened":
        if ev.get("origin") not in ("created", "attempted"):
            return "origin 不是 created 或 attempted"  # 桌面没有按名列举，不发 discovered
        if ev["origin"] == "attempted" and sid is not None:
            return "attempted 带了 sessionId"  # 结果未知的尝试不带标识
        if ev["origin"] == "created" and sid is None:
            return "created 没有带 sessionId"  # 已创建的必带
        keys = {"type", "scopeId", "sessionId", "name", "origin"}
    else:
        if ev.get("release") not in ("confirmed", "unconfirmed"):
            return "release 不是 confirmed 或 unconfirmed"
        keys = {"type", "scopeId", "sessionId", "name", "release"}
    if set(ev) != keys:
        return f"键不是恰好这几个：{sorted(keys)}"
    return None


@pytest.mark.parametrize(("ev", "problem"), [
    ({"type": "session_opened", "scopeId": SCOPE_ID, "sessionId": None, "name": "n", "origin": "created"},
     "created 没有带 sessionId"),
    ({"type": "session_opened", "scopeId": SCOPE_ID, "sessionId": "sess-1", "name": "n", "origin": "attempted"},
     "attempted 带了 sessionId"),
    ({"type": "session_closed", "scopeId": SCOPE_ID, "sessionId": "s" * 256, "name": "n", "release": "confirmed"},
     _SESSION_ID_PROBLEM),
    ({"type": "session_closed", "scopeId": SCOPE_ID, "sessionId": "会" * 86, "name": "n", "release": "confirmed"},
     _SESSION_ID_PROBLEM),
    ({"type": "session_closed", "scopeId": SCOPE_ID, "sessionId": "", "name": "n", "release": "confirmed"},
     _SESSION_ID_PROBLEM),
    ({"type": "scope_started", "scopeId": SCOPE_ID, "sessionId": "s" * 256}, _SESSION_ID_PROBLEM),
], ids=["created-without-id", "attempted-with-id", "closed-256-bytes", "closed-258-utf8-bytes", "closed-empty-id",
        "scope-started-256-bytes"])
def test_wire_shape_check_rejects_what_the_reader_rejects(ev, problem):
    """上面的重述确实拦得住：每一条都是 core 的核对会拒绝的写法（86 个汉字按 UTF-8 是 258 字节，按字符数只有 86）。"""
    assert _wire_shape_error(ev) == problem


class _Sink:
    def __init__(self, trace):
        self.events: list[dict] = []
        self._trace = trace

    def emit(self, ev):
        problem = _wire_shape_error(ev)
        if problem is not None:
            pytest.fail(f"事件的形态不合（{problem}）：{ev}")
        json.dumps(ev, ensure_ascii=False)  # 能按 JSON 写出（sessionId 的 null 是 None，不是别的哨兵）
        self.events.append(ev)
        self._trace.append(("emit", ev["type"]))

    def flush(self):
        pass


class _Cm:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _World:
    """假 SDK 的共享状态：每次 Start 依次取 start_plan 的一项（None 成功；异常实例即抛；callable 先调用再成功），会话 id 按次编号。"""

    def __init__(self):
        self.trace: list = []
        self.start_kwargs: list[dict] = []
        self.start_plan: list = []
        self.stop_plan: list = []      # 按次给 Stop 的结果：None 成功；异常实例即抛
        self.nova_plan: list = []      # 按次给 NovaAct 构造的结果：None 成功；异常实例即抛
        self.ws_plan: list = []        # 按次给取连接头的结果
        self.n_start = 0
        self.page = _Page([200], [C.WARMUP_TITLES["ready"]])


class _Client:
    def __init__(self, world: _World):
        self._w = world
        self.session_id = None
        self.identifier = None

    def start(self, **kw):
        self._w.start_kwargs.append(kw)
        self._w.trace.append(("start", kw.get("name")))
        step = self._w.start_plan.pop(0) if self._w.start_plan else None
        if isinstance(step, BaseException):
            raise step
        if callable(step):
            step()
        self._w.n_start += 1
        self.identifier, self.session_id = "aws.browser.v1", f"sess-{self._w.n_start}"
        return self.session_id

    def generate_ws_headers(self):
        self._w.trace.append(("ws_headers",))
        step = self._w.ws_plan.pop(0) if self._w.ws_plan else None
        if step is not None:
            raise step
        return ("ws://fake", {})

    def stop(self):
        self._w.trace.append(("stop", self.session_id))
        step = self._w.stop_plan.pop(0) if self._w.stop_plan else None
        if callable(step) and not isinstance(step, BaseException):
            step()
        elif step is not None:
            raise step
        self.session_id = self.identifier = None
        return True


class _Nova:
    def __init__(self, world: _World):
        self._w = world
        self.page = world.page
        world.trace.append(("nova_init",))

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self._w.trace.append(("nova_exit",))
        return False

    def get_session_id(self):
        return "nova-sess"


class _Resp:
    def __init__(self, status):
        self.status = status


class _Page:
    def __init__(self, statuses, titles):
        self._statuses, self._titles = list(statuses), list(titles)
        self.context = type("Ctx", (), {"set_extra_http_headers": staticmethod(lambda h: None)})()

    def goto(self, url, **kw):
        s = self._statuses.pop(0) if self._statuses else None
        if isinstance(s, BaseException):
            raise s
        return None if s is None else _Resp(s)

    def title(self):
        return self._titles.pop(0) if len(self._titles) > 1 else (self._titles[0] if self._titles else "")


_REAL_RUN_SCENARIO = rs._run_scenario  # 夹具把它换成只记调用的替身；要走真实 step 派发的用例换回它


def _job(scope_id: str = SCOPE_ID, n_scenarios: int = 1, target: dict | None = None) -> str:
    return json.dumps({
        "schemaVersion": 2, "scope": {"id": scope_id, "name": "s"}, "engine": "novaact", "assertionVotes": 1,
        "timeoutS": None, "deviceRequest": None, "target": target or {"device": "desktop", "uiKind": "web"},
        "scenarios": [{"id": f"{scope_id}:{i}", "name": "s", "steps": [{"index": 0, "keyword": "Given", "text": "a"}]}
                      for i in range(n_scenarios)]})


@pytest.fixture
def world(monkeypatch, tmp_path):
    w = _World()
    sink = _Sink(w.trace)
    w.sink = sink
    w.job = _job()
    monkeypatch.setattr(rs.signal, "signal", lambda s, h: None)
    monkeypatch.setattr(rs, "_stop_signum", None)  # 停止信号由用例经真实的信号处理函数送到；别的用例留下的信号号不带进来
    monkeypatch.setattr(rs, "ensure_workflow_definition", lambda *a, **k: None)
    monkeypatch.setattr(rs, "Workflow", lambda **k: _Cm())
    monkeypatch.setattr(rs, "get_current_workflow", lambda: None)
    monkeypatch.setattr(rs, "set_current_workflow", lambda wf: None)
    monkeypatch.setattr(rs, "BrowserClient", lambda region=None: _Client(w))

    def nova_factory(**k):
        step = w.nova_plan.pop(0) if w.nova_plan else None
        if step is not None:
            raise step
        return _Nova(w)

    monkeypatch.setattr(rs, "NovaAct", nova_factory)
    monkeypatch.setattr(rs, "EventSink", type("E", (), {"from_env": staticmethod(lambda *, log: sink)}))
    monkeypatch.setattr(rs, "_run_scenario",
                        lambda nova, sid, steps, votes_n, sink, *, scope_id: w.trace.append(("run_scenario", sid)) or (["passed"], True))
    monkeypatch.setattr(rs, "_backoff_interrupted", lambda attempt: rs._stop.is_set())
    real_warmup = W.warmup_session
    monkeypatch.setattr(W, "warmup_session", lambda page, url, *, log, sleep=None, stop=lambda: False: real_warmup(
        page, url, log=log, sleep=lambda s: None, monotonic=iter(range(0, 10_000)).__next__, stop=stop))
    monkeypatch.setenv("RUN_ID", RUN)
    monkeypatch.setenv("NOVA_LOGS_DIR", str(tmp_path))
    monkeypatch.delenv("ARTIFACT_S3_BUCKET", raising=False)
    monkeypatch.delenv(C.EXTRA_HTTP_HEADERS_ENV, raising=False)
    monkeypatch.delenv(C.SESSION_WARMUP_URL_ENV, raising=False)
    rs._stop.clear()
    yield w
    rs._stop.clear()


def _main(w: _World) -> Exit:
    """以 job 模式从 worker 的入口执行一次：标准输入是 w.job 这一行（用例在执行之前改 w.job 即可）。"""
    return main_exit(rs.main, [], stdin=w.job.encode("utf-8") + b"\n")


def _stop_signal() -> None:
    """停止信号到达：经 worker 真实的信号处理函数（记下信号号、置停止标志），与进程收到 SIGTERM 时相同。同目录别的测试文件也导入这一份。"""
    rs._on_signal(signal.SIGTERM, None)


def _name(attempt: int) -> str:
    """SCOPE_ID 第 attempt 次建会话的请求名。"""
    return f"gherkai:{RUN}:{SCOPE_HASH}:{attempt}:{SCOPE_ENCODED}"


def _opened(sid: str) -> dict:
    return {"type": "session_opened", "scopeId": SCOPE_ID, "sessionId": sid, "name": sid, "origin": "created"}


def _closed(sid: str, release: str = "confirmed") -> dict:
    return {"type": "session_closed", "scopeId": SCOPE_ID, "sessionId": sid, "name": sid, "release": release}


def _scope_started(sid: str) -> dict:
    return {"type": "scope_started", "scopeId": SCOPE_ID, "sessionId": sid}


def _scenario_started(i: int = 0) -> dict:
    return {"type": "scenario_started", "scenarioId": f"{SCOPE_ID}:{i}"}


def _scenario_done(i: int = 0) -> dict:
    return {"type": "scenario_done", "scenarioId": f"{SCOPE_ID}:{i}", "status": "passed"}


def _scope_done(sid: str) -> dict:
    return {"type": "scope_done", "scopeId": SCOPE_ID, "sessionId": sid}


def _started(sid: str) -> str:
    return f"worker: AgentCore browser session started: {sid}\n"


def _uses_nova(sid: str) -> str:
    return f"worker: AgentCore session {sid} uses Nova Act session nova-sess (trajectory directory name)\n"


def _connect_retry(attempt: int) -> str:
    return f"worker: 建连失败（attempt {attempt}），退避后重试：reset\n"


_STOPPED = "worker: signal 15 received, cooperative stop — session shutdown complete\n"
_NORMAL_STDERR = _started("sess-1") + _uses_nova("sess-1")
# 一个 scenario 的 job 走完的整份事件与假 SDK 上的整份调用序列
_NORMAL_EVENTS = [_opened("sess-1"), _scope_started("sess-1"), _scenario_started(), _scenario_done(), _closed("sess-1"),
                  _scope_done("sess-1")]
_NORMAL_TRACE = [("start", _name(1)), ("emit", "session_opened"), ("ws_headers",), ("nova_init",), ("emit", "scope_started"),
                 ("emit", "scenario_started"), ("run_scenario", f"{SCOPE_ID}:0"), ("emit", "scenario_done"), ("nova_exit",),
                 ("stop", "sess-1"), ("emit", "session_closed"), ("emit", "scope_done")]
# 建连四次都失败时每个会话的调用序列：Start、发 session_opened、取连接头、建 NovaAct 连接时失败、Stop、发 session_closed
_EXHAUSTED_TRACE = [t for n in (1, 2, 3, 4) for t in (("start", _name(n)), ("emit", "session_opened"), ("ws_headers",),
                                                      ("stop", f"sess-{n}"), ("emit", "session_closed"))]


def test_normal_path_pairs_the_session_and_closes_it_before_scope_done(world):
    assert typed((_main(world), world.sink.events)) == (Exit(0, "", _NORMAL_STDERR), _NORMAL_EVENTS)


def test_session_opened_follows_start_before_any_long_running_step(world):
    """Start 返回后、取连接头与进 NovaAct 之前就发：建连中途被打断时血缘已在 core 手里。"""
    assert typed((_main(world), world.trace)) == (Exit(0, "", _NORMAL_STDERR), _NORMAL_TRACE)


def test_every_start_carries_the_request_name_and_nothing_else(world):
    # 不带 profile 配置、用默认浏览器标识；请求名 88 个字符，在 100 的上限之内
    assert typed((_main(world), world.start_kwargs)) == (
        Exit(0, "", _NORMAL_STDERR), [{"name": f"gherkai:{RUN}:7fc784e2aab2f3cb:1:features%2F%E7%99%BB%E5%BD%95.feature"}])


def test_start_sets_session_timeout_from_job_budget(world):
    """job 有墙钟预算时 Start 带 session_timeout_seconds（预算加余量，ADR 0024 终止契约「泄漏兜底」条）；预算为空时不传（上一例）。"""
    world.job = json.dumps({**json.loads(_job()), "timeoutS": 300})
    assert typed((_main(world), world.start_kwargs)) == (
        Exit(0, "", _NORMAL_STDERR), [{"name": _name(1), "session_timeout_seconds": 420}])


def test_browser_session_timeout_matches_shared_fixture():
    """取值规则与 Midscene 桌面 worker 对拍（engines/fixtures/browser-session-timeout.json）：余量、区间与各用例一致。"""
    import pathlib
    fx = json.loads((pathlib.Path(__file__).resolve().parents[2] / "fixtures" / "browser-session-timeout.json").read_text(encoding="utf-8"))
    assert typed((rs.BROWSER_SESSION_TIMEOUT_MARGIN_S, rs.BROWSER_SESSION_TIMEOUT_MIN_S, rs.BROWSER_SESSION_TIMEOUT_MAX_S)) == (fx["margin_s"], fx["min_s"], fx["max_s"])
    for case in fx["cases"]:
        assert typed(rs.browser_session_timeout_s(case["timeout_s"])) == case["expected"], case


def test_long_scope_id_still_fits_the_agentcore_name_limit(world):
    scope_id = "features/" + "很长的场景目录/" * 30 + "x.feature"
    world.job = _job(scope_id=scope_id)
    # 固定四段 51 个字符，编码段放得下「features/」与 4 个完整的汉字，共 98 个字符；第 5 个汉字编码后超出 100 的上限
    assert typed((_main(world), world.start_kwargs)) == (
        Exit(0, "", _NORMAL_STDERR), [{"name": f"gherkai:{RUN}:{_h(scope_id)}:1:features%2F%E5%BE%88%E9%95%BF%E7%9A%84%E5%9C%BA"}])


def test_stop_failure_closes_the_session_unconfirmed_keeps_the_verdict_and_exits_1(world):
    world.stop_plan = [RuntimeError("AccessDenied")]
    # 释放结果先于 scope_done 写进事件流
    assert typed((_main(world), world.sink.events)) == (
        Exit(1, "", _NORMAL_STDERR + "worker: AgentCore 会话释放出错（退出码将为 1）：RuntimeError: AccessDenied\n"),
        [_opened("sess-1"), _scope_started("sess-1"), _scenario_started(), _scenario_done(), _closed("sess-1", "unconfirmed"),
         _scope_done("sess-1")])


def test_stop_over_budget_is_unconfirmed(world, monkeypatch):
    monkeypatch.setattr(rs, "SESSION_STOP_BUDGET_S", 0.05)
    world.stop_plan = [lambda: threading.Event().wait(0.5)]
    assert typed((_main(world), world.sink.events)) == (
        Exit(1, "", _NORMAL_STDERR + "worker: AgentCore 会话释放出错（退出码将为 1）：TimeoutError: StopBrowserSession 超过 0.05 秒"
                                     "未返回（会话 sess-1 可能泄漏）\n"),
        [_opened("sess-1"), _scope_started("sess-1"), _scenario_started(), _scenario_done(), _closed("sess-1", "unconfirmed"),
         _scope_done("sess-1")])


def test_novaact_close_failure_alone_does_not_unconfirm_a_stopped_session(world, monkeypatch):
    """确认只认 StopBrowserSession 成功：关 NovaAct 连接出错仍记释放失败（退出码 1），但会话本身已停、记 confirmed。"""
    class _LeakyNova(_Nova):
        def __exit__(self, *a):
            super().__exit__(*a)
            raise RuntimeError("cdp close failed")

    monkeypatch.setattr(rs, "NovaAct", lambda **k: _LeakyNova(world))
    assert typed((_main(world), world.sink.events)) == (
        Exit(1, "", _NORMAL_STDERR + "worker: 浏览器会话释放出错（退出码将为 1）：RuntimeError: cdp close failed\n"), _NORMAL_EVENTS)


def test_stop_signal_between_scenarios_pairs_the_session_without_scope_done(world, monkeypatch):
    """停止信号落在第一个 scenario 执行期间、而它已完整执行：照发它的 scenario_done，不再执行第二个，不发 scope_done。"""
    world.job = _job(n_scenarios=2)

    def stop_after_first(nova, sid, steps, votes_n, sink, *, scope_id):
        world.trace.append(("run_scenario", sid))
        _stop_signal()
        return ["passed"], True

    monkeypatch.setattr(rs, "_run_scenario", stop_after_first)
    assert typed((_main(world), world.sink.events, world.trace)) == (
        Exit(0, "", _NORMAL_STDERR + _STOPPED),
        [_opened("sess-1"), _scope_started("sess-1"), _scenario_started(0), _scenario_done(0), _closed("sess-1")],
        _NORMAL_TRACE[:-1])


def test_stop_signal_with_a_failed_stop_exits_1(world, monkeypatch):
    world.stop_plan = [ConnectionError("reset")]
    monkeypatch.setattr(rs, "_run_scenario", lambda *a, **k: _stop_signal() or (["passed"], False))
    got = _main(world)
    # 标准错误不在比较之内：会话没有确认释放时，停止路径的末行照样写「session shutdown complete」，与前一行的说明相矛盾，这一句
    # 不写进期望
    assert typed((got.code, got.out, world.sink.events)) == (
        1, "", [_opened("sess-1"), _scope_started("sess-1"), _scenario_started(), _closed("sess-1", "unconfirmed")])


def test_warmup_failure_releases_and_pairs_the_session_before_scope_done(world, monkeypatch):
    world.page = _Page([401], [C.WARMUP_TITLES["auth_required"]])
    monkeypatch.setenv(C.EXTRA_HTTP_HEADERS_ENV, '{"ngrok-skip-browser-warning": "1"}')
    monkeypatch.setenv(C.SESSION_WARMUP_URL_ENV, WARMUP_URL)
    rejected = ("隧道会话预热被拒绝：访问令牌或会话 cookie 不被边缘节点接受——后端与命令行工具的隧道配置不一致，或隧道已重建；"
                "请核对隧道配置后重新提交这次运行")
    assert typed((_main(world), world.sink.events)) == (
        Exit(0, "", _NORMAL_STDERR + f"worker: tunnel warmup failed — precheck_failed: {rejected}\n"),
        [_opened("sess-1"), _closed("sess-1"),
         {"type": "scope_done", "scopeId": SCOPE_ID, "sessionId": "sess-1", "status": "error", "errorType": "precheck_failed",
          "message": rejected}])


def test_stop_signal_during_warmup_pairs_the_session_only(world, monkeypatch):
    class _StopPage(_Page):
        def goto(self, url, **kw):
            _stop_signal()
            return super().goto(url, **kw)

    world.page = _StopPage([200], ["gherkai-tunnel-warmup"])
    monkeypatch.setenv(C.EXTRA_HTTP_HEADERS_ENV, '{"ngrok-skip-browser-warning": "1"}')
    monkeypatch.setenv(C.SESSION_WARMUP_URL_ENV, WARMUP_URL)
    assert typed((_main(world), world.sink.events)) == (Exit(0, "", _NORMAL_STDERR + _STOPPED), [_opened("sess-1"), _closed("sess-1")])


def test_scope_started_emit_failure_is_not_retried_as_a_connect_failure(world, monkeypatch):
    """scope_started 的 emit 自身抛错（事件管道已断，BrokenPipeError 是 ConnectionError 的子类）：结果不确定，按已越过重试域
    边界处理（ADR 0028）——不再建一个计费会话、不发第二条 scope_started，异常原样冒泡；这次的会话照常释放并配对。

    异常从入口冒出，真实进程里由解释器写回溯、以 1 退出；执行入口不仿真这一段，所以这里比冒出的异常，与它冒出之前两条流上写出的
    全文。"""
    monkeypatch.setattr(rs, "_backoff_interrupted", lambda attempt: False)
    emit = world.sink.emit

    def broken_on_scope_started(ev):
        if ev["type"] == "scope_started":
            raise BrokenPipeError("events pipe closed")
        emit(ev)

    monkeypatch.setattr(world.sink, "emit", broken_on_scope_started)
    got = raised_exit(rs.main, [], stdin=world.job.encode("utf-8") + b"\n")
    assert typed((got, world.n_start, world.sink.events)) == (
        CallExit(Raised(BrokenPipeError, "events pipe closed"), "", _NORMAL_STDERR), 1, [_opened("sess-1"), _closed("sess-1")])


def test_connect_retry_pairs_the_discarded_attempt_and_names_each_attempt(world):
    world.nova_plan = [ConnectionError("reset")]
    assert typed((_main(world), world.sink.events, world.start_kwargs)) == (
        Exit(0, "", _started("sess-1") + _connect_retry(1) + _started("sess-2") + _uses_nova("sess-2")),
        [_opened("sess-1"), _closed("sess-1"), _opened("sess-2"), _scope_started("sess-2"), _scenario_started(), _scenario_done(),
         _closed("sess-2"), _scope_done("sess-2")],
        [{"name": _name(1)}, {"name": _name(2)}])


def test_discarded_attempt_with_a_failed_stop_is_unconfirmed_and_exits_1(world):
    world.nova_plan = [ConnectionError("reset")]
    world.stop_plan = [RuntimeError("stop failed")]
    assert typed((_main(world), world.sink.events)) == (
        Exit(1, "", _started("sess-1") + "worker: AgentCore 会话释放出错（退出码将为 1）：RuntimeError: stop failed\n"
             + _connect_retry(1) + _started("sess-2") + _uses_nova("sess-2")),
        [_opened("sess-1"), _closed("sess-1", "unconfirmed"), _opened("sess-2"), _scope_started("sess-2"), _scenario_started(),
         _scenario_done(), _closed("sess-2"), _scope_done("sess-2")])


def test_connect_exhaustion_keeps_exit_80_with_every_session_paired_and_confirmed(world, monkeypatch):
    monkeypatch.setattr(rs, "_backoff_interrupted", lambda attempt: False)
    world.nova_plan = [ConnectionError("reset")] * rs._CONNECT_ATTEMPTS
    assert typed((_main(world), world.sink.events, world.trace)) == (
        Exit(80, "", _started("sess-1") + _connect_retry(1) + _started("sess-2") + _connect_retry(2) + _started("sess-3")
             + _connect_retry(3) + _started("sess-4") + "worker: 建连重试耗尽（4 次），网络/SSL 瞬时故障：reset\n"
             "worker: connect retries exhausted, exiting with network code\n"),
        [ev for sid in ("sess-1", "sess-2", "sess-3", "sess-4") for ev in (_opened(sid), _closed(sid))], _EXHAUSTED_TRACE)


def test_connect_exhaustion_with_an_unconfirmed_session_exits_1(world, monkeypatch):
    monkeypatch.setattr(rs, "_backoff_interrupted", lambda attempt: False)
    world.nova_plan = [ConnectionError("reset")] * rs._CONNECT_ATTEMPTS
    world.stop_plan = [None, RuntimeError("stop failed")]
    assert typed((_main(world), world.sink.events, world.trace)) == (
        Exit(1, "", _started("sess-1") + _connect_retry(1) + _started("sess-2")
             + "worker: AgentCore 会话释放出错（退出码将为 1）：RuntimeError: stop failed\n" + _connect_retry(2) + _started("sess-3")
             + _connect_retry(3) + _started("sess-4") + "worker: 建连重试耗尽（4 次），网络/SSL 瞬时故障：reset\n"
             "worker: connect retries exhausted, but a session release failed earlier — exiting with code 1\n"),
        [_opened("sess-1"), _closed("sess-1"), _opened("sess-2"), _closed("sess-2", "unconfirmed"), _opened("sess-3"),
         _closed("sess-3"), _opened("sess-4"), _closed("sess-4")],
        _EXHAUSTED_TRACE)


def test_start_failure_has_no_session_and_no_session_events(world, monkeypatch):
    monkeypatch.setattr(rs, "_backoff_interrupted", lambda attempt: False)
    world.start_plan = [ConnectionError("reset")] * rs._CONNECT_ATTEMPTS
    assert typed((_main(world), world.sink.events, world.trace)) == (
        Exit(80, "", _connect_retry(1) + _connect_retry(2) + _connect_retry(3)
             + "worker: 建连重试耗尽（4 次），网络/SSL 瞬时故障：reset\nworker: connect retries exhausted, exiting with network code\n"),
        [], [("start", _name(n)) for n in (1, 2, 3, 4)])


def test_stop_signal_while_start_is_unanswered_emits_one_attempted_pair_and_exits_1(world, monkeypatch):
    """Start 已发出、停止信号到达、等待窗口内仍没有返回：会话 id 不在手里，发一对 attempted（sessionId 为 null、name 取请求名），
    不发 Stop、不进 NovaAct，以退出码 1 结束；等待有界，不等 Start 返回。"""
    monkeypatch.setattr(rs, "START_SETTLE_S", 0.2)
    unblock = threading.Event()

    def hang():
        _stop_signal()
        unblock.wait(10)

    world.start_plan = [hang]
    t0 = time.monotonic()
    try:
        got = _main(world)
        elapsed = time.monotonic() - t0
    finally:
        unblock.set()
    # 标准错误不在比较之内：会话是否已建立无法确认时，停止路径的末行照样写「session shutdown complete」，与前一行的说明相矛盾，
    # 这一句不写进期望
    assert typed((got.code, got.out, world.sink.events, world.trace)) == (
        1, "",
        [{"type": "session_opened", "scopeId": SCOPE_ID, "sessionId": None, "name": _name(1), "origin": "attempted"},
         {"type": "session_closed", "scopeId": SCOPE_ID, "sessionId": None, "name": _name(1), "release": "unconfirmed"}],
        [("start", _name(1)), ("emit", "session_opened"), ("emit", "session_closed")])
    assert elapsed < 5


def test_stop_signal_while_start_answers_within_the_window_pairs_a_created_session(world, monkeypatch):
    """停止信号到达时 Start 在途、在等待窗口内返回：会话已建起，发 session_opened（血缘）后直接按停止释放——不取连接头、不建
    NovaAct 连接、不发 scope_started（它表示被测对象已就绪、下一事件是首个 scenario_started，ADR 0051 决策 4），以 0 退出。"""
    monkeypatch.setattr(rs, "START_SETTLE_S", 2.0)

    def late():
        _stop_signal()
        time.sleep(0.1)

    world.start_plan = [late]
    assert typed((_main(world), world.sink.events, world.trace)) == (
        Exit(0, "", _started("sess-1") + _STOPPED), [_opened("sess-1"), _closed("sess-1")],
        [("start", _name(1)), ("emit", "session_opened"), ("stop", "sess-1"), ("emit", "session_closed")])


@pytest.mark.parametrize(("arrival", "stderr"), [
    ("novaact_connect", _NORMAL_STDERR + _STOPPED),
    ("extra_headers", _NORMAL_STDERR + _STOPPED),
    ("warmup_leave", _NORMAL_STDERR + "worker: tunnel warmup ready\n" + _STOPPED),
])
def test_stop_signal_after_start_but_before_scope_started_pairs_the_session_without_scope_started(world, monkeypatch, arrival,
                                                                                                    stderr):
    """停止信号落在会话建立之后、scope_started 之前的任一处（建 NovaAct 连接、设置额外请求头、预热就绪后离开预热页）：
    不发 scope_started、不进 scenario，关掉 NovaAct 连接并释放会话，会话照样成对，以 0 退出。"""
    if arrival == "novaact_connect":
        def nova_factory(**k):
            _stop_signal()
            return _Nova(world)

        monkeypatch.setattr(rs, "NovaAct", nova_factory)
    elif arrival == "extra_headers":
        world.page.context = type("Ctx", (), {"set_extra_http_headers": staticmethod(lambda h: _stop_signal())})()
        monkeypatch.setenv(C.EXTRA_HTTP_HEADERS_ENV, '{"ngrok-skip-browser-warning": "1"}')
        monkeypatch.setenv(C.SESSION_WARMUP_URL_ENV, WARMUP_URL)  # 带额外请求头的 job 总有预热地址
    else:
        class _StopOnLeavePage(_Page):
            def goto(self, url, **kw):
                if url == "about:blank":  # 预热已读到就绪标记，正在离开预热页
                    _stop_signal()
                return super().goto(url, **kw)

        world.page = _StopOnLeavePage([200], [C.WARMUP_TITLES["ready"]])
        monkeypatch.setenv(C.SESSION_WARMUP_URL_ENV, WARMUP_URL)
    assert typed((_main(world), world.sink.events, world.trace)) == (
        Exit(0, "", stderr), [_opened("sess-1"), _closed("sess-1")],
        [("start", _name(1)), ("emit", "session_opened"), ("ws_headers",), ("nova_init",), ("nova_exit",), ("stop", "sess-1"),
         ("emit", "session_closed")])


def test_start_raising_after_the_stop_signal_is_a_plain_connect_failure(world, monkeypatch):
    """停止信号后 Start 在窗口内报错：没有会话、结果已知，不发 attempted，按停止路径以 0 退出。"""
    monkeypatch.setattr(rs, "START_SETTLE_S", 2.0)

    def fail():
        _stop_signal()
        raise ConnectionError("reset")

    world.start_plan = [fail]
    assert typed((_main(world), world.sink.events)) == (Exit(0, "", _connect_retry(1) + _STOPPED), [])


# 缺 RUN_ID 时 worker 写到标准错误的整份内容：点名缺的变量与 worker 的两条启动途径，不提版本
_MISSING_RUN_ID_STDERR = ("worker: 缺少环境变量 RUN_ID（本次运行的编号），无法为浏览器会话命名。worker 应由 gherkai 命令行工具或云端后端启动，"
                          "两者都会设置该变量。\n")


def test_missing_run_id_fails_before_any_session_with_a_product_message(world, monkeypatch):
    """夹具里的桌面 job（engines/fixtures/job-lines.json 的 jobs.desktop），RUN_ID 缺失或为空：main() 以 1 结束；事件用真实的事件出口
    （不设 EVENTS_FD 时写到标准输出），标准输出为空即一条事件也没有发；标准错误恰是那一行；SDK 的调用边界（BrowserClient 与 NovaAct）
    上整份调用序列为空，即没有建会话。"""
    from gherkai_worker_novaact.lib.event_sink import EventSink

    job = json.loads((Path(__file__).resolve().parents[2] / "fixtures" / "job-lines.json").read_text(encoding="utf-8"))["jobs"]["desktop"]
    world.job = json.dumps(job, ensure_ascii=False)
    monkeypatch.setattr(rs, "EventSink", EventSink)
    monkeypatch.delenv("EVENTS_FD", raising=False)
    monkeypatch.delenv("EVENTS_DDB_TABLE", raising=False)
    for value in (None, ""):
        if value is None:
            monkeypatch.delenv("RUN_ID", raising=False)
        else:
            monkeypatch.setenv("RUN_ID", value)
        assert typed((_main(world), world.trace)) == (Exit(1, "", _MISSING_RUN_ID_STDERR), []), value


def test_missing_run_id_main_entry_exits_1_with_one_sentence_before_any_session(tmp_path):
    """真子进程：夹具里的桌面 job、不设 RUN_ID，以 1 退出，标准输出为空（不发事件），标准错误恰是那一行。HOME 指向临时目录、不给凭证、
    关掉实例元数据：这一步若排到了建会话之后，会话也建不起来。Midscene 侧 run-scope.test.mts 在它的真入口上做同样的核对。"""
    job = json.loads((Path(__file__).resolve().parents[2] / "fixtures" / "job-lines.json").read_text(encoding="utf-8"))["jobs"]["desktop"]
    env = worker_env(HOME=str(tmp_path), AWS_CONFIG_FILE=str(tmp_path / "absent"), AWS_SHARED_CREDENTIALS_FILE=str(tmp_path / "absent"),
                     RUN_ID=None)
    got = novaact_worker_exit(stdin=json.dumps(job, ensure_ascii=False) + "\n", env=env, cwd=tmp_path)
    assert typed(got) == WorkerExit(1, "", _MISSING_RUN_ID_STDERR)


def test_precheck_rejection_does_not_need_run_id(world, monkeypatch):
    """目标不受支持的拒绝发生在读 RUN_ID 之前：job 行形态完整（android/web 带完整的设备请求），没有 RUN_ID 也只得到那一句拒绝。"""
    monkeypatch.delenv("RUN_ID", raising=False)
    job = json.loads(_job(target={"device": "android", "uiKind": "web"}))
    job["deviceRequest"] = {"provider": "aws-device-farm", "billingMethod": "METERED",
                            "projectArn": "arn:aws:devicefarm:us-west-2:123456789012:project:p", "acquireTimeoutS": 600, "osVersion": "15"}
    world.job = json.dumps(job)
    refusal = "这个 worker 不支持在 Android 网页上执行测试（它支持：桌面网页）。请改用支持该目标的引擎。"
    assert typed((_main(world), world.sink.events)) == (
        Exit(0, "", f"worker: precheck failed — {refusal}\n"),
        [{"type": "scope_done", "scopeId": SCOPE_ID, "status": "error", "errorType": "precheck_failed", "message": refusal}])


# ---- main 级：job 的 assertionVotes 传到 AI 断言这一步 ----

class _Answer:
    """act / act_get 的替身返回值：只带判定所需的两项，不带 metadata（不计成本、不收轨迹）。"""

    def __init__(self, value: bool):
        self.matches_schema = True
        self.parsed_response = value
        self.metadata = None


def test_job_assertion_votes_reach_the_ai_assertion_through_main(world, monkeypatch):
    """job 的 assertionVotes 为 3：main 读出它、经真实的 scenario 与 step 派发交给 AI 断言，Then 投满三票，step_done 的票数总数为 3；
    同一 scenario 里的动作步不带票数（core 不核这几项，ADR 0024「事件的读法」条「不核」一段，由 worker 的测试守）。"""
    calls: list[str] = []
    ballots = iter([True, False, True])

    class _VotingNova(_Nova):
        def act(self, instr, timeout=None):
            calls.append("act")
            return _Answer(True)

        def act_get(self, instr, schema, timeout=None):
            calls.append("act_get")
            return _Answer(next(ballots))

    monkeypatch.setattr(rs, "NovaAct", lambda **k: _VotingNova(world))
    monkeypatch.setattr(rs, "_run_scenario", _REAL_RUN_SCENARIO)
    monkeypatch.setenv("GHERKAI_NO_ARTIFACTS", "1")  # 不产轨迹与证据：本例只看判定与票数
    job = json.loads(_job())
    job["assertionVotes"] = 3
    job["scenarios"][0]["steps"] = [{"index": 0, "keyword": "When", "text": "打开设置"},
                                    {"index": 1, "keyword": "Then", "text": "设置页已打开"}]
    world.job = json.dumps(job)
    sc_id = f"{SCOPE_ID}:0"
    assert typed((_main(world), list(calls), world.sink.events)) == (
        Exit(0, "", _NORMAL_STDERR), ["act", "act_get", "act_get", "act_get"],
        [_opened("sess-1"), _scope_started("sess-1"), _scenario_started(),
         {"type": "step_started", "scenarioId": sc_id, "stepIndex": 0},
         {"type": "step_done", "scenarioId": sc_id, "stepIndex": 0, "status": "passed"},
         {"type": "step_started", "scenarioId": sc_id, "stepIndex": 1},
         {"type": "step_done", "scenarioId": sc_id, "stepIndex": 1, "status": "passed", "votes": {"yes": 2, "total": 3}},
         _scenario_done(), _closed("sess-1"), _scope_done("sess-1")])


# worker 子进程的模块搜索路径最前面放的 sitecustomize：解释器启动时导入 run_scope，把会话与 SDK 的四个入口换成替身（工作流定义、
# Workflow、AgentCore 的 BrowserClient、NovaAct）。python -m 入口、从 stdin 的原始字节读 job、自检、step 派发与写到标准输出的事件出口
# 都照真实的执行。Start 给 sess-1、Stop 成功；每次 AI 断言投「是」，并往 GHERKAI_TEST_CALLS_FILE 追加一行调用名。要换的名字不在模块上时
# 启动即抛错，子进程以非零退出码结束。只用 ASCII。
_NOVA_STAND_INS = r'''
import os
from gherkai_worker_novaact import run_scope as rs

for _name in ("ensure_workflow_definition", "Workflow", "BrowserClient", "NovaAct"):
    if not hasattr(rs, _name):
        raise RuntimeError("run_scope has no " + _name)


def _record(name):
    with open(os.environ["GHERKAI_TEST_CALLS_FILE"], "a", encoding="utf-8") as f:
        f.write(name + "\n")


class _Workflow:
    def __init__(self, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class _BrowserClient:
    def __init__(self, region=None):
        self.session_id = self.identifier = None

    def start(self, **kwargs):
        self.identifier, self.session_id = "aws.browser.v1", "sess-1"
        return self.session_id

    def generate_ws_headers(self):
        return ("ws://stand-in", {})

    def stop(self):
        self.session_id = self.identifier = None
        return True


class _Answer:
    matches_schema = True
    parsed_response = True
    metadata = None


class _NovaAct:
    def __init__(self, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def get_session_id(self):
        return "nova-sess"

    def act(self, instruction, **kwargs):
        _record("act")
        return _Answer()

    def act_get(self, instruction, schema, **kwargs):
        _record("act_get")
        return _Answer()


rs.ensure_workflow_definition = lambda *args, **kwargs: None
rs.Workflow = _Workflow
rs.BrowserClient = _BrowserClient
rs.NovaAct = _NovaAct
'''

_GOLDEN_DESKTOP = json.loads((Path(__file__).resolve().parents[2] / "fixtures" / "job-lines.json").read_text(encoding="utf-8"))["jobs"]["desktop"]


@pytest.mark.parametrize("votes", ["null", "absent"])
def test_job_without_assertion_votes_reaches_the_ai_assertion_as_a_single_vote(tmp_path, votes):
    """assertionVotes 是可省键：golden 里桌面那份 job 只留一个 Then 步、缺省它（为 null 或键不在）时，真实子进程过了自检，主流程读作 1，
    这一步只发一次 AI 断言调用，step_done 带 votes {yes: 1, total: 1}。job 行按 core 写 job 行的写法（json.dumps，非 ASCII 字符原样）
    写出，与 Midscene 一侧的同名用例送同一份字节；退出码、整个标准输出（不设 EVENTS_FD，事件写到标准输出）、整个标准错误与 AI 断言的
    调用序列整份比对，标准输出按原文比，1 写成 1.0 或 true 都不相等。子进程里只有会话与 SDK 换成替身（见 _NOVA_STAND_INS）。"""
    hook = tmp_path / "hook"
    hook.mkdir()
    (hook / "sitecustomize.py").write_text(_NOVA_STAND_INS, encoding="utf-8")
    calls = tmp_path / "calls.txt"
    calls.write_text("", encoding="utf-8")
    job = copy.deepcopy(_GOLDEN_DESKTOP)
    job["scenarios"] = [{"id": "f.feature:3", "name": "s", "steps": [{"index": 0, "keyword": "Then", "text": "看到标题"}]}]
    if votes == "null":
        job["assertionVotes"] = None
    else:
        del job["assertionVotes"]
    env = worker_env(PYTHONPATH=os.pathsep.join(p for p in (str(hook), os.environ.get("PYTHONPATH")) if p),
                     HOME=str(tmp_path), TMPDIR=str(tmp_path), RUN_ID=RUN, AWS_REGION="us-east-1",
                     AWS_ENDPOINT_URL="http://127.0.0.1:9", GHERKAI_NO_ARTIFACTS="1", GHERKAI_TEST_CALLS_FILE=str(calls))
    got = novaact_worker_exit(stdin=json.dumps(job, ensure_ascii=False) + "\n", env=env)
    stdout = "".join(f"{line}\n" for line in [
        '{"type": "session_opened", "scopeId": "web", "sessionId": "sess-1", "name": "sess-1", "origin": "created"}',
        '{"type": "scope_started", "scopeId": "web", "sessionId": "sess-1"}',
        '{"type": "scenario_started", "scenarioId": "f.feature:3"}',
        '{"type": "step_started", "scenarioId": "f.feature:3", "stepIndex": 0}',
        '{"type": "step_done", "scenarioId": "f.feature:3", "stepIndex": 0, "status": "passed", "votes": {"yes": 1, "total": 1}}',
        '{"type": "scenario_done", "scenarioId": "f.feature:3", "status": "passed"}',
        '{"type": "session_closed", "scopeId": "web", "sessionId": "sess-1", "name": "sess-1", "release": "confirmed"}',
        '{"type": "scope_done", "scopeId": "web", "sessionId": "sess-1"}',
    ])
    stderr = ("worker: AgentCore browser session started: sess-1\n"
              "worker: AgentCore session sess-1 uses Nova Act session nova-sess (trajectory directory name)\n")
    assert typed((got, calls.read_bytes().decode("utf-8"))) == (WorkerExit(0, stdout, stderr), "act_get\n")
