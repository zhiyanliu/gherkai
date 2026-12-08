"""_run_step 派发分支 + 投票多数票数学单测（ADR 0024/0014/0028）。

与 Midscene 引擎 run-scope.test.ts **对称**：纯逻辑、注 fake nova、不连 AWS、零费用。
覆盖 v1.0 最核心、最易回归的派发逻辑——四条互斥分支 + 投票判定 yes>votes_n/2 + 异常网络分类。
事件经注入的 fake sink（_FakeSink，fixture `captured`）收集读回——sink 作参数注入 _run_step/_run_scenario
（对称 Midscene testSink；ADR 0024 I/O 边缘可注入接口，此前 emit 是模块级、迁移后可注 fake 打桩）。说明的截断与整行的脱敏在真实的
事件出口里，核它们的用例经 `_through_the_sink` 把真实的 EventSink 接到内存里的事件通道上。
"""
import io
import sys
from pathlib import Path

import pytest

from gherkai_worker_novaact import deterministic as _d
from gherkai_worker_novaact import run_scope as rs
from gherkai_worker_novaact.lib.event_sink import EventSink

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "cli" / "tests"))
from _exits import CallExit, call_exit, json_lines, typed  # noqa: E402


class _Meta:
    def __init__(self, tw):
        self.time_worked_s = tw
        self.trajectory_file_path = None  # _collect_traj 取它，None 即不收


class _FakeResult:
    """模拟 nova.act_get 返回：带 matches_schema/parsed_response（投票布尔依据）+ metadata（成本/trajectory）。"""
    def __init__(self, value: bool, tw=None):
        self.matches_schema = True
        self.parsed_response = value
        self.metadata = _Meta(tw) if tw is not None else None


class _FakeNova:
    """注入 fake：act_get 按布尔序列逐票回；act/go_to_url 记调用。act 可设异常模拟中途失败。
    tw_seq：每票 time_worked_s（测成本累加），None 则该票无成本。"""
    def __init__(self, bool_seq=(), act_raises=None, tw_seq=None):
        self._seq = list(bool_seq)
        self._tw = list(tw_seq) if tw_seq else None
        self._i = 0
        self.calls = []
        self._act_raises = act_raises

    def go_to_url(self, url):
        self.calls.append(("go_to_url", url))

    def act(self, instr, timeout=None):  # timeout：ADR 0024 act 有界返回（worker 传 ACT_TIMEOUT_S）
        self.calls.append(("act", instr))
        self.last_timeout = timeout
        if self._act_raises:
            raise self._act_raises
        return _FakeResult(True)

    def act_get(self, instr, schema, timeout=None):  # timeout：同上
        self.calls.append(("act_get", instr))
        self.last_timeout = timeout
        v = self._seq[self._i] if self._i < len(self._seq) else False
        tw = self._tw[self._i] if self._tw and self._i < len(self._tw) else None
        self._i += 1
        return _FakeResult(v, tw=tw)


class _FakeSink:
    """假 EventSink（ADR 0024 I/O 边缘可注入接口，参数注入使测试可注 fake）：emit 收集事件、且 list-like
    （__iter__/索引/clear）——作 sink 传进 _run_step/_run_scenario，同时供 `_done(sink)`/`for e in sink` 断言。"""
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
    def clear(self):
        self._evts.clear()


@pytest.fixture
def captured():
    """假 sink：收集 _run_step/_run_scenario 经 sink.emit 吐的事件供断言（作 sink 参数注入，对称 Midscene）。"""
    return _FakeSink()


def _step(keyword, text, index=0):
    return {"index": index, "keyword": keyword, "text": text}


def _done(evts):
    return next(e for e in evts if e["type"] == "step_done")


# ---- 派发分支 ----
def test_given_url_goes_to_nav_no_ai(captured):
    """内建导航（ADR 0020 第 3 条）：Given / When 后整句是一个地址，加不加引号都走 go_to_url、不调 AI。"""
    for text in ('"https://example.com"', "https://example.com", '  "https://example.com/a?b=1&c=2"  '):
        nova = _FakeNova(); captured.clear()
        r = rs._run_step(nova, "sc:0", _step("Given", text), 1, captured)
        assert r == "passed", text
        assert nova.calls == [("go_to_url", text.strip().strip('"'))], text  # 不浪费 AI
        assert _done(captured).get("votes") is None  # 确定性导航无 votes
    nova = _FakeNova(); captured.clear()
    assert rs._run_step(nova, "sc:0", _step("When", "http://localhost:3000/login"), 1, captured) == "passed"
    assert nova.calls == [("go_to_url", "http://localhost:3000/login")]


def test_sentence_containing_url_is_not_navigation(captured):
    """句子里还有别的内容 → 不是导航，走 AI（ADR 0020 第 3 条：判据是整句为地址，不是「引号里出现网址」）。"""
    nova = _FakeNova()
    r = rs._run_step(nova, "sc:0", _step("When", '在输入框输入 "https://example.com"'), 1, captured)
    assert r == "passed"
    assert [c[0] for c in nova.calls] == ["act"]  # 交给 AI 动作，没有导航
    nova = _FakeNova(); captured.clear()
    rs._run_step(nova, "sc:0", _step("Given", '"https://example.com"。'), 1, captured)  # 末尾多一个句号：不剥标点
    assert [c[0] for c in nova.calls] == ["act"]
    nova = _FakeNova(); captured.clear()
    rs._run_step(nova, "sc:0", _step("Given", "tel:123"), 1, captured)  # 没有 :// 不是地址
    assert [c[0] for c in nova.calls] == ["act"]
    for text in ("https://example.com/。", "https://example.com/)", "https://en.wikipedia.org/wiki/Foo_(bar)"):
        nova = _FakeNova(); captured.clear()
        rs._run_step(nova, "sc:0", _step("When", text), 1, captured)  # 不带引号、末尾是标点或右括号：不是整句一个地址
        assert [c[0] for c in nova.calls] == ["act"], text


def test_then_with_bare_url_is_error_not_ai(captured):
    """Then 后只有一个地址：命中内建导航但关键字不符（ADR 0050 决策 1）→ error、不转 AI、不导航。"""
    nova = _FakeNova()
    r = rs._run_step(nova, "sc:0", _step("Then", '"https://example.com"'), 1, captured)
    assert r == "error" and nova.calls == []
    ev = _done(captured)
    assert ev["status"] == "error" and ev["errorType"] == "engine_error"
    assert "只在 Given / When 下有意义" in ev["message"] and "当前关键字是 Then" in ev["message"]


def test_navigation_rejects_non_http_scheme_and_unbalanced_quotes(captured):
    """网页目标只能打开 http(s) 地址；引号不配对也记 error（ADR 0020 第 3 条）。"""
    nova = _FakeNova()
    assert rs._run_step(nova, "sc:0", _step("Given", '"shop://product/42"'), 1, captured) == "error"
    assert nova.calls == [] and "只能打开 http(s) 地址" in _done(captured)["message"]
    assert _done(captured)["errorType"] == "engine_error"  # 写法错误是执行错误，不是网络故障、不是断言未过
    for text in ('"https://example.com', 'https://example.com"'):
        nova = _FakeNova(); captured.clear()
        assert rs._run_step(nova, "sc:0", _step("Given", text), 1, captured) == "error", text
        assert nova.calls == [] and "引号不配对" in _done(captured)["message"], text
        assert _done(captured)["errorType"] == "engine_error"


def test_conflict_with_builtin_navigation_is_bounded_engine_error(captured):
    """使用方宽模式与内建导航同时命中（ADR 0022 冲突规则）→ error、engine_error、不转 AI、不导航；消息一行有界、
    不带异常类型名（与 Midscene 侧一致）。"""
    _d.deterministic(r'https?://ssl\.example(?P<rest>[^"]*)', description="测试：与内建导航撞车的宽模式",
                     example="Given https://ssl.example/")(lambda ctx, **groups: None)
    try:
        nova = _FakeNova()
        assert rs._run_step(nova, "sc:0", _step("Given", "https://ssl.example/a"), 1, captured) == "error"
        assert nova.calls == []
        ev = _done(captured)
        assert ev["errorType"] == "engine_error" and "命中多条确定性模式" in ev["message"]
        assert not ev["message"].startswith("Deterministic")
        nova = _FakeNova(); captured.clear()
        rs._run_step(nova, "sc:0", _step("Given", "https://ssl.example/" + "a" * 1000), 1, captured)
        assert len(_done(captured)["message"]) <= 300
    finally:
        _d._REGISTRY[:] = [e for e in _d._REGISTRY if "ssl" not in e.raw]  # 不把测试条目留给同进程的其它测试


def test_deterministic_hit_with_argument_is_error(captured):
    """确定性 step 不接收多行参数（ADR 0024）：带 DataTable / DocString 即记 error，不静默忽略。"""
    nova = _FakeNova()
    step = _step("Given", '"https://example.com"')
    step["argument"] = {"kind": "docString", "content": "x"}
    assert rs._run_step(nova, "sc:0", step, 1, captured) == "error"
    assert nova.calls == [] and "不接受多行参数" in _done(captured)["message"]
    assert _done(captured)["errorType"] == "engine_error"
    nova = _FakeNova(); captured.clear()
    step = _step("Given", '"https://example.com"')
    step["argument"] = {"kind": "dataTable", "rows": [["a", "b"]]}
    assert rs._run_step(nova, "sc:0", step, 1, captured) == "error"
    assert nova.calls == [] and "不接受多行参数" in _done(captured)["message"]


def test_when_natural_language_goes_to_act(captured):
    nova = _FakeNova()
    r = rs._run_step(nova, "sc:0", _step("When", '"搜索 OpenAI"'), 1, captured)
    assert r == "passed"
    assert nova.calls[0][0] == "act"
    assert _done(captured).get("votes") is None  # 动作步无 votes


# ---- 确定性 handler 必须同步（契约见 deterministic.py「handler 约定」）----
# 那个没人 await 的 coroutine 必然引出 RuntimeWarning——它正是本用例要护住的现象，不是测试脏
@pytest.mark.filterwarnings("ignore:coroutine .* was never awaited:RuntimeWarning")
def test_async_deterministic_handler_is_error_not_silent_pass(captured):
    """`async def` 的 handler：coroutine 没人 await → 函数体里的断言压根不执行。

    必须显式记 error（并点明原因），绝不能因为「调用没抛异常」就判 passed——那是最坏的假阳性：
    用例作者以为精确判定在执行，实际什么都没判。（Midscene 侧允许 async，故两侧写法不可互抄。）
    """
    saved = list(_d._REGISTRY)
    try:
        @_d.deterministic(r"^异步判定$", description="测试用：async handler", example="Then 异步判定")
        async def _async_handler(ctx):
            raise AssertionError("这行不会执行到")

        r = rs._run_step(_FakeNova(), "sc:0", _step("Then", "异步判定"), 1, captured)
    finally:
        _d._REGISTRY[:] = saved

    assert r == "error"                      # 不是 passed（静默假阳性），也不是 failed（断言没执行，无从判失败）
    done = _done(captured)
    assert done["status"] == "error" and "不能是 async" in done["message"]
    assert done.get("votes") is None         # 确定性分支命中：没走 AI、不投票


# ---- 投票多数票数学（ADR 0014 边界）----
# 票数与判定相容、票数投满 assertionVotes、只有 AI 断言步带票数：core 不核这几项、照 worker 报的记（ADR 0024「事件的读法」条
# 「不核」一段），由 worker 自己的测试守。下表每一行同时核返回值、事件的判定、事件里的票数与实际投票的次数；失败的行另核说明。
@pytest.mark.parametrize(("ballots", "votes_n", "status", "yes"), [
    ([True], 1, "passed", 1),
    ([False], 1, "failed", 0),
    ([True, True], 2, "passed", 2),
    ([True, False], 2, "failed", 1),  # 平票算失败：1 不大于 2/2（多数票阈值 yes > N/2，ADR 0014；对称 Midscene）
    ([True, False, True], 3, "passed", 2),  # 2 大于 3/2
    ([True, False, False], 3, "failed", 1),
], ids=["1of1", "0of1", "2of2", "tie-1of2", "2of3", "1of3"])
def test_then_step_done_status_agrees_with_its_votes(captured, ballots, votes_n, status, yes):
    nova = _FakeNova(bool_seq=ballots)
    assert rs._run_step(nova, "sc:0", _step("Then", '"对吗"'), votes_n, captured) == status
    assert [c[0] for c in nova.calls] == ["act_get"] * votes_n  # 投满 votes_n 票，不多不少
    ev = _done(captured)
    assert ev["status"] == status
    assert ev["votes"] == {"yes": yes, "total": votes_n}
    if status == "failed":
        assert ev["errorType"] == "assertion_failed"
        assert ev["message"] == f'AI 断言未过多数票（{yes}/{votes_n}）："对吗"'
    else:
        assert "errorType" not in ev and "message" not in ev


@pytest.mark.parametrize("outcome", ["passed", "failed"])
def test_deterministic_then_carries_no_votes(captured, outcome):
    """使用方的确定性 Then 判 passed 或 failed 都不带票数：它不调 AI、不投票，即使 job 要求每个 AI 断言投三票。这一步恰好发一条
    step_done（同一步另发一条，core 会逐条追加、同一步在明细里出现两次），整条比对它的字段。"""
    saved = list(_d._REGISTRY)
    try:
        @_d.deterministic(r"^页面标题是 (?P<title>\S+)$", description="测试：确定性断言", example="Then 页面标题是 首页",
                          keywords=("Then",))
        def _title_is(ctx, title):
            if title != "首页":  # 显式抛出：测试模块里的 assert 语句会被 pytest 改写，说明随之多出比较的细节
                raise AssertionError(f"标题不是首页：{title}")

        nova = _FakeNova(bool_seq=[True, True, True])
        text = "页面标题是 首页" if outcome == "passed" else "页面标题是 设置"
        r = rs._run_step(nova, "sc:0", _step("Then", text), 3, captured)
    finally:
        _d._REGISTRY[:] = saved

    assert r == outcome and nova.calls == []  # 没有调 AI
    expected = {"type": "step_done", "scenarioId": "sc:0", "stepIndex": 0, "status": outcome}
    if outcome == "failed":
        expected |= {"errorType": "assertion_failed", "message": "标题不是首页：设置"}
    done = [e for e in captured if e["type"] == "step_done" and (e["scenarioId"], e["stepIndex"]) == ("sc:0", 0)]
    assert done == [expected]  # 恰好一条，整条比对：没有 votes 键，也没有别的多余字段


def _through_the_sink(nova, step, votes_n=1):
    """经真实的事件出口执行一步：返回 (出口, 写到事件通道上的各条事件, 写进 worker 日志的各行)。说明的截断与整行的脱敏都在事件出口
    （lib/event_sink.py 的 `EventSink.emit`），所以要核它们的用例从这里取事件，不经 `_FakeSink`。"""
    out = io.StringIO()
    logged: list[str] = []
    got = call_exit(rs._run_step, nova, "sc:0", step, votes_n, EventSink(out=out, log=logged.append))
    return got, json_lines(out.getvalue()), logged


def _cut_notice(size: int, full: str) -> str:
    """说明超过事件说明的上限时写进 worker 日志的那一行（lib/event_bounds.py）：size 是完整说明的字节数。"""
    return f"worker: scenario sc:0 的 step 0 的说明长 {size} 字节，超过 8192 字节的上限，上报的说明只保留开头部分；完整说明：{full}"


# 判为 failed 的确定性 step：断言的说明取全部行、折成一行、不按码点截断，处理之后为空串时用 worker 自己的一句（ADR 0042 决策一
# 「一行化规则」取行表）；长度只受事件说明的上限约束（8192 字节，ADR 0024「单条事件的大小」条），所以从真实的事件出口取。第一格是
# Playwright 的 expect 给了自定义说明时的形态（说明、期望值、实际值与调用记录各占一行）；令牌与签名参数的值里带 U+0085、U+FEFF 时
# 整段盖住（一行化之前先对整段原文脱敏）；词间的 U+FEFF 折成空格（空白字符集 W 里有它，Python 的缺省空白集里没有）
@pytest.mark.parametrize(("raised", "message", "logged"), [
    ("购物车数量不对\nExpected value: '2'\nActual value: 3 \nCall log:\n  - Expect \"to_have_text\" with timeout 5000ms\n"
     "  - waiting for locator(\"#count\")\n",
     "购物车数量不对 Expected value: '2' Actual value: 3 Call log: - Expect \"to_have_text\" with timeout 5000ms "
     "- waiting for locator(\"#count\")", []),
    ("原因\r\n\r\n\t \r\n期望 2\r实际 3", "原因 期望 2 实际 3", []),
    ("第一行\n" + "长" * 400, "第一行 " + "长" * 400, []),
    ("期望 2\ufeff实际 3", "期望 2 实际 3", []),
    ("断言未过 https://x.amazonaws.com/remote-endpoint/tok\x85rest\n实际 3",
     "断言未过 https://x.amazonaws.com/remote-endpoint/*** 实际 3", []),
    ("断言未过 https://h/?X-Amz-Signature=ab\ufeffcd&X-Amz-Date=20260101",
     "断言未过 https://h/?X-Amz-Signature=***&X-Amz-Date=20260101", []),
    # 折成一行之后恰是 8192 字节（8184 个码点）：整段写出，排在最后的实际值不丢，不写日志
    ("期望 2\n" + "x" * 8174 + "\n实际 3", "期望 2 " + "x" * 8174 + " 实际 3", []),
    # 折成一行之后是 9018 字节：上报的说明截到 8192 字节之内，折成一行的完整说明写一行日志
    ("期望 2\n" + "x" * 9000 + "\n实际 3", "期望 2 " + "x" * 8183, [_cut_notice(9018, "期望 2 " + "x" * 9000 + " 实际 3")]),
    ("\n\u3000\x85", "确定性断言未过：购物车数量是 3", []),
    ("", "确定性断言未过：购物车数量是 3", []),
], ids=["expect-style", "blank-lines-and-crlf", "longer-than-300", "bom-between-words", "endpoint-token-with-nel",
        "signature-with-bom", "exactly-at-the-limit", "over-the-limit", "blank-after-folding", "empty"])
def test_deterministic_assertion_message_is_folded_into_one_line(raised, message, logged):
    saved = list(_d._REGISTRY)
    try:
        @_d.deterministic(r"^购物车数量是 (?P<n>\d+)$", description="测试：确定性断言", example="Then 购物车数量是 2",
                          keywords=("Then",))
        def _count_is(ctx, n):
            raise AssertionError(raised)

        nova = _FakeNova()
        got = _through_the_sink(nova, _step("Then", "购物车数量是 3"))
    finally:
        _d._REGISTRY[:] = saved

    assert typed((got, nova.calls)) == ((CallExit("failed", "", ""), [
        {"type": "step_started", "scenarioId": "sc:0", "stepIndex": 0},
        {"type": "step_done", "scenarioId": "sc:0", "stepIndex": 0, "status": "failed", "errorType": "assertion_failed",
         "message": message},
    ], logged), [])


# worker 自己拼的句子（AI 断言未过多数票、确定性 step 带了多行参数、断言的说明为空时的那一句）不经一行化规则：嵌进去的 step 正文照原样，
# 与 explain 里这一步的 text 逐字相同（ADR 0042 决策一导言）。Scenario Outline 的单元格写 `\n` 转义时，代入之后的正文里有真实的换行
@pytest.mark.parametrize(("step", "ballots", "calls", "done"), [
    (_step("Then", "页面显示\n成功"), [False], [("act_get", "页面显示\n成功")],
     {"status": "failed", "votes": {"yes": 0, "total": 1}, "errorType": "assertion_failed",
      "message": "AI 断言未过多数票（0/1）：页面显示\n成功"}),
    ({**_step("Then", "购物车\n数量是 3"), "argument": {"kind": "docString", "content": "x"}}, [], [],
     {"status": "error", "errorType": "engine_error", "message": "确定性 step 不接受多行参数（DataTable / DocString）：购物车\n数量是 3"}),
    (_step("Then", "购物车\n数量是 3"), [], [],
     {"status": "failed", "errorType": "assertion_failed", "message": "确定性断言未过：购物车\n数量是 3"}),
], ids=["ai-assertion-votes", "deterministic-with-argument", "blank-assertion-message"])
def test_sentences_the_worker_composes_keep_the_step_text_as_written(step, ballots, calls, done):
    saved = list(_d._REGISTRY)
    try:
        @_d.deterministic(r"^购物车\n数量是 (?P<n>\d+)$", description="测试：确定性断言", example="Then 购物车数量是 2",
                          keywords=("Then",))
        def _count_is(ctx, n):
            raise AssertionError("")

        nova = _FakeNova(bool_seq=ballots)
        got = _through_the_sink(nova, step)
    finally:
        _d._REGISTRY[:] = saved

    assert typed((got, nova.calls)) == ((CallExit(done["status"], "", ""), [
        {"type": "step_started", "scenarioId": "sc:0", "stepIndex": 0},
        {"type": "step_done", "scenarioId": "sc:0", "stepIndex": 0, **done},
    ], []), calls)


# ---- act 中途网络瞬时失败 → error/network_error（ADR 0028 act 中途分类，对称 Midscene）----
def test_act_transient_network_is_network_error(captured):
    import socket
    nova = _FakeNova(act_raises=ConnectionError("reset"))
    r = rs._run_step(nova, "sc:0", _step("When", '"做事"'), 1, captured)
    assert r == "error"
    ev = _done(captured)
    assert ev["status"] == "error" and ev["errorType"] == "network_error"
    # gaierror EAI_AGAIN 也算瞬时（对齐建连路径分类）
    nova2 = _FakeNova(act_raises=socket.gaierror(socket.EAI_AGAIN, "temp"))
    captured.clear()
    assert rs._run_step(nova2, "sc:0", _step("When", '"做事"'), 1, captured) == "error"
    assert _done(captured)["errorType"] == "network_error"


def test_act_non_network_is_engine_error(captured):
    nova = _FakeNova(act_raises=ValueError("AI boom"))
    r = rs._run_step(nova, "sc:0", _step("When", '"做事"'), 1, captured)
    assert r == "error"
    assert _done(captured)["errorType"] == "engine_error"


# 拼进 step_done.message 的类名同样折成一行（ADR 0042 决策一「一行化规则」：取全部行、不截断）；折成空串时按没有类型处理，只留信息，
# 信息也为空时写 Error（与 Midscene 的 errorText 同一规则）。分类照旧按异常本身（ConnectionError 的子类归网络瞬时故障），不看显示的文字
@pytest.mark.parametrize(("name", "base", "raised", "error_type", "message"), [
    ("Upstream\nReset", ConnectionError, "reset\nCall log: ...", "network_error", "Upstream Reset: reset"),
    ("Plugin\nFailure", Exception, "", "engine_error", "Plugin Failure"),
    ("\x85Timeout\u2028Error\ufeff ", Exception, "boom", "engine_error", "Timeout Error: boom"),
    ("\x1f\u3000", Exception, "boom", "engine_error", "boom"),
    ("\x1f\u3000", Exception, "", "engine_error", "Error"),
    ("E" * 400, Exception, "boom", "engine_error", "E" * 400 + ": boom"),
], ids=["line-break-in-name", "line-break-in-name-and-empty-message", "blanks-around-and-inside-name", "blank-name",
        "blank-name-and-empty-message", "name-longer-than-300"])
def test_error_message_folds_the_class_name_into_one_line(captured, name, base, raised, error_type, message):
    nova = _FakeNova(act_raises=type(name, (base,), {})(raised))
    r = rs._run_step(nova, "sc:0", _step("When", '"做事"'), 1, captured)
    assert typed((r, nova.calls, list(captured))) == ("error", [("act", "做事")], [
        {"type": "step_started", "scenarioId": "sc:0", "stepIndex": 0},
        {"type": "step_done", "scenarioId": "sc:0", "stepIndex": 0, "status": "error", "errorType": error_type,
         "message": message},
    ])


# ---- _classify_act_error：SDK 异常树细分（ADR 0024 errorType 细化）----
def test_classify_timeout():
    from nova_act.types.act_errors import ActTimeoutError
    # __new__ 绕过 SDK 构造参数（只测 isinstance 映射，不执行 SDK 逻辑）
    e = ActTimeoutError.__new__(ActTimeoutError)
    assert rs._classify_act_error(e) == "timeout"


def test_classify_guardrail():
    from nova_act.types.act_errors import ActGuardrailsError
    e = ActGuardrailsError.__new__(ActGuardrailsError)
    assert rs._classify_act_error(e) == "guardrail"


def test_classify_network_beats_sdk_type():
    # 网络瞬时优先于 SDK 类型（ConnectionError 即便也是某 SDK 子类，先判 network）
    assert rs._classify_act_error(ConnectionError("reset")) == "network_error"


def test_classify_unknown_falls_back_engine_error():
    assert rs._classify_act_error(ValueError("boom")) == "engine_error"
    from nova_act.types.act_errors import ActError
    assert rs._classify_act_error(ActError.__new__(ActError)) == "engine_error"  # 未细分的 ActError → engine_error


# ---- time_worked_s 成本：多票按累加合计全 N 票（对称 Midscene，修只算最后一票的欠计）----
def test_then_votes3_cost_sums_all_votes(captured):
    nova = _FakeNova(bool_seq=[True, True, True], tw_seq=[1.0, 2.0, 3.0])  # 三票各 1/2/3 秒
    rs._run_step(nova, "sc:0", _step("Then", '"对吗"'), 3, captured)
    ev = _done(captured)
    assert ev["cost"] == {"time_worked_s": 6.0}  # 1+2+3，非旧逻辑的 3.0（只算最后一票）


# ---- step 级 trajectory reportRefs（ADR 0027 下沉）：本 step 的 act 轨迹挂进该 step 的 step_done ----
class _TrajResult:
    """带 trajectory_file_path 的 fake result（.html 不存在 → _collect_traj 回退用 json 路径本身）。"""
    def __init__(self, value, path):
        self.matches_schema = True
        self.parsed_response = value
        self.metadata = type("M", (), {"time_worked_s": None, "trajectory_file_path": path})()


class _TrajNova:
    def __init__(self, paths):
        self._paths = list(paths)
        self._i = 0
    def act_get(self, instr, schema, timeout=None):
        p = self._paths[self._i]; self._i += 1
        return _TrajResult(True, p)
    def act(self, instr, timeout=None):
        return _TrajResult(True, self._paths[0])


def test_step_done_carries_step_level_trajectory_refs(captured):
    # AI 动作步：本 step 的 act 轨迹挂进 step_done.reportRefs（kind=trajectory）
    nova = _TrajNova(["/logs/sess/act_0_trajectory.json"])
    rs._run_step(nova, "sc:0", _step("When", '"做事"'), 1, captured)
    ev = _done(captured)
    assert ev["reportRefs"][0]["kind"] == "trajectory"
    assert ev["reportRefs"][0]["ref"] == "file:///logs/sess/act_0_trajectory.json"  # .html 不存在→回退 json


def test_then_votes_multiple_trajectories_on_one_step(captured):
    # N 票 AI 断言：每票一个 act 轨迹，都挂本 step（一个 step 多个 trajectory，label 编号）
    nova = _TrajNova(["/logs/act_0_trajectory.json", "/logs/act_1_trajectory.json", "/logs/act_2_trajectory.json"])
    rs._run_step(nova, "sc:0", _step("Then", '"对吗"'), 3, captured)
    refs = _done(captured)["reportRefs"]
    assert len(refs) == 3  # 三票三个轨迹，都挂这一个 step
    assert refs[0]["label"] == "trajectory 1" and refs[2]["label"] == "trajectory 3"


def test_deterministic_and_url_steps_have_no_traj_refs(captured):
    # 确定性导航步不调 act → 无 trajectory、step_done 不带 reportRefs
    nova = _FakeNova()
    rs._run_step(nova, "sc:0", _step("Given", '"https://example.com"'), 1, captured)
    assert "reportRefs" not in _done(captured)


# ---- scope 内 step 短路（ADR 0031 决定六 / 0028）：_run_scenario 上游 error 后跳过后续、发 step_skipped ----
class _NavErrorNova:
    """go_to_url 抛异常（模拟导航 SSL 失败 → step error）；act/act_get 记调用（验证短路后不再被调）。"""
    def __init__(self, nav_raises):
        self._nav_raises = nav_raises
        self.act_calls = 0
        self.act_get_calls = 0
    def go_to_url(self, url):
        raise self._nav_raises
    def act(self, instr, timeout=None):
        self.act_calls += 1
        return _FakeResult(True)
    def act_get(self, instr, schema, timeout=None):
        self.act_get_calls += 1
        return _FakeResult(True)


def test_run_scenario_shortcircuits_after_error(captured):
    # 上游 step（导航）error → 后续 step 不调 AI（省钱）、发 step_skipped。判据锁 status==error。
    nova = _NavErrorNova(ConnectionError("SSL reset"))
    steps = [
        _step("Given", '"https://broken.example"', 0),  # 导航失败 → error
        _step("When", '"在页面上操作"', 1),                    # 应被短路（不调 act）
        _step("Then", '"页面有预期内容"', 2),                   # 应被短路（不调 act_get）
    ]
    statuses, completed = rs._run_scenario(nova, "sc:0", steps, votes_n=1, sink=captured)
    # 上游 error 后：AI 一次没调（省钱、不在损坏环境上得出误导性假失败）
    assert nova.act_calls == 0 and nova.act_get_calls == 0
    # step 1/2 发 step_skipped（独立事件，非 step_done）
    skipped = [e for e in captured if e["type"] == "step_skipped"]
    assert [e["stepIndex"] for e in skipped] == [1, 2]
    assert all("status" not in e for e in skipped)  # step_skipped 无 status 字段
    # 被短路步不进 statuses → 不参与 _aggregate；scenario 判定由那个 error step 决定
    assert statuses == ["error"]
    assert rs._aggregate(statuses) == "error"
    assert completed is True  # 短路后发了 step_skipped 的也算完整执行，scenario_done 照发


def test_run_scenario_no_shortcircuit_when_all_pass(captured):
    # 反向护栏：无 error 时不短路——每步照常执行、无 step_skipped 事件。
    nova = _FakeNova(bool_seq=[True])
    steps = [_step("When", '"做事A"', 0), _step("Then", '"对吗"', 1)]
    statuses, completed = rs._run_scenario(nova, "sc:0", steps, votes_n=1, sink=captured)
    assert statuses == ["passed", "passed"] and completed is True
    assert [e for e in captured if e["type"] == "step_skipped"] == []


def test_run_scenario_failed_does_not_shortcircuit(captured):
    # 判据锁 status==error（不是 failed）：一个 failed 的断言步**不**短路后续——
    # failed 是业务结论、环境没坏，后续步该照常运行（只有 error 这种执行故障才短路）。
    nova = _FakeNova(bool_seq=[False, True])  # 第一个 Then failed，第二个 Then passed
    steps = [_step("Then", '"对吗A"', 0), _step("Then", '"对吗B"', 1)]
    statuses, completed = rs._run_scenario(nova, "sc:0", steps, votes_n=1, sink=captured)
    assert statuses == ["failed", "passed"]  # failed 不触发短路，第二步照常执行
    assert completed is True
    assert [e for e in captured if e["type"] == "step_skipped"] == []


# ---- 失败 act 的费用照报（ADR 0024「失败的 act 同样带 cost」）----
class _ActBoom(RuntimeError):
    """模拟 Nova SDK 的 act 异常：与成功结果一样带 metadata（time_worked_s 已真实计费、trajectory 已写盘）。"""
    def __init__(self, tw):
        super().__init__("act boom")
        self.metadata = _Meta(tw)


def test_failed_act_reports_time_worked_from_exception_metadata(captured):
    """When 步 act 抛异常 → error 的 step_done 带 cost（从异常 metadata 取 time_worked_s）——曾整块丢掉，
    total_time_worked_s 对所有出错 step 系统性低报。"""
    nova = _FakeNova(act_raises=_ActBoom(2.5))
    assert rs._run_step(nova, "sc:0", _step("When", '"做事"'), 1, captured) == "error"
    ev = _done(captured)
    assert ev["status"] == "error" and ev["cost"] == {"time_worked_s": 2.5}


def test_failed_vote_keeps_already_billed_votes_in_cost(captured):
    """Then 三票：第 1 票成功（2.0s）、第 2 票抛（1.5s）→ error 事件的 cost 是已投票加失败票、共 3.5s，不丢前票。"""
    class _Nova(_FakeNova):
        def act_get(self, instr, schema, timeout=None):
            self._i += 1
            if self._i == 1:
                return _FakeResult(True, tw=2.0)
            raise _ActBoom(1.5)

    assert rs._run_step(_Nova(), "sc:0", _step("Then", '"对吗"'), 3, captured) == "error"
    assert _done(captured)["cost"] == {"time_worked_s": 3.5}


def test_action_cost_survives_a_trajectory_upload_failure_after_the_act(captured, monkeypatch, tmp_path):
    """When 的 act 成功（已计费 4.0s）、之后即时上传 trajectory 失败（云端 S3 抖动）：step 记 error，cost 仍是这次 act 的
    time_worked_s——except 分支重建事件时不丢已发生的费用（ADR 0024「失败的 act 同样带 cost」；ADR 0029 上传失败即抛）。"""
    traj_json = tmp_path / "act_1_x_trajectory.json"
    traj_json.write_text("{}")
    (tmp_path / "act_1_x.html").write_text("<html></html>")

    class _Uploader:
        def to_report_ref(self, path):
            raise ConnectionError("s3 reset")

    class _Nova(_FakeNova):
        def act(self, instr, timeout=None):
            r = _FakeResult(True, tw=4.0)
            r.metadata.trajectory_file_path = str(traj_json)
            return r

    monkeypatch.delenv("GHERKAI_NO_ARTIFACTS", raising=False)
    monkeypatch.delenv("NOVA_LOGS_DIR", raising=False)
    monkeypatch.setattr(rs, "_get_uploader", lambda: _Uploader())
    assert rs._run_step(_Nova(), "sc:0", _step("When", '"做事"'), 1, captured) == "error"
    ev = _done(captured)
    assert ev["status"] == "error" and ev["cost"] == {"time_worked_s": 4.0}


def test_failed_act_without_metadata_has_no_cost(captured):
    """异常不带 metadata（非 SDK 异常，如网络错）→ 不臆造 cost（对齐成功路径「>0 才带」）。"""
    nova = _FakeNova(act_raises=ConnectionError("reset"))
    assert rs._run_step(nova, "sc:0", _step("When", '"做事"'), 1, captured) == "error"
    assert "cost" not in _done(captured)


def test_hit_with_only_webdriver_handler_goes_to_ai_on_desktop(captured):
    """命中只有 webdriver 句柄的 step（ADR 0050 决策 1；0049 决策 9）：本引擎没有设备路径，不调用任何 handler、走 AI 分支、不记 error。"""
    called = []
    saved = list(_d._REGISTRY)
    try:
        _d.deterministic(r"设备专用 (?P<x>.+)", {"webdriver": {"ui_kinds": ["app"], "devices": ["android"], "handler": lambda ctx, **g: called.append(1)}},
                         description="测试：只有设备句柄", example="When 设备专用 x")
        assert _d.match("设备专用 x") is not None  # 文本确实命中这条模式
        nova = _FakeNova()
        assert rs._run_step(nova, "sc:0", _step("When", "设备专用 x"), 1, captured) == "passed"
        assert nova.calls[0][0] == "act" and called == []  # 走了 AI、没把 page 喂给 webdriver handler
        assert _done(captured)["status"] == "passed"
        # 多行参数的检查只对「当前目标上有句柄」的命中生效：没有句柄的命中走 AI，参数随指令交给 AI、不记「不接受多行参数」
        nova = _FakeNova(); captured.clear()
        step = _step("When", "设备专用 y"); step["argument"] = {"kind": "dataTable", "rows": [["列甲", "列乙"]]}
        assert rs._run_step(nova, "sc:0", step, 1, captured) == "passed"
        assert nova.calls[0][0] == "act" and "列甲" in nova.calls[0][1] and called == []
        assert _done(captured)["status"] == "passed"
    finally:
        _d._REGISTRY[:] = saved
