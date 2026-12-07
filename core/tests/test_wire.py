"""wire 协议测试（ADR 0024）：Job 序列化，与事件行的解析和协议核对（「事件的读法」条）的形状契约。"""
from __future__ import annotations

import copy
import dataclasses
import json
import sys
from pathlib import Path
from typing import get_args, get_type_hints

import pytest

from gherkai_core.errors import EventProtocolViolation
from gherkai_core.model import (
    SESSION_ORIGINS,
    SESSION_RELEASES,
    STEP_ARGUMENT_KINDS,
    Cost,
    Event,
    Job,
    ReportRef,
    Scenario,
    ScenarioDone,
    ScenarioStarted,
    ScopeDone,
    ScopeStarted,
    SessionClosed,
    SessionOpened,
    Status,
    Step,
    StepArgument,
    StepDone,
    StepSkipped,
    StepStarted,
    Votes,
)
from gherkai_core.wire import (EVENT_SPECS, SCOPE_DONE_STATUSES, WIRE_STATUSES, OneOf, _event_from_value, decode_event_line,
                               event_from_line, job_to_json)

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import Raised, outcome, typed  # noqa: E402


# ---- Job 序列化：形状符合 ADR 0024 输入示例 ----
def test_job_to_json_shape():
    job = Job(
        scope_id="login",
        scope_name="login",
        engine="novaact",
        scenarios=(
            Scenario(
                id="t.feature:5",
                name="搜索",
                steps=(
                    Step(0, "Given", '"https://x"'),
                    Step(1, "When", "搜索 OpenAI"),
                    Step(2, "Then", "进入词条页"),
                ),
            ),
        ), timeout_s=300.0,
    )
    # 默认投票次数随 job 进协议（worker 据此执行 AI 断言，ADR 0014/0024）；无 argument 的 step 不带 argument 键
    assert typed(job_to_json(job)) == {
        "schemaVersion": 2, "scope": {"id": "login", "name": "login"}, "engine": "novaact",
        "scenarios": [{"id": "t.feature:5", "name": "搜索",
                       "steps": [{"index": 0, "keyword": "Given", "text": '"https://x"'},
                                 {"index": 1, "keyword": "When", "text": "搜索 OpenAI"},
                                 {"index": 2, "keyword": "Then", "text": "进入词条页"}]}],
        "assertionVotes": 1, "timeoutS": 300.0, "target": {"device": "desktop", "uiKind": "web"}, "deviceRequest": None}


def test_job_to_json_key_set_is_fixed_and_carries_schema_version():
    """协议（ADR 0024「worker 协议版本与 job 行的键」、0048 决策 3）：键集与 job 形态无关、恒为八键；无值写 null；schemaVersion 恒为 2。
    协议版本常量与写出的 schemaVersion 都是整数 2，连类型一起比：常量写成 2.0 时 2.0 == 2 照样成立，job 行里却写出 2.0，两个 worker
    都会以协议版本不是整数拒绝。"""
    from gherkai_core.wire import WORKER_PROTOCOL_VERSION

    def shape(timeout_s):
        return {"schemaVersion": 2, "scope": {"id": "s", "name": "s"}, "engine": "novaact", "scenarios": [], "assertionVotes": 1,
                "timeoutS": timeout_s, "target": {"device": "desktop", "uiKind": "web"}, "deviceRequest": None}

    assert typed(WORKER_PROTOCOL_VERSION) == 2
    # 协议仍允许预算为空（协议不升版，ADR 0054 决策十）：core 不再产出空值，这里显式构造一个来核协议形态
    assert typed(job_to_json(Job(scope_id="s", scope_name="s", engine="novaact", scenarios=(), timeout_s=None))) == shape(None)
    assert typed(job_to_json(Job(scope_id="s", scope_name="s", engine="novaact", scenarios=(), timeout_s=300.0))) == shape(300.0)


def _device_jobs() -> dict[str, Job]:
    """三种形态（engines/fixtures/job-lines.json 的同一组输入）：桌面无预算、Android 网页（按版本族选设备）、iOS 应用（指定设备 ARN）。"""
    from gherkai_core.model import AppRef, DeviceFarmRequest, Target

    steps = (Step(0, "Given", "https://x/"), Step(1, "Then", "看到标题"))
    scs = (Scenario(id="f.feature:3", name="s", steps=steps),)
    return {
        # 桌面样本的预算为空：协议仍允许、规范样本保留这一形态（ADR 0054 决策十），core 自己不再产出
        "desktop": Job(scope_id="web", scope_name="web", engine="novaact", scenarios=scs, assertion_votes=1, timeout_s=None),
        "android_web": Job(scope_id="aw", scope_name="aw", engine="midscene", scenarios=scs, assertion_votes=3, timeout_s=1500.0,
                           target=Target(device="android", ui_kind="web"),
                           device_request=DeviceFarmRequest(project_arn="arn:aws:devicefarm:us-west-2:123456789012:project:p",
                                                            os_version="15", billing_method="METERED", acquire_timeout_s=600.0)),
        "ios_app": Job(scope_id="ia", scope_name="ia", engine="midscene", scenarios=scs, assertion_votes=1, timeout_s=900.0,
                       target=Target(device="ios", ui_kind="app",
                                     app=AppRef(alias="shop", app_id="com.example.Shop", bucket="b", key="apps/sha/shop.ipa", sha256="ab" * 32)),
                       device_request=DeviceFarmRequest(project_arn="arn:aws:devicefarm:us-west-2:123456789012:project:p",
                                                        device_arn="arn:aws:devicefarm:us-west-2::device:D1", billing_method="UNMETERED",
                                                        acquire_timeout_s=900.0)),
    }


def test_job_to_json_device_shapes_and_key_sets():
    """设备 job 的可选键形态（ADR 0048 决策 3 / 0024）：target.device / uiKind / app.{alias,bucket,key,sha256,appId}，
    deviceRequest.{provider, deviceArn 或 osVersion 二选一, billingMethod, projectArn, acquireTimeoutS}；写出的 job 整份比对。"""
    jobs = _device_jobs()
    scenarios = [{"id": "f.feature:3", "name": "s", "steps": [{"index": 0, "keyword": "Given", "text": "https://x/"},
                                                             {"index": 1, "keyword": "Then", "text": "看到标题"}]}]
    project = "arn:aws:devicefarm:us-west-2:123456789012:project:p"
    assert typed(job_to_json(jobs["android_web"])) == {
        "schemaVersion": 2, "scope": {"id": "aw", "name": "aw"}, "engine": "midscene", "scenarios": scenarios, "assertionVotes": 3,
        "timeoutS": 1500.0, "target": {"device": "android", "uiKind": "web"},
        "deviceRequest": {"provider": "aws-device-farm", "billingMethod": "METERED", "projectArn": project, "acquireTimeoutS": 600.0,
                          "osVersion": "15"}}
    assert typed(job_to_json(jobs["ios_app"])) == {
        "schemaVersion": 2, "scope": {"id": "ia", "name": "ia"}, "engine": "midscene", "scenarios": scenarios, "assertionVotes": 1,
        "timeoutS": 900.0,
        "target": {"device": "ios", "uiKind": "app",
                   "app": {"alias": "shop", "bucket": "b", "key": "apps/sha/shop.ipa", "sha256": "ab" * 32, "appId": "com.example.Shop"}},
        "deviceRequest": {"provider": "aws-device-farm", "billingMethod": "UNMETERED", "projectArn": project, "acquireTimeoutS": 900.0,
                          "deviceArn": "arn:aws:devicefarm:us-west-2::device:D1"}}


def test_job_lines_golden_matches_fixture_shared_with_midscene():
    """Python 到 TS 的往返（ADR 0048 决策 3）：三份 golden 行只有一份（engines/fixtures/job-lines.json），本测试核 Python 侧产出逐字相等，
    Midscene 侧 job-source.test.mts 核 TS 的 Job 类型字段清单与同一文件的键集合一致——任一侧加字段而另一侧没跟，测试就会变红。"""
    import json
    from pathlib import Path

    fixture = json.loads((Path(__file__).resolve().parents[2] / "engines" / "fixtures" / "job-lines.json").read_text(encoding="utf-8"))
    produced = {name: job_to_json(job) for name, job in _device_jobs().items()}
    assert fixture["jobs"] == produced, "golden 与 job_to_json 产出不一致：改了协议形状就同步改 fixture（并让 TS 侧测试跟上）"


_ENGINES_FIXTURES = Path(__file__).resolve().parents[2] / "engines" / "fixtures"


def _nesting_and_longest_number(value) -> tuple[int, int]:
    """JSON 值的嵌套层数（对象与数组各算一层）与其中最长的数字写法。core 用 json.dumps 写 job 行，数字的写法即 json.dumps 的产出。"""
    if isinstance(value, (dict, list)):
        inner = [_nesting_and_longest_number(v) for v in (value.values() if isinstance(value, dict) else value)]
        return 1 + max((d for d, _ in inner), default=0), max((n for _, n in inner), default=0)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return 0, len(json.dumps(value))
    return 0, 0


def test_job_lines_core_writes_stay_far_below_the_worker_text_precheck():
    """worker 在解析 job 行之前做文本预检（ADR 0024「worker 协议版本与 job 行的键」），两个上限记在 engines/fixtures/worker-refusals.json，
    与 core 读事件行的文本预检同值（job 行与事件行同一条规则）。core 写出的 job 行离这两个上限远着：三份 golden 与带数据表参数的 job
    （core 写得出的最深形态：job、scenarios、scenario、steps、step、argument、rows、行，共 8 层）的嵌套层数与最长的数字写法都不到上限的
    一半（双精度浮点最短的往返写法至多 24 个字符）。job 行多包几层或数字的写法变长时这里先失败，不等到 worker 拒绝 core 自己写出的 job。"""
    from gherkai_core.wire import MAX_EVENT_NESTING, MAX_NUMBER_LITERAL_CHARS, job_to_line

    limits = json.loads((_ENGINES_FIXTURES / "worker-refusals.json").read_text(encoding="utf-8"))
    max_nesting, max_number = limits["max_job_nesting"], limits["max_number_literal_chars"]
    assert typed((max_nesting, max_number)) == (32, 64)
    assert typed((MAX_EVENT_NESTING, MAX_NUMBER_LITERAL_CHARS)) == (32, 64)
    table = StepArgument(kind="dataTable", rows=(("h1", "h2"), ("a", "b")))
    deepest = Job(scope_id="t", scope_name="t", engine="midscene", timeout_s=1000 / 3,
                  scenarios=(Scenario(id="t:1", name="x", steps=(Step(0, "Given", "表", table),)),))
    measured = {name: _nesting_and_longest_number(json.loads(job_to_line(job)))
                for name, job in [*_device_jobs().items(), ("data_table", deepest)]}
    assert measured["data_table"][0] == 8
    for name, (nesting, longest) in measured.items():
        assert nesting * 2 <= max_nesting and longest * 2 <= max_number, (name, nesting, longest)


def _worker_refusals() -> list:
    """两个 worker 拒绝 job 时发出的 scope_done 的 scopeId 与说明，取自两个 worker 的测试共读的跨语言夹具：scopeId 是夹具写明的
    scope_id，省略时即 base 那份 job 的 scope.id（夹具的 _comment，两个 worker 的测试按同一条规则取期望值）。"""
    fixture = json.loads((_ENGINES_FIXTURES / "worker-refusals.json").read_text(encoding="utf-8"))
    golden = json.loads((_ENGINES_FIXTURES / "job-lines.json").read_text(encoding="utf-8"))["jobs"]
    return [pytest.param(c["scope_id"] if "scope_id" in c else golden[c["base"]]["scope"]["id"], c["message"], id=c["name"])
            for c in fixture["job_cases"] if c["message"] is not None]


@pytest.mark.parametrize("scope_id, message", _worker_refusals())
def test_core_reads_the_refusal_event_both_workers_emit(scope_id, message):
    """worker 拒绝 job 时只发一条 scope_done{status: error, errorType: precheck_failed, message}（ADR 0051 决策 4 的执行前失败；ADR 0024
    「worker 协议版本与 job 行的键」）。两个 worker 的测试核它们发出的正是这条事件、说明与夹具逐字相同，但 worker 包不依赖 core；这里核
    core 读得进夹具里的每一句：读不出 scope.id 时的 unknown 过得了 scopeId 的核对，最长的说明过得了 message 的核对。两种分隔写法
    （Nova 侧 json.dumps 的缺省写法、Midscene 侧 JSON.stringify 的紧凑写法）各读一次。读出的事件连各字段的类型一起比。"""
    event = {"type": "scope_done", "scopeId": scope_id, "status": "error", "errorType": "precheck_failed", "message": message}
    expected = ScopeDone(scope_id=scope_id, session_id=None, report_refs=(), status=Status.ERROR, error_type="precheck_failed",
                         message=message, type="scope_done")
    for line in (json.dumps(event, ensure_ascii=False), json.dumps(event, ensure_ascii=False, separators=(",", ":"))):
        assert typed(outcome(event_from_line, line)) == typed(expected)


def _refusal_stdout(worker: str, scope_id: str, message: str) -> bytes:
    """worker 拒绝 job、不设 EVENTS_FD 时写到标准输出的全部字节：恰是一条 scope_done 加一个换行。Nova 写 json.dumps 的缺省写法，
    Midscene 写紧凑写法；两个 worker 的测试把真实子进程的整个标准输出与按同样写法拼出的这一行比对。"""
    if worker == "novaact":
        line = (f'{{"type": "scope_done", "scopeId": "{scope_id}", "status": "error", "errorType": "precheck_failed", '
                f'"message": "{message}"}}')
    else:
        line = f'{{"type":"scope_done","scopeId":"{scope_id}","status":"error","errorType":"precheck_failed","message":"{message}"}}'
    return (line + "\n").encode("utf-8")


_OFF_CONTRACT = "交给这个 worker 的 job 不合 worker 协议版本 2 的约定：{}。没有执行这个 job。"
_VERSION_3 = "交给这个 worker 的 job 是 worker 协议版本 3，这个 worker 是 2，没有执行这个 job。"
_NOT_AN_OBJECT = "交给这个 worker 的 job 不是 JSON 对象，读不出它的 worker 协议版本，这个 worker 是 2，没有执行这个 job。"
_ANDROID_WEB_UNSUPPORTED = "这个 worker 不支持在 Android 网页上执行测试（它支持：桌面网页）。请改用支持该目标的引擎。"
_OVER_THE_SESSION_LIMIT = "这个 job 的墙钟预算 9000 秒超过了 Android 网页的会话上限 8880 秒。请调低这个 scope 的 @timeout 或 --default-job-timeout。"
# 两个 worker 对同一个输入写出同一个 scopeId 与同一句说明：(输入, scopeId, 说明)
_REFUSALS_BOTH_WORKERS_WRITE = [
    ("scope_id_lone_surrogate", "unknown", _OFF_CONTRACT.format("scope.id 含不能按 UTF-8 编码的字符")),
    ("version_3_with_lone_surrogate_scope_id", "unknown", _VERSION_3),
    ("scenario_id_empty", "web", _OFF_CONTRACT.format("scenarios[0].id 不是非空字符串")),
    ("scenario_id_lone_surrogate", "web", _OFF_CONTRACT.format("scenarios[0].id 含不能按 UTF-8 编码的字符")),
    ("stdin_from_devnull", "unknown", _NOT_AN_OBJECT),
    ("stdin_one_line_feed", "unknown", _NOT_AN_OBJECT),
    ("version_3_with_scope_id_s1", "s1", _VERSION_3),
    ("nesting_33_levels_of_arrays", "unknown",
     "交给这个 worker 的 job 嵌套超过 32 层，读不出它的 worker 协议版本，这个 worker 是 2，没有执行这个 job。"),
    ("headers_without_warmup_url", "web", "后端没有传来会话预热地址，没有执行这个 job。"),
]


@pytest.mark.parametrize("stdout, scope_id, message", [
    *(pytest.param(_refusal_stdout(worker, scope_id, message), scope_id, message, id=f"{worker}-{name}")
      for name, scope_id, message in _REFUSALS_BOTH_WORKERS_WRITE for worker in ("novaact", "midscene")),
    pytest.param(_refusal_stdout("novaact", "aw", _ANDROID_WEB_UNSUPPORTED), "aw", _ANDROID_WEB_UNSUPPORTED, id="novaact-android_web_job"),
    pytest.param(_refusal_stdout("midscene", "aw", _OVER_THE_SESSION_LIMIT), "aw", _OVER_THE_SESSION_LIMIT,
                 id="midscene-android_web_timeout_9000"),
])
def test_core_reads_the_whole_stdout_a_worker_writes_when_it_refuses_a_job(stdout, scope_id, message):
    """worker 在建会话之前拒绝、不设 EVENTS_FD 时，标准输出的全部字节是这一条 scope_done 一行（ADR 0024「事件的读法」第 1、2、13 项；
    ADR 0051 决策 4）。这里照 core 前台读事件通道的做法读这份字节：按字节逐行迭代，每一行交给读端逐行调用的那一个公开函数
    line_to_event（严格解码、去掉行尾的换行、解析；不落原始行），得到的恰是一条 ScopeDone，其余字段取缺省值，没有一行被当成协议违约。
    点名的输入：同版本 job 的 scope.id 含孤立的代理码元，异版本 job 的 scope.id 含孤立的代理码元或为 s1，scenarios[0].id 为空串或含孤立的
    代理码元，stdin 为零字节或只有一个换行，嵌套 33 层，有额外请求头而缺会话预热地址，以及 Nova 收到 Android 网页 job、Midscene 收到
    预算超过会话上限的 Android 网页 job。两个 worker 的测试比对的真实标准输出与这里拼出的字节相同；worker 包不依赖 core，所以 core 一侧的
    读法在这里核。每一行的结果连各字段的类型一起比，抛出时记成异常的类型与整句。"""
    from io import BytesIO

    from gherkai_core.adapters.subprocess_engine import line_to_event

    read = [outcome(line_to_event, raw, None, scope_id=scope_id) for raw in BytesIO(stdout)]
    assert typed(read) == typed([ScopeDone(scope_id=scope_id, session_id=None, report_refs=(), status=Status.ERROR,
                                           error_type="precheck_failed", message=message, type="scope_done")])


def test_job_to_json_assertion_votes_passthrough():
    # assertionVotes 原样透传进协议（组合根设的非默认值，worker 据此执行 N 次取多数票）
    job = Job(scope_id="s", scope_name="s", engine="midscene", scenarios=(), assertion_votes=5, timeout_s=300.0)
    assert typed(job_to_json(job)) == {"schemaVersion": 2, "scope": {"id": "s", "name": "s"}, "engine": "midscene", "scenarios": [],
                                       "assertionVotes": 5, "timeoutS": 300.0, "target": {"device": "desktop", "uiKind": "web"},
                                       "deviceRequest": None}


def test_job_argument_serialization():
    job = Job(
        scope_id="s", scope_name="s", engine="novaact",
        scenarios=(
            Scenario(id="t:1", name="x", steps=(
                Step(0, "Given", "表", StepArgument(kind="dataTable", rows=(("h1", "h2"), ("a", "b")))),
                Step(1, "Given", "文档", StepArgument(kind="docString", content="行1\n行2")),
            )),
        ), timeout_s=300.0,
    )
    assert typed(job_to_json(job)) == {
        "schemaVersion": 2, "scope": {"id": "s", "name": "s"}, "engine": "novaact",
        "scenarios": [{"id": "t:1", "name": "x",
                       "steps": [{"index": 0, "keyword": "Given", "text": "表",
                                  "argument": {"kind": "dataTable", "rows": [["h1", "h2"], ["a", "b"]]}},
                                 {"index": 1, "keyword": "Given", "text": "文档", "argument": {"kind": "docString", "content": "行1\n行2"}}]}],
        "assertionVotes": 1, "timeoutS": 300.0, "target": {"device": "desktop", "uiKind": "web"}, "deviceRequest": None}


# ---- 事件行的解析：按 type 分派、按字段表取值（ADR 0024「事件的读法」条）----
# 测试经唯一的解析入口 event_from_line：_read 把一个 dict 写成一行 JSON 文本再解析；要原样写进文本的取值（NaN、1e400、超长的数字
# 字面量、重复的键）直接写成行文本。


def _read(d_or_line: dict | str):
    """经 event_from_line 读一条事件（dict 先写成一行 JSON 文本），返回 `outcome` 的整份结果：读出的事件，或抛出的异常的类型与整句。"""
    line = d_or_line if isinstance(d_or_line, str) else json.dumps(d_or_line)
    return outcome(event_from_line, line)


# 期望：各种事件读出的对象。每种的全部字段写在这里，取值是只带必有键的最小写法（下面的 `_MINIMAL`）读出的值；可缺的键读出的是
# 协议规定的缺省（null、空数组）
_READ_MINIMAL = {
    "scope_started": (ScopeStarted, {"scope_id": "s", "session_id": None, "type": "scope_started"}),
    "scenario_started": (ScenarioStarted, {"scenario_id": "s:0", "type": "scenario_started"}),
    "step_started": (StepStarted, {"scenario_id": "s:0", "step_index": 0, "type": "step_started"}),
    "step_done": (StepDone, {"scenario_id": "s:0", "step_index": 0, "status": Status.PASSED, "votes": None, "cost": None,
                             "error_type": None, "message": None, "report_refs": (), "type": "step_done"}),
    "step_skipped": (StepSkipped, {"scenario_id": "s:0", "step_index": 0, "type": "step_skipped"}),
    "scenario_done": (ScenarioDone, {"scenario_id": "s:0", "status": Status.PASSED, "report_refs": (), "type": "scenario_done"}),
    "scope_done": (ScopeDone, {"scope_id": "s", "session_id": None, "report_refs": (), "status": None, "error_type": None,
                               "message": None, "type": "scope_done"}),
    "session_opened": (SessionOpened, {"scope_id": "s", "name": "n", "origin": "attempted", "session_id": None, "device": None,
                                       "type": "session_opened"}),
    "session_closed": (SessionClosed, {"scope_id": "s", "name": "n", "release": "unconfirmed", "session_id": None, "observed_s": None,
                                       "provider_minutes": None, "type": "session_closed"}),
}


def _expected(etype: str, **fields) -> Event:
    """期望：etype 这种事件读出的对象，fields 给出与最小写法不同的那几项。"""
    cls, minimal = _READ_MINIMAL[etype]
    return cls(**{**minimal, **fields})


def test_event_scenario_started():
    assert typed(_read({"type": "scenario_started", "scenarioId": "s:0"})) == _expected("scenario_started")


def test_event_step_done_with_votes_and_cost():
    # cost 是平铺 optional 原生量（ADR 0024）：Nova 报 time_worked_s
    ev = _read({
        "type": "step_done",
        "scenarioId": "s:0",
        "stepIndex": 2,
        "status": "passed",
        "votes": {"yes": 3, "total": 3},
        "cost": {"time_worked_s": 9.3},
    })
    assert typed(ev) == _expected("step_done", step_index=2, votes=Votes(yes=3, total=3), cost=Cost(tokens=None, time_worked_s=9.3))


def test_event_step_done_cost_tokens():
    # Midscene 报 tokens
    ev = _read({
        "type": "step_done", "scenarioId": "s:0", "stepIndex": 1, "status": "passed",
        "cost": {"tokens": 1915},
    })
    assert typed(ev) == _expected("step_done", step_index=1, cost=Cost(tokens=1915, time_worked_s=None))


def test_event_step_done_failed():
    ev = _read({
        "type": "step_done", "scenarioId": "s:0", "stepIndex": 1,
        "status": "failed", "votes": {"yes": 1, "total": 3},
        "errorType": "assertion_failed", "message": "没过多数票",
    })
    assert typed(ev) == _expected("step_done", step_index=1, status=Status.FAILED, votes=Votes(yes=1, total=3),
                                  error_type="assertion_failed", message="没过多数票")


def test_event_step_done_with_report_refs():
    # step 级 trajectory 下沉（ADR 0027）：wire 读 step_done 的 reportRefs（kind=trajectory）
    ev = _read({
        "type": "step_done", "scenarioId": "s:0", "stepIndex": 1, "status": "passed",
        "reportRefs": [
            {"kind": "trajectory", "ref": "file:///tmp/act_0.html", "label": "trajectory 1"},
            {"kind": "trajectory", "ref": "file:///tmp/act_1.html", "label": "trajectory 2"},
        ],
    })
    # 一个 step 可多个 act
    assert typed(ev) == _expected("step_done", step_index=1, report_refs=(
        ReportRef(kind="trajectory", ref="file:///tmp/act_0.html", label="trajectory 1"),
        ReportRef(kind="trajectory", ref="file:///tmp/act_1.html", label="trajectory 2")))


def test_event_step_done_no_report_refs_defaults_empty():
    # 无 reportRefs 的 step_done（确定性/导航步）→ 空 tuple
    assert typed(_read({"type": "step_done", "scenarioId": "s:0", "stepIndex": 0, "status": "passed"})) == _expected("step_done")


def test_event_step_skipped():
    # scope 内短路（ADR 0031 决定六）：step_skipped 独立事件、无 status/votes/cost——
    # 加法解析，不碰 step_done 三态。core 据此本地赋 StepResult(SKIPPED, shortcircuited=True)。
    ev = _read({"type": "step_skipped", "scenarioId": "s:0", "stepIndex": 2})
    assert typed(ev) == _expected("step_skipped", step_index=2)
    # 没有 status 字段（不是 step_done 的第 4 态；不参与判定/severity）：数据类的字段与对象上的属性都没有它（整份相等只比字段，
    # 照不出以属性加上的 status）
    assert [f.name for f in dataclasses.fields(StepSkipped)] == ["scenario_id", "step_index", "type"]
    assert not hasattr(ev, "status")


def test_event_step_done_parse_unaffected_by_step_skipped():
    # 回归护栏：step_skipped 分支是加法——step_done 的三态解析不受影响。
    ev = _read({"type": "step_done", "scenarioId": "s:0", "stepIndex": 0, "status": "error", "errorType": "network_error"})
    assert typed(ev) == _expected("step_done", status=Status.ERROR, error_type="network_error")


def test_step_and_scenario_done_decode_each_wire_status():
    """step_done 与 scenario_done 的三态照常解码（ADR 0024「status 三态」、0031 决定四）。"""
    for raw, expected in (("passed", Status.PASSED), ("failed", Status.FAILED), ("error", Status.ERROR)):
        step = _read({"type": "step_done", "scenarioId": "s:0", "stepIndex": 0, "status": raw})
        assert typed(step) == _expected("step_done", status=expected)
        sc = _read({"type": "scenario_done", "scenarioId": "s:0", "status": raw})
        assert typed(sc) == _expected("scenario_done", status=expected)


def test_step_and_scenario_done_reject_status_outside_wire_states():
    """三态之外的取值按 worker 违约拒收：core 内态（skipped / aborted / pending / running）不经 wire，未知值同样拒收，句子点明事件
    类型与收到的值；缺键与 null 都是「缺少」（第 11 项）。"""
    for bad in ("skipped", "aborted", "pending", "running", "bogus", "PASSED"):
        for ev in ({"type": "step_done", "scenarioId": "s:0", "stepIndex": 0, "status": bad},
                   {"type": "scenario_done", "scenarioId": "s:0", "status": bad}):
            assert _read(ev) == Raised(EventProtocolViolation, f'{ev["type"]} 的 status 须为 "passed"、"failed" 或 "error"，收到 "{bad}"')
    for missing in ({"type": "step_done", "scenarioId": "s:0", "stepIndex": 0},
                    {"type": "scenario_done", "scenarioId": "s:0"}):
        assert _read(missing) == Raised(EventProtocolViolation, f"{missing['type']} 缺少 status")
        assert _read({**missing, "status": None}) == Raised(EventProtocolViolation, f"{missing['type']} 缺少 status")


def test_event_scope_done():
    # scope 级 report_ref：Midscene report / Nova session summary（kind=summary，scope 级新语义）
    ev = _read({
        "type": "scope_done", "scopeId": "login", "sessionId": "sess-123",
        "reportRefs": [{"kind": "summary", "ref": "file:///tmp/session_summary.json", "label": "Nova session summary"}],
    })
    assert typed(ev) == _expected("scope_done", scope_id="login", session_id="sess-123", report_refs=(
        ReportRef(kind="summary", ref="file:///tmp/session_summary.json", label="Nova session summary"),))


def test_step_done_message_masks_tunnel_credentials():
    """解码时盖住 step_done.message 里的隧道凭据（ADR 0035 决策 5）：第三方 worker 没脱敏也进不了判定记录。"""
    line = json.dumps({"type": "step_done", "scenarioId": "s:0", "stepIndex": 0, "status": "failed",
                       "errorType": "assertion_failed",
                       "message": "页面停在 https://u1:p1@h.example/home 未跳转"}, ensure_ascii=False)
    assert typed(_read(line)) == _expected("step_done", status=Status.FAILED, error_type="assertion_failed",
                                           message="页面停在 https://***@h.example/home 未跳转")


def test_step_done_without_message_stays_none():
    assert typed(_read({"type": "step_done", "scenarioId": "s:0", "stepIndex": 0, "status": "passed"})) == _expected("step_done")


def test_unknown_or_missing_event_type_is_a_protocol_violation():
    """未知 type 报错、不静默吞（「不合时」一段）；缺 type 与 type 为 null 同样不合；不是字符串的 type 按未知取值报。"""
    assert _read({"type": "bogus"}) == Raised(EventProtocolViolation, '事件的 type 取值未知，收到 "bogus"')
    assert _read({"type": 5}) == Raised(EventProtocolViolation, "事件的 type 取值未知，收到 5")
    assert _read({"type": ["step_done"]}) == Raised(EventProtocolViolation, "事件的 type 取值未知，收到数组")
    assert _read({"scopeId": "s"}) == Raised(EventProtocolViolation, "事件缺少 type")
    assert _read({"type": None, "scopeId": "s"}) == Raised(EventProtocolViolation, "事件缺少 type")


# ---- 解析入口的四句固定句与文本预检（第 1 项）----


def _line(etype: str = "scope_started", **extra: str) -> str:
    """一行合法的事件文本，末尾追加按原样写进文本的键值对（extra 的值是 JSON 片段，不经序列化）。"""
    base = json.dumps({"type": etype, "scopeId": "s"})[:-1]
    return base + "".join(f', "{k}": {v}' for k, v in extra.items()) + "}"


def _nested(levels: int) -> str:
    """levels 层嵌套的数组文本。"""
    return "[" * levels + "]" * levels


def test_the_four_fixed_sentences_are_verbatim_and_hide_the_parser_text():
    """四句固定句逐字（第 1 项）：不写事件类型与字段、不回显取值、不带解析器的报错文字；解码器与 JSON 解析器的原错误挂在
    `__cause__` 上。"""
    not_utf8 = outcome(decode_event_line, b'{"type": "scope_started", "scopeId": "\xff"}\n')
    assert (not_utf8, Raised.of(not_utf8.error.__cause__)) == (
        Raised(EventProtocolViolation, "事件行不是 UTF-8 文本"),
        Raised(UnicodeDecodeError, "'utf-8' codec can't decode byte 0xff in position 38: invalid start byte"))
    not_json = outcome(event_from_line, '{"type": "scope_started", "scopeId": "s"')
    assert (not_json, Raised.of(not_json.error.__cause__)) == (
        Raised(EventProtocolViolation, "事件行不是 JSON"),
        Raised(json.JSONDecodeError, "Expecting ',' delimiter: line 1 column 41 (char 40)"))
    assert _read(_line(x=_nested(32))) == Raised(EventProtocolViolation, "事件行的嵌套超过 32 层")
    assert _read(_line(x="1" * 65)) == Raised(EventProtocolViolation, "事件行里有超过 64 个字符的数字")


@pytest.mark.parametrize("line", [
    "", " ", "\t\r", '{"type": "scope_started", "scopeId": "s"} x', '{"type": "scope_started", "scopeId": "s"}{}',
    "\ufeff" + '{"type": "scope_started", "scopeId": "s"}', "\u00a0" + '{"type": "scope_started", "scopeId": "s"}',
    "{'type': 'scope_started'}", '{"type": "scope_started", "scopeId": "s",}',
], ids=["empty", "space", "tab-cr", "trailing-text", "two-values", "bom", "nbsp", "single-quotes", "trailing-comma"])
def test_text_that_is_not_json_gets_the_fixed_sentence(line: str):
    assert _read(line) == Raised(EventProtocolViolation, "事件行不是 JSON")


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_non_json_literals_are_rejected_anywhere_on_the_line(literal: str):
    """NaN、Infinity、-Infinity 不属 JSON：出现在认识的字段、不认识的键、被后一个重复键盖掉的值里，都是「不是 JSON」（看整行）。"""
    known = '{"type": "session_closed", "scopeId": "s", "name": "n", "release": "confirmed", "observedS": %s}' % literal
    assert _read(known) == Raised(EventProtocolViolation, "事件行不是 JSON")
    assert _read(_line(extra=literal)) == Raised(EventProtocolViolation, "事件行不是 JSON")
    overwritten = '{"type": "session_closed", "scopeId": "s", "name": "n", "release": "confirmed", "observedS": %s, "observedS": 1}'
    assert _read(overwritten % literal) == Raised(EventProtocolViolation, "事件行不是 JSON")
    assert _read(_line(extra="[1, {\"k\": %s}]" % literal)) == Raised(EventProtocolViolation, "事件行不是 JSON")


def test_nesting_limit_counts_the_top_level_object_and_scans_the_whole_line():
    """嵌套至多 32 层、顶层对象是第 1 层（第 1 项）：不认识的键与被盖掉的值同样计入；字符串里的括号不计，未闭合的字符串一直算到
    行尾。两万层未闭合的括号同样以这一句拒绝，碰不到解析器的递归上限。"""
    assert typed(_read(_line(x=_nested(31)))) == _expected("scope_started")  # 恰为 32 层
    assert _read(_line(x=_nested(32))) == Raised(EventProtocolViolation, "事件行的嵌套超过 32 层")
    overwritten = '{"type": "scope_started", "scopeId": %s, "scopeId": "s"}' % _nested(32)
    assert _read(overwritten) == Raised(EventProtocolViolation, "事件行的嵌套超过 32 层")
    assert _read("[" * 20000) == Raised(EventProtocolViolation, "事件行的嵌套超过 32 层")
    assert typed(_read(_line(x=json.dumps("[" * 100 + '\\"{' * 50)))) == _expected("scope_started")  # 括号在字符串里
    assert _read('{"type": "scope_started", "scopeId": "' + "[" * 100) == Raised(EventProtocolViolation, "事件行不是 JSON")  # 未闭合的字符串


def test_device_nested_up_to_the_limit_is_accepted_whole():
    """不透明对象里的嵌套同样计层：device 里嵌 30 层数组，连事件与 device 两层对象恰为 32 层，原样交出；再多一层即被拒。"""
    opened = '{"type": "session_opened", "scopeId": "s", "sessionId": "arn:x", "name": "n", "origin": "created", "device": {"x": %s}}'
    assert typed(_read(opened % _nested(30))) == _expected("session_opened", origin="created", session_id="arn:x",
                                                          device={"x": json.loads(_nested(30))})
    assert _read(opened % _nested(31)) == Raised(EventProtocolViolation, "事件行的嵌套超过 32 层")


def test_number_literal_limit_counts_the_minus_sign_and_scans_the_whole_line():
    """数字字面量至多 64 个字符，负号计在内（第 1 项）：不认识的键里的同样计入。"""
    assert typed(_read(_line(x="-" + "1" * 63))) == _expected("scope_started")
    assert _read(_line(x="-" + "1" * 64)) == Raised(EventProtocolViolation, "事件行里有超过 64 个字符的数字")
    assert typed(_read(_line(x="1." + "5" * 62))) == _expected("scope_started")
    assert _read(_line(x="1." + "5" * 63)) == Raised(EventProtocolViolation, "事件行里有超过 64 个字符的数字")
    assert typed(_read(_line(x='"' + "9" * 500 + '"'))) == _expected("scope_started")  # 字符串里的数字不计


_NOT_A_NUMBER_RUNS = {
    "plus-signs": "1" + "+" * 64,
    "repeated-points": "1.5" * 30,
    "exponent-without-digits": "1e" + "+" * 70,
    "leading-zeros": "0" * 70,
    "minus-signs": "-" * 70,
    "digits-after-a-leading-zero": "0" + "9" * 65,
    "digits-after-a-negative-leading-zero": "-0" + "9" * 65,
    "digits-after-a-second-point": "1.5." + "9" * 65,
    "digits-after-a-second-exponent": "1e5e" + "9" * 65,
    "digits-after-a-plus-sign": "+" + "9" * 65,
    "digits-after-a-point": "." + "9" * 65,
}


@pytest.mark.parametrize("text", list(_NOT_A_NUMBER_RUNS.values()), ids=list(_NOT_A_NUMBER_RUNS))
def test_a_run_of_number_characters_outside_the_grammar_is_not_json(text: str):
    """字符串之外连续的数字类字符（数字、正负号、小数点、e 与 E）取成一整段（第 1 项），只量开头合 JSON 数字文法的部分：它不超过 64 个
    字符时，同一段里其后不合文法的字符不计入，也不从中重新起算（那样起算时，前导零或第二个小数点之后的 65 个 9 会被报成超长数字），
    报的是「不是 JSON」。"""
    assert len(text) > 64
    assert _read(_line(x=text)) == Raised(EventProtocolViolation, "事件行不是 JSON")


_LONG_PREFIXES = {
    "long-integer-then-a-sign": "1" * 70 + "+",
    "long-integer-then-a-point": "1" * 70 + ".",
    "long-integer-then-an-exponent-sign": "9" * 70 + "e+",
    "integer-beyond-the-parser-digit-limit-then-a-sign": "1" * 5000 + "+",
}


@pytest.mark.parametrize("text", list(_LONG_PREFIXES.values()), ids=list(_LONG_PREFIXES))
@pytest.mark.parametrize("digit_limit", ["default", "unlimited"])
def test_a_long_number_followed_by_characters_outside_the_grammar_is_too_long(text: str, digit_limit: str):
    """一整段开头合文法的部分超过 64 个字符时报数字过长，其后不合文法的字符不计入（第 1 项）。开头的数字串超过解析器整数位数上限的
    一段同样在预检报出、解析器读不到它，所以读者取消位数上限与否，结论都是这一句。"""
    import sys

    saved = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(0 if digit_limit == "unlimited" else saved)
    try:
        got = _read(_line(x=text))
    finally:
        sys.set_int_max_str_digits(saved)
    assert got == Raised(EventProtocolViolation, "事件行里有超过 64 个字符的数字")


_LONG_NUMBERS = {
    "integer": "1" * 65,
    "negative-integer": "-" + "1" * 64,
    "fraction": "1." + "5" * 63,
    "zero-fraction": "0." + "0" * 63,
    "exponent": "1e" + "9" * 63,
    "signed-exponent": "1E+" + "9" * 62,
    "all-parts": "-1" + "2" * 40 + "." + "5" * 16 + "e+" + "3" * 4,
}


@pytest.mark.parametrize("long_number", list(_LONG_NUMBERS.values()), ids=list(_LONG_NUMBERS))
def test_a_number_of_65_characters_by_the_json_grammar_is_too_long(long_number: str):
    """合 JSON 数字文法、恰为 65 个字符的数字（整数、负数、小数、指数，以及各部分都有的写法）以数字过长那一句拒绝；去掉末位、64 个字符的
    接受。"""
    assert len(long_number) == 65
    assert _read(_line(x=long_number)) == Raised(EventProtocolViolation, "事件行里有超过 64 个字符的数字")
    assert typed(_read(_line(x=long_number[:-1]))) == _expected("scope_started")


def test_precheck_reports_whichever_limit_comes_first_on_the_line():
    """同一行里既有超深嵌套又有超长数字时，报排在前面的那一种；预检排在 JSON 解析之前，所以行里同时有 NaN 或不合数字文法的一整段时，
    也报预检的那一句（那一整段不是数字，预检越过它接着往后看）。"""
    deep, long_number, not_a_number = _nested(40), "1" * 70, "0" + "9" * 70
    assert _read(_line(a=deep, b=long_number)) == Raised(EventProtocolViolation, "事件行的嵌套超过 32 层")
    assert _read(_line(a=long_number, b=deep)) == Raised(EventProtocolViolation, "事件行里有超过 64 个字符的数字")
    assert _read(_line(a="NaN", b=long_number)) == Raised(EventProtocolViolation, "事件行里有超过 64 个字符的数字")
    assert _read(_line(a=not_a_number, b=long_number)) == Raised(EventProtocolViolation, "事件行里有超过 64 个字符的数字")
    assert _read(_line(a=not_a_number, b=deep)) == Raised(EventProtocolViolation, "事件行的嵌套超过 32 层")


def test_the_e_ending_true_and_false_is_a_run_that_is_not_reported():
    """true、false 末尾的 e 也是数字类字符的一整段，不合数字文法、预检不报；合法的行照常接受。"""
    assert typed(_read(_line(a="true", b="false", c="[true, false, 1e5, -0.5E-3]"))) == _expected("scope_started")


def test_top_level_must_be_an_object():
    for value, kind in (([], "数组"), ("x", "字符串"), (1, "数"), (1.5, "数"), (True, "布尔值"), (None, "null")):
        assert _read(json.dumps(value)) == Raised(EventProtocolViolation, f"事件行的顶层须为对象，收到的是{kind}")


# ---- 数值的有限性与范围（第 1 项）：按解码之后的值核，只看生效的值 ----

_CLOSED = '{"type": "session_closed", "scopeId": "s", "name": "n", "release": "confirmed", "observedS": %s}'


@pytest.mark.parametrize(("literal", "decoded"), [
    ("9007199254740993.0", 2.0 ** 53),  # 解码之后等于 2 的 53 次方
    ("-1e-400", -0.0),  # 解码之后是负零：按零核对范围，取值原样交出
    ("9007199254740992", 2 ** 53),
    ("0", 0),
], ids=["rounds-to-2^53", "negative-zero", "2^53", "zero"])
def test_numbers_are_checked_by_their_decoded_value(literal: str, decoded):
    assert typed(_read(_CLOSED % literal)) == _expected("session_closed", release="confirmed", observed_s=decoded)


def test_numbers_beyond_the_range_are_ordinary_violations_that_do_not_echo_infinity():
    assert _read(_CLOSED % "1e400") == Raised(EventProtocolViolation, "session_closed 的 observedS 须为不超过 2 的 53 次方的非负有限数，收到非有限数")
    assert _read(_CLOSED % "9007199254740994") == (
        Raised(EventProtocolViolation, "session_closed 的 observedS 须为不超过 2 的 53 次方的非负有限数，收到 9007199254740994"))
    assert _read(_CLOSED % "1e308") == Raised(EventProtocolViolation, "session_closed 的 observedS 须为不超过 2 的 53 次方的非负有限数，收到 1e+308")


def test_values_that_do_not_take_effect_are_not_range_checked():
    """被后一个重复键盖掉的 1e400 与孤立代理码元、不认识的键里的 1e400 与孤立代理码元都不生效，只受看整行的那几项约束。"""
    overwritten = '{"type": "session_closed", "scopeId": "s", "name": "n", "release": "confirmed", "observedS": 1e400, "observedS": 3}'
    assert typed(_read(overwritten)) == _expected("session_closed", release="confirmed", observed_s=3)
    assert typed(_read('{"type": "scope_started", "scopeId": "\\ud800", "scopeId": "s"}')) == _expected("scope_started")
    assert typed(_read(_line(x="1e400", y='"\\ud800"', z='{"\\udc00": 1e400}'))) == _expected("scope_started")
    step = '{"type": "step_done", "scenarioId": "s:0", "stepIndex": 0, "status": "passed", "cost": {"zz": 1e400, "tokens": 1}}'
    # 认识的对象里不认识的子键同样忽略
    assert typed(_read(step)) == _expected("step_done", cost=Cost(tokens=1, time_worked_s=None))


# ---- 各项的两个方向（第 2 到 14 项）----

_SCOPE_EVENTS = {
    "scope_started": {"type": "scope_started"},
    "scope_done": {"type": "scope_done"},
    "session_opened": {"type": "session_opened", "name": "n", "origin": "attempted"},
    "session_closed": {"type": "session_closed", "name": "n", "release": "confirmed"},
}
_SCENARIO_EVENTS = {
    "scenario_started": {"type": "scenario_started"},
    "step_started": {"type": "step_started", "stepIndex": 0},
    "step_done": {"type": "step_done", "stepIndex": 0, "status": "passed"},
    "step_skipped": {"type": "step_skipped", "stepIndex": 0},
    "scenario_done": {"type": "scenario_done", "status": "passed"},
}
_STEP_EVENTS = {
    "step_started": {"type": "step_started", "scenarioId": "s:0"},
    "step_done": {"type": "step_done", "scenarioId": "s:0", "status": "passed"},
    "step_skipped": {"type": "step_skipped", "scenarioId": "s:0"},
}
_NOT_NONEMPTY_TEXT = [("", '""'), (5, "5"), (["x"], "数组"), ({"x": 1}, "对象"), (True, "true")]


@pytest.mark.parametrize("etype", sorted(_SCOPE_EVENTS))
def test_scope_id_is_a_required_nonempty_string_that_is_only_checked(etype: str):
    """第 2 项：四种事件的 scopeId 是必有的非空字符串；只核不用，取值原样交出。"""
    base = _SCOPE_EVENTS[etype]
    release = {"release": "confirmed"} if etype == "session_closed" else {}
    assert typed(_read({**base, "scopeId": "login"})) == _expected(etype, scope_id="login", **release)
    assert _read(base) == Raised(EventProtocolViolation, f"{etype} 缺少 scopeId")
    assert _read({**base, "scopeId": None}) == Raised(EventProtocolViolation, f"{etype} 缺少 scopeId")
    for bad, echoed in _NOT_NONEMPTY_TEXT:
        assert _read({**base, "scopeId": bad}) == Raised(EventProtocolViolation, f"{etype} 的 scopeId 须为非空字符串，{_received(echoed)}")


def _received(echoed: str) -> str:
    return f"收到 {echoed}" if echoed[0].isascii() else f"收到{echoed}"


@pytest.mark.parametrize("etype", sorted(_SCENARIO_EVENTS))
def test_scope_id_on_scenario_and_step_events_is_an_unknown_key(etype: str):
    """第 2 项：scenario 与 step 事件不认识 scopeId，取什么值都按不认识的键忽略。"""
    base = {**_SCENARIO_EVENTS[etype], "scenarioId": "s:0"}
    assert typed(_read({**base, "scopeId": ["x"]})) == _expected(etype)


@pytest.mark.parametrize("etype", sorted(_SCENARIO_EVENTS))
def test_scenario_id_is_a_required_nonempty_string(etype: str):
    """第 3 项。"""
    base = _SCENARIO_EVENTS[etype]
    assert typed(_read({**base, "scenarioId": "features/a.feature:3"})) == _expected(etype, scenario_id="features/a.feature:3")
    assert _read(base) == Raised(EventProtocolViolation, f"{etype} 缺少 scenarioId")
    assert _read({**base, "scenarioId": None}) == Raised(EventProtocolViolation, f"{etype} 缺少 scenarioId")
    for bad, echoed in _NOT_NONEMPTY_TEXT:
        assert _read({**base, "scenarioId": bad}) == Raised(EventProtocolViolation, f"{etype} 的 scenarioId 须为非空字符串，{_received(echoed)}")


@pytest.mark.parametrize("etype", sorted(_STEP_EVENTS))
def test_step_index_is_a_required_nonnegative_integer(etype: str):
    """第 4 项：「整数」不含布尔，1.0 与 1e2 解出的是浮点数，不是整数；上限 2 的 53 次方。"""
    base = _STEP_EVENTS[etype]
    assert typed(_read({**base, "stepIndex": 0})) == _expected(etype, step_index=0)
    assert typed(_read({**base, "stepIndex": 2 ** 53})) == _expected(etype, step_index=2 ** 53)
    assert _read(base) == Raised(EventProtocolViolation, f"{etype} 缺少 stepIndex")
    rule = f"{etype} 的 stepIndex 须为不超过 2 的 53 次方的非负整数"
    for literal, echoed in (("-1", "-1"), ("true", "true"), ("1.0", "1.0"), ("1e2", "100.0"), ('"0"', '"0"'),
                            (str(2 ** 53 + 1), str(2 ** 53 + 1))):
        line = json.dumps(base)[:-1] + f', "stepIndex": {literal}}}'
        assert _read(line) == Raised(EventProtocolViolation, f"{rule}，收到 {echoed}")


_STEP = {"type": "step_done", "scenarioId": "s:0", "stepIndex": 0, "status": "passed"}


def test_votes_range_of_its_own():
    """第 5 项：votes 缺省或是对象；yes 与 total 是必有的非负整数，total 至少为 1，yes 不超过 total。不与 status 比较。"""
    assert (typed(_read(_STEP)), typed(_read({**_STEP, "votes": None}))) == (_expected("step_done"), _expected("step_done"))
    assert typed(_read({**_STEP, "votes": {"yes": 0, "total": 1}})) == _expected("step_done", votes=Votes(yes=0, total=1))
    assert typed(_read({**_STEP, "status": "failed", "votes": {"yes": 3, "total": 3}})) == _expected(  # 不与判定比较
        "step_done", status=Status.FAILED, votes=Votes(yes=3, total=3))
    assert _read({**_STEP, "votes": "3/3"}) == Raised(EventProtocolViolation, 'step_done 的 votes 须为对象，收到 "3/3"')
    assert _read({**_STEP, "votes": [3, 3]}) == Raised(EventProtocolViolation, "step_done 的 votes 须为对象，收到数组")
    assert _read({**_STEP, "votes": {"yes": 1}}) == Raised(EventProtocolViolation, "step_done 缺少 votes.total")
    assert _read({**_STEP, "votes": {"total": 1, "yes": None}}) == Raised(EventProtocolViolation, "step_done 缺少 votes.yes")
    rule = "须为不超过 2 的 53 次方的非负整数"
    assert _read({**_STEP, "votes": {"yes": -1, "total": 1}}) == Raised(EventProtocolViolation, f"step_done 的 votes.yes {rule}，收到 -1")
    assert _read({**_STEP, "votes": {"yes": True, "total": 1}}) == Raised(EventProtocolViolation, f"step_done 的 votes.yes {rule}，收到 true")
    assert _read({**_STEP, "votes": {"yes": 1.0, "total": 1}}) == Raised(EventProtocolViolation, f"step_done 的 votes.yes {rule}，收到 1.0")
    assert _read({**_STEP, "votes": {"yes": 0, "total": 0}}) == Raised(EventProtocolViolation, "step_done 的 votes.total 须至少为 1，收到 0")
    assert _read({**_STEP, "votes": {"yes": 4, "total": 3}}) == Raised(
        EventProtocolViolation, "step_done 的 votes.yes 须不超过 votes.total（3），收到 4")


def test_cost_native_quantities():
    """第 6 项：cost 缺省或是对象；tokens 缺省或是非负整数；time_worked_s 缺省或是非负有限数。"""
    assert typed(_read(_STEP)) == _expected("step_done")
    assert typed(_read({**_STEP, "cost": {}})) == _expected("step_done", cost=Cost(tokens=None, time_worked_s=None))
    assert typed(_read({**_STEP, "cost": {"tokens": 0, "time_worked_s": 0}})) == _expected(
        "step_done", cost=Cost(tokens=0, time_worked_s=0))
    assert typed(_read({**_STEP, "cost": {"tokens": 2 ** 53, "time_worked_s": 2.5}})) == _expected(
        "step_done", cost=Cost(tokens=2 ** 53, time_worked_s=2.5))
    assert _read({**_STEP, "cost": "9.3"}) == Raised(EventProtocolViolation, 'step_done 的 cost 须为对象，收到 "9.3"')
    int_rule = "step_done 的 cost.tokens 须为不超过 2 的 53 次方的非负整数"
    for literal in ("-1", "1.5", "2.0", "true", '"1"', str(2 ** 53 + 1)):
        line = json.dumps(_STEP)[:-1] + f', "cost": {{"tokens": {literal}}}}}'
        assert _read(line) == Raised(EventProtocolViolation, f"{int_rule}，收到 {literal}")
    num_rule = "step_done 的 cost.time_worked_s 须为不超过 2 的 53 次方的非负有限数"
    for literal, echoed in (("-0.5", " -0.5"), ('"1"', ' "1"'), ("true", " true"), ("1e400", "非有限数")):
        line = json.dumps(_STEP)[:-1] + f', "cost": {{"time_worked_s": {literal}}}}}'
        assert _read(line) == Raised(EventProtocolViolation, f"{num_rule}，收到{echoed}")


def test_error_type_and_message_are_strings_checked_before_redaction():
    """第 7 项：errorType 与 message 各自缺省或是字符串（类别集保持开放：不认识的类别原样读入，判定只看 status）；message 先核、
    再脱敏。"""
    for status in (Status.ERROR, Status.FAILED):
        ev = _read({**_STEP, "status": status.value, "errorType": "brand_new_category"})
        assert typed(ev) == _expected("step_done", status=status, error_type="brand_new_category")
    assert _read({**_STEP, "errorType": 5}) == Raised(EventProtocolViolation, "step_done 的 errorType 须为字符串，收到 5")
    assert _read({**_STEP, "message": 5}) == Raised(EventProtocolViolation, "step_done 的 message 须为字符串，收到 5")
    assert _read({**_STEP, "message": ["m"]}) == Raised(EventProtocolViolation, "step_done 的 message 须为字符串，收到数组")


@pytest.mark.parametrize("etype", ["step_done", "scenario_done", "scope_done"])
def test_report_refs_shape(etype: str):
    """第 8 项：reportRefs 缺省或是数组；每项是对象，kind 是非空字符串，ref 是字符串（不按 URI 拆），label 缺省或是字符串。位置带
    下标。三级事件共用一张子表。"""
    base = {"step_done": _STEP, "scenario_done": {"type": "scenario_done", "scenarioId": "s:0", "status": "passed"},
            "scope_done": {"type": "scope_done", "scopeId": "s"}}[etype]
    ok = [{"kind": "k", "ref": ""}, {"kind": "k", "ref": "file://[", "label": None}, {"kind": "k", "ref": "s3://b/a#b?c", "label": "L"}]
    assert typed(_read({**base, "reportRefs": ok})) == _expected(etype, report_refs=(
        ReportRef(kind="k", ref="", label=None), ReportRef(kind="k", ref="file://[", label=None),
        ReportRef(kind="k", ref="s3://b/a#b?c", label="L")))
    assert (typed(_read({**base, "reportRefs": []})), typed(_read({**base, "reportRefs": None}))) == (_expected(etype), _expected(etype))
    for bad, echoed in ((0, " 0"), ("", ' ""'), ({}, "对象"), (False, " false"), ("x", ' "x"')):
        assert _read({**base, "reportRefs": bad}) == Raised(EventProtocolViolation, f"{etype} 的 reportRefs 须为数组，收到{echoed}")
    assert _read({**base, "reportRefs": [ok[0], "x"]}) == Raised(EventProtocolViolation, f'{etype} 的 reportRefs[1] 须为对象，收到 "x"')
    assert _read({**base, "reportRefs": [{}]}) == Raised(EventProtocolViolation, f"{etype} 缺少 reportRefs[0].kind")
    assert _read({**base, "reportRefs": [{"kind": "k"}]}) == Raised(EventProtocolViolation, f"{etype} 缺少 reportRefs[0].ref")
    assert _read({**base, "reportRefs": [ok[0], ok[1], {"kind": "", "ref": "r"}]}) == (
        Raised(EventProtocolViolation, f'{etype} 的 reportRefs[2].kind 须为非空字符串，收到 ""'))
    assert _read({**base, "reportRefs": [{"kind": "k", "ref": 5}]}) == Raised(
        EventProtocolViolation, f"{etype} 的 reportRefs[0].ref 须为字符串，收到 5")
    assert _read({**base, "reportRefs": [{"kind": "k", "ref": "r", "label": 5}]}) == (
        Raised(EventProtocolViolation, f"{etype} 的 reportRefs[0].label 须为字符串，收到 5"))


_OPENED = {"type": "session_opened", "scopeId": "s", "sessionId": "arn:x", "name": "n", "origin": "created"}


def test_device_is_an_opaque_object_whose_numbers_strings_and_key_names_are_checked():
    """第 9 项：device 缺省或是对象，键与类型不核；其中的数值按第 1 项、字符串与键名按第 13 项核。位置只给到出问题的那一个键或下标。"""
    nested = {"platform": "android", "extra": [1, {"deep": [2 ** 53, -(2 ** 53), "s", None, True, {"z": 0.5}]}]}
    assert typed(_read({**_OPENED, "device": nested})) == _expected("session_opened", origin="created", session_id="arn:x", device={
        "platform": "android", "extra": [1, {"deep": [2 ** 53, -(2 ** 53), "s", None, True, {"z": 0.5}]}]})
    assert typed(_read({**_OPENED, "device": {}})) == _expected("session_opened", origin="created", session_id="arn:x", device={})
    for bad, echoed in (("pixel", ' "pixel"'), ([1], "数组"), (0, " 0"), ("", ' ""')):
        assert _read({**_OPENED, "device": bad}) == Raised(EventProtocolViolation, f"session_opened 的 device 须为对象，收到{echoed}")
    rule = "须为绝对值不超过 2 的 53 次方的有限数"
    line = json.dumps(_OPENED)[:-1] + ', "device": {"a": [1, {"b": 1e400}]}}'
    assert _read(line) == Raised(EventProtocolViolation, f'session_opened 的 device 里 "b" 的值{rule}，收到非有限数')
    assert _read({**_OPENED, "device": {"a": [0, 2 ** 53 + 1]}}) == Raised(
        EventProtocolViolation, f"session_opened 的 device 里下标 1 的值{rule}，收到 9007199254740993")
    assert _read({**_OPENED, "device": {"model": "\ud800"}}) == (
        Raised(EventProtocolViolation, 'session_opened 的 device 里 "model" 的值须能按 UTF-8 编码，收到 "\\ud800"'))
    assert _read({**_OPENED, "device": {"ok": {"\udc00": 1}}}) == Raised(
        EventProtocolViolation, 'session_opened 的 device 里的键名须能按 UTF-8 编码，收到 "\\udc00"')


_CLOSED_BASE = {"type": "session_closed", "scopeId": "s", "sessionId": "arn:x", "name": "n", "release": "confirmed"}


def test_session_closed_observed_s_and_provider_minutes():
    """第 10 项：observedS 缺省或是有限的非负数（null 保持 None、不改成 0）；providerMinutes 缺省或是不透明对象。"""
    def closed(**fields):
        return _expected("session_closed", release="confirmed", session_id="arn:x", **fields)

    assert (typed(_read(_CLOSED_BASE)), typed(_read({**_CLOSED_BASE, "observedS": None}))) == (closed(), closed())
    assert typed(_read({**_CLOSED_BASE, "observedS": 0})) == closed(observed_s=0)
    assert typed(_read({**_CLOSED_BASE, "observedS": 612.4})) == closed(observed_s=612.4)
    rule = "session_closed 的 observedS 须为不超过 2 的 53 次方的非负有限数"
    for bad, echoed in ((-1, " -1"), (1e308, " 1e+308"), ("12", ' "12"'), (True, " true"), ([1], "数组")):
        assert _read({**_CLOSED_BASE, "observedS": bad}) == Raised(EventProtocolViolation, f"{rule}，收到{echoed}")
    minutes = {"total": 11, "metered": 11, "unmetered": 0}
    assert typed(_read({**_CLOSED_BASE, "providerMinutes": minutes})) == closed(
        provider_minutes={"total": 11, "metered": 11, "unmetered": 0})
    for bad, echoed in (("5", ' "5"'), ([1], "数组")):
        assert _read({**_CLOSED_BASE, "providerMinutes": bad}) == Raised(
            EventProtocolViolation, f"session_closed 的 providerMinutes 须为对象，收到{echoed}")
    line = json.dumps(_CLOSED_BASE)[:-1] + ', "providerMinutes": {"total": 1e400}}'
    assert _read(line) == Raised(EventProtocolViolation, 'session_closed 的 providerMinutes 里 "total" 的值须为绝对值不超过 2 的 53 次方的有限数，收到非有限数')


def test_closed_sets_and_session_names():
    """第 11 项里的封闭集合与会话名：origin、release 的新值拒绝；name 是必有的非空字符串。"""
    assert _read({**_OPENED, "origin": "pending"}) == (
        Raised(EventProtocolViolation, 'session_opened 的 origin 须为 "created"、"discovered" 或 "attempted"，收到 "pending"'))
    assert _read({**_CLOSED_BASE, "release": "stopped"}) == Raised(
        EventProtocolViolation, 'session_closed 的 release 须为 "confirmed" 或 "unconfirmed"，收到 "stopped"')
    for base, etype in ((_OPENED, "session_opened"), (_CLOSED_BASE, "session_closed")):
        without = {k: v for k, v in base.items() if k != "name"}
        assert _read(without) == Raised(EventProtocolViolation, f"{etype} 缺少 name")
        assert _read({**base, "name": ""}) == Raised(EventProtocolViolation, f'{etype} 的 name 须为非空字符串，收到 ""')


def _one_of_fields(fields, at: str = "") -> dict[str, OneOf]:
    out: dict[str, OneOf] = {}
    for f in fields:
        if isinstance(f.read, OneOf):
            out[at + f.key] = f.read
        out.update(_one_of_fields(f.fields, f"{at}{f.key}."))
    return out


def test_every_closed_set_in_the_field_table_is_its_named_constant():
    """字段表里每个封闭集合的取值就是那个集合的具名常量本身，不另抄一份（ADR 0037 决策 7「读的一方」：封闭集合在 code 里都是具名常量，
    解析引用它）；session_opened 按 origin 定 sessionId 带不带的两组恰好分完 SESSION_ORIGINS，给 origin 加值时必须同时归组。"""
    found = {(etype, where): one.choices for etype, spec in EVENT_SPECS.items()
             for where, one in _one_of_fields(spec.fields).items()}
    expected = {("step_done", "status"): WIRE_STATUSES, ("scenario_done", "status"): WIRE_STATUSES,
                ("scope_done", "status"): SCOPE_DONE_STATUSES, ("session_opened", "origin"): SESSION_ORIGINS,
                ("session_closed", "release"): SESSION_RELEASES}
    assert found.keys() == expected.keys()
    assert all(found[k] is expected[k] for k in expected)
    assert WIRE_STATUSES == ("passed", "failed", "error") and SCOPE_DONE_STATUSES == ("error",)
    assert SESSION_ORIGINS == ("created", "discovered", "attempted") and SESSION_RELEASES == ("confirmed", "unconfirmed")
    # 常量就是从注解的类型取出的那个元组（is）：另写一份同值的元组即失败。注解里内联一份同值的 Literal 在运行时分辨不出（typing
    # 缓存 Literal，同值的两次写法得到同一个对象），这一种留给代码审查
    hints = {cls: get_type_hints(cls) for cls in (SessionOpened, SessionClosed, StepArgument)}
    assert get_args(hints[SessionOpened]["origin"]) is SESSION_ORIGINS
    assert get_args(hints[SessionClosed]["release"]) is SESSION_RELEASES
    assert get_args(hints[StepArgument]["kind"]) is STEP_ARGUMENT_KINDS
    assert STEP_ARGUMENT_KINDS == ("docString", "dataTable")
    [by_origin] = EVENT_SPECS["session_opened"].relations
    assert sorted(by_origin.given_for + by_origin.absent_for) == sorted(SESSION_ORIGINS)


_SCOPE_DONE = {"type": "scope_done", "scopeId": "s", "sessionId": "x"}
_SCOPE_ERROR = {"status": "error", "errorType": "precheck_failed", "message": "m"}


def test_scope_done_error_fields_come_and_go_together_by_the_absent_rule():
    """第 11 项：三项要么都缺省、要么都给出；「缺省」是键不在或值为 null，所以三项都写 null、只写一个 status: null，以及两种写法
    混用，都等于普通的 scope_done。只给出一部分即违约；status 只取 error，errorType 是非空字符串（类别集保持开放：不认识的类别原样
    读入），message 是字符串。"""
    plain = _expected("scope_done", session_id="x")
    for written in (_SCOPE_DONE, {**_SCOPE_DONE, "status": None, "errorType": None, "message": None}, {**_SCOPE_DONE, "status": None},
                    {**_SCOPE_DONE, "errorType": None}):
        assert typed(_read(written)) == plain, written
    for error_type in ("precheck_failed", "another_new"):
        failed = _read({**_SCOPE_DONE, **_SCOPE_ERROR, "errorType": error_type})
        assert typed(failed) == _expected("scope_done", session_id="x", status=Status.ERROR, error_type=error_type, message="m")
    sentence = "scope_done 的 status、errorType、message 须同时给出或同时缺省，只给出了 "
    for partial, given in (({"status": "error"}, "status"), ({"message": "m"}, "message"),
                           ({"status": "error", "errorType": "x"}, "status、errorType"),
                           ({"status": "error", "errorType": "x", "message": None}, "status、errorType"),
                           ({"errorType": "x", "message": "m", "status": None}, "errorType、message")):
        assert _read({**_SCOPE_DONE, **partial}) == Raised(EventProtocolViolation, sentence + given)
    assert _read({**_SCOPE_DONE, **_SCOPE_ERROR, "status": "passed"}) == Raised(
        EventProtocolViolation, 'scope_done 的 status 须为 "error"，收到 "passed"')
    assert _read({**_SCOPE_DONE, **_SCOPE_ERROR, "errorType": ""}) == Raised(EventProtocolViolation, 'scope_done 的 errorType 须为非空字符串，收到 ""')
    assert _read({**_SCOPE_DONE, **_SCOPE_ERROR, "errorType": 7}) == Raised(EventProtocolViolation, "scope_done 的 errorType 须为非空字符串，收到 7")
    assert _read({**_SCOPE_DONE, **_SCOPE_ERROR, "message": 5}) == Raised(EventProtocolViolation, "scope_done 的 message 须为字符串，收到 5")


def test_session_opened_origin_and_session_id_are_checked_together():
    """第 12 项：attempted 的 sessionId 须缺省；created 与 discovered 须带 sessionId（非空字符串）。"""
    attempted = {"type": "session_opened", "scopeId": "s", "name": "n", "origin": "attempted"}
    assert (typed(_read(attempted)), typed(_read({**attempted, "sessionId": None}))) == (
        _expected("session_opened"), _expected("session_opened"))
    assert _read({**attempted, "sessionId": "arn:x"}) == Raised(
        EventProtocolViolation, 'session_opened 的 origin 为 "attempted" 时 sessionId 须缺省，收到 "arn:x"')
    for origin in ("created", "discovered"):
        assert typed(_read({**attempted, "origin": origin, "sessionId": "arn:x"})) == _expected(
            "session_opened", origin=origin, session_id="arn:x")
        assert _read({**attempted, "origin": origin}) == Raised(
            EventProtocolViolation, f'session_opened 的 origin 为 "{origin}" 时缺少 sessionId')
        assert _read({**attempted, "origin": origin, "sessionId": None}) == Raised(
            EventProtocolViolation, f'session_opened 的 origin 为 "{origin}" 时缺少 sessionId')


@pytest.mark.parametrize(("event", "where", "echoed"), [
    pytest.param({"type": "scope_started", "scopeId": "\ud800"}, "scopeId", '"\\ud800"', id="scopeId"),
    pytest.param({"type": "scenario_started", "scenarioId": "a\udfffb"}, "scenarioId", '"a\\udfffb"', id="scenarioId"),
    pytest.param({**_STEP, "message": "x\ud800"}, "message", '"x\\ud800"', id="message"),
    pytest.param({**_STEP, "errorType": "\udc00"}, "errorType", '"\\udc00"', id="errorType"),
    pytest.param({**_STEP, "reportRefs": [{"kind": "\ud800", "ref": "r"}]}, "reportRefs[0].kind", '"\\ud800"',
                 id="reportRefs[0].kind"),
    pytest.param({**_STEP, "reportRefs": [{"kind": "k", "ref": "file:///\ud800"}]}, "reportRefs[0].ref", '"file:///\\ud800"',
                 id="reportRefs[0].ref"),
    pytest.param({**_STEP, "reportRefs": [{"kind": "k", "ref": "r", "label": "\ud800"}]}, "reportRefs[0].label", '"\\ud800"',
                 id="reportRefs[0].label"),
    pytest.param({**_CLOSED_BASE, "name": "\ud800"}, "name", '"\\ud800"', id="name"),
    pytest.param({**_CLOSED_BASE, "sessionId": "\ud800"}, "sessionId", '"\\ud800"', id="sessionId"),
])
def test_strings_in_known_fields_must_be_encodable(event: dict, where: str, echoed: str):
    """第 13 项：认识的键里的字符串都要能按 UTF-8 编码，不含孤立的代理码元；回显时写成 \\uXXXX。"""
    assert _read(event) == Raised(EventProtocolViolation, f"{event['type']} 的 {where} 须能按 UTF-8 编码，收到 {echoed}")


# ---- sessionId 四处同一个取值范围（第 14 项；ADR 0024「字段语义」节 sessionId 条的「长度上限」）----
# session_opened 取 created：它必带 sessionId；null 与缺键的那一例改用 attempted（第 12 项）
_SESSION_ID_EVENTS = {
    "session_opened": {"type": "session_opened", "scopeId": "s", "name": "n", "origin": "created"},
    "session_closed": {"type": "session_closed", "scopeId": "s", "name": "n", "release": "confirmed"},
    "scope_started": {"type": "scope_started", "scopeId": "s"},
    "scope_done": {"type": "scope_done", "scopeId": "s"},
}


# `_SESSION_ID_EVENTS` 的各个写法读出的对象与最小写法读出的不同的那几项（会话标识另给）
_SESSION_ID_BASES_READ = {"session_opened": {"origin": "created"}, "session_closed": {"release": "confirmed"}, "scope_started": {},
                          "scope_done": {}}


def _sid(total: int, unit: str = "a") -> str:
    """恰为 total 字节（按 UTF-8 计）的会话标识；unit 为多字节字符时用 ASCII 补足余数。"""
    width = len(unit.encode("utf-8"))
    sid = unit * (total // width) + "a" * (total % width)
    assert len(sid.encode("utf-8")) == total
    return sid


@pytest.mark.parametrize("event_type", sorted(_SESSION_ID_EVENTS))
@pytest.mark.parametrize("unit", ["a", "会"], ids=["ascii", "cjk"])
def test_session_id_of_255_bytes_passes_on_all_four_events(event_type: str, unit: str):
    sid = _sid(255, unit)
    ev = _read({**_SESSION_ID_EVENTS[event_type], "sessionId": sid})
    assert typed(ev) == _expected(event_type, session_id=sid, **_SESSION_ID_BASES_READ[event_type])  # 原样，不截断


@pytest.mark.parametrize("event_type", sorted(_SESSION_ID_EVENTS))
@pytest.mark.parametrize("unit", ["a", "会"], ids=["ascii", "cjk"])
def test_session_id_over_255_bytes_is_a_protocol_violation(event_type: str, unit: str):
    """按 UTF-8 字节数判：256 字节即被拒（汉字的那一例只有 86 个字符），session_closed 同样核（同一个字段各处同一条）。"""
    assert _read({**_SESSION_ID_EVENTS[event_type], "sessionId": _sid(256, unit)}) == (
        Raised(EventProtocolViolation, f"{event_type} 的 sessionId 须至多 255 字节（按 UTF-8 计），收到 256 字节"))


@pytest.mark.parametrize("event_type", sorted(_SESSION_ID_EVENTS))
@pytest.mark.parametrize(("bad", "echoed"), [("", ' ""'), (7, " 7"), (1.5, " 1.5"), (True, " true"), (["x"], "数组"),
                                             ({"id": "x"}, "对象")],
                         ids=["empty", "int", "float", "bool", "list", "dict"])
def test_session_id_of_another_type_or_empty_is_a_protocol_violation(event_type: str, bad, echoed: str):
    """空串在四处都不合（第 14 项）：空串在 scope_started 上曾让前台把会话标识写成空串、后台写成 null。"""
    assert _read({**_SESSION_ID_EVENTS[event_type], "sessionId": bad}) == (
        Raised(EventProtocolViolation, f"{event_type} 的 sessionId 须为非空字符串，收到{echoed}"))


@pytest.mark.parametrize("event_type", sorted(_SESSION_ID_EVENTS))
def test_session_id_null_or_absent_passes(event_type: str):
    base = {**_SESSION_ID_EVENTS[event_type], **({"origin": "attempted"} if event_type == "session_opened" else {})}
    expected = _expected(event_type, **({"release": "confirmed"} if event_type == "session_closed" else {}))
    assert (typed(_read({**base, "sessionId": None})), typed(_read(base))) == (expected, expected)


# ---- 违约句里的回显（「不合时」一段）：先脱敏、再截断、再转写成只含 ASCII 的 JSON 字面量；逐字的预期供跨解释器版本比对 ----

_SCENARIO_DONE = {"type": "scenario_done", "scenarioId": "s:0"}
_STATUS_RULE = 'scenario_done 的 status 须为 "passed"、"failed" 或 "error"，收到 '


def test_echo_of_a_long_value_is_bounded_and_reports_the_length():
    assert _read({**_SCENARIO_DONE, "status": "字" * 100_000}) == (
        Raised(EventProtocolViolation, _STATUS_RULE + '"' + "\\u5b57" * 40 + '"（共 100000 个字符）'))


@pytest.mark.parametrize(("value", "echoed"), [
    ("https://h/x?gherkai_tunnel_token=T0KEN", '"https://h/x?gherkai_tunnel_token=***"'),
    ("https://user:pa55@h.example/", '"https://***@h.example/"'),
    ("wss://h/remote-endpoint/S3CRET/wd", '"wss://h/remote-endpoint/***/wd"'),
    # 令牌跨过第 40 个字符：先截断就会截在凭据中间、脱敏规则认不出它；报出的长度是脱敏之后的（原文 68 个字符）
    ("x" * 30 + "?gherkai_tunnel_token=0123456789ABCDEF", '"' + "x" * 30 + '?gherkai_t"（共 55 个字符）'),
], ids=["query-token", "userinfo", "endpoint-token", "token-across-the-cut"])
def test_echo_redacts_before_truncating(value: str, echoed: str):
    # 期望里的回显不带 T0KEN、pa55、S3CRET 与 0123456789ABCDEF 这几段凭据
    assert _read({**_SCENARIO_DONE, "status": value}) == Raised(EventProtocolViolation, _STATUS_RULE + echoed)


def test_echo_of_scalars_containers_and_non_ascii_is_ascii_and_version_independent():
    assert _read({**_SCENARIO_DONE, "status": {"passed": True}}) == Raised(EventProtocolViolation, _STATUS_RULE[:-1] + "对象")
    assert _read({**_SCENARIO_DONE, "status": ["passed"]}) == Raised(EventProtocolViolation, _STATUS_RULE[:-1] + "数组")
    assert _read({**_SCENARIO_DONE, "status": False}) == Raised(EventProtocolViolation, _STATUS_RULE + "false")
    assert _read({**_SCENARIO_DONE, "status": 2.5}) == Raised(EventProtocolViolation, _STATUS_RULE + "2.5")
    assert _read({**_SCENARIO_DONE, "status": "\U0001fae9"}) == Raised(
        EventProtocolViolation, _STATUS_RULE + '"\\ud83e\\udee9"')  # 3.13 与 3.14 的表示法不同
    assert _read({**_SCENARIO_DONE, "status": "\ud800"}) == Raised(EventProtocolViolation, _STATUS_RULE + '"\\ud800"')
    line = json.dumps(_SCENARIO_DONE)[:-1] + ', "status": ' + "1" * 64 + "}"
    assert _read(line) == Raised(EventProtocolViolation, _STATUS_RULE + "1" * 40 + "（共 64 个字符）")


# ---- 「缺省」的两种写法（ADR 0024「事件的读法」条）：按字段表生成，键不在与值为 null 结论相同 ----

# 每种事件只带必有键的最小合法写法（session_opened 取 attempted：它的 sessionId 须缺省）
_MINIMAL = {
    "scope_started": {"type": "scope_started", "scopeId": "s"},
    "scenario_started": {"type": "scenario_started", "scenarioId": "s:0"},
    "step_started": {"type": "step_started", "scenarioId": "s:0", "stepIndex": 0},
    "step_done": _STEP,
    "step_skipped": {"type": "step_skipped", "scenarioId": "s:0", "stepIndex": 0},
    "scenario_done": {"type": "scenario_done", "scenarioId": "s:0", "status": "passed"},
    "scope_done": {"type": "scope_done", "scopeId": "s"},
    "session_opened": {"type": "session_opened", "scopeId": "s", "name": "n", "origin": "attempted"},
    "session_closed": {"type": "session_closed", "scopeId": "s", "name": "n", "release": "unconfirmed"},
}
# 每种事件把可缺的键都给出的写法；与官方样本合起来覆盖字段表里的每一条路径
_REF = {"kind": "evidence", "ref": "file:///tmp/e.json", "label": "evidence"}
_MAXIMAL = {
    **_MINIMAL,
    "scope_started": {"type": "scope_started", "scopeId": "s", "sessionId": "sid"},
    "step_done": {**_STEP, "status": "failed", "votes": {"yes": 1, "total": 3}, "cost": {"tokens": 5, "time_worked_s": 1.5},
                  "errorType": "assertion_failed", "message": "m", "reportRefs": [_REF]},
    "scenario_done": {"type": "scenario_done", "scenarioId": "s:0", "status": "failed", "reportRefs": [_REF]},
    "scope_done": {"type": "scope_done", "scopeId": "s", "sessionId": "sid", "reportRefs": [_REF], **_SCOPE_ERROR},
    "session_opened": {**_OPENED, "device": {"platform": "android", "model": "m", "osVersion": "15", "unit": None}},
    "session_closed": {**_CLOSED_BASE, "observedS": 1.5, "providerMinutes": {"total": 1}},
}

_FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "official_worker_events.json").read_text(encoding="utf-8"))
_OFFICIAL_LINES = [(f"{seq['name']}#{i}", entry["line"])
                   for seq in _FIXTURE["sequences"] for i, entry in enumerate(seq["lines"])]


def test_the_sample_tables_cover_every_event_type_in_the_field_table():
    event_types = {"scope_started", "scenario_started", "step_started", "step_done", "step_skipped", "scenario_done", "scope_done",
                   "session_opened", "session_closed"}
    assert set(EVENT_SPECS) == event_types
    assert set(_MINIMAL) == set(_MAXIMAL) == event_types
    assert {json.loads(line)["type"] for _name, line in _OFFICIAL_LINES} == event_types


def _optional_paths(etype: str, event: dict) -> list[tuple]:
    """按字段表找出 event 里给出了值的可缺字段的位置：键的路径，数组的一项以下标表示。"""
    out: list[tuple] = []

    def walk(fields, obj: dict, path: tuple) -> None:
        for spec in fields:
            value = obj.get(spec.key)
            if value is None:
                continue
            if not spec.required:
                out.append(path + (spec.key,))
            if spec.shape == "object" and isinstance(value, dict):
                walk(spec.fields, value, path + (spec.key,))
            elif spec.shape == "array" and isinstance(value, list):
                for i, item in enumerate(value):
                    if isinstance(item, dict):
                        walk(spec.fields, item, path + (spec.key, i))

    walk(EVENT_SPECS[etype].fields, event, ())
    return out


def _variant(event: dict, path: tuple, *, drop: bool) -> dict:
    out = copy.deepcopy(event)
    holder = out
    for step in path[:-1]:
        holder = holder[step]
    if drop:
        del holder[path[-1]]
    else:
        holder[path[-1]] = None
    return out


_BASES = [(f"maximal-{t}", json.dumps(e)) for t, e in sorted(_MAXIMAL.items())] + _OFFICIAL_LINES


@pytest.mark.parametrize("line", [line for _name, line in _BASES], ids=[name for name, _line in _BASES])
def test_absent_and_null_agree_for_every_optional_field(line: str):
    """每个给出了值的可缺字段，删掉这个键与写成 null 结论相同：都接受时解析结果相等，都拒绝时是同一句（同进同出的一组里只删一项、
    created 的开启事件删掉 sessionId 一类，两种写法同样被拒）。"""
    event = json.loads(line)
    paths = _optional_paths(event["type"], event)
    for path in paths:
        dropped, nulled = _read(_variant(event, path, drop=True)), _read(_variant(event, path, drop=False))
        assert typed(dropped) == typed(nulled), path
        # 拒绝只许是协议违约：别的异常是解析出错，两种写法以同一个异常出错不算结论相同
        assert not isinstance(dropped, Raised) or dropped.type is EventProtocolViolation, (path, dropped)


@pytest.mark.parametrize("etype", sorted(_MINIMAL))
def test_every_optional_field_may_be_omitted_or_null(etype: str):
    """应当接受的一方：在最小写法上，字段表里每个可缺的键不写与写成 null，都读出最小写法的事件；带子表的对象与数组，子表里每个
    可缺的子键不写与写成 null，都读出只带必有子键的那个值。"""
    base = _MINIMAL[etype]
    assert typed(_read(base)) == _expected(etype)
    for spec in EVENT_SPECS[etype].fields:
        if spec.required:
            continue
        assert typed(_read({**base, spec.key: None})) == _expected(etype), spec.key
        if spec.shape in ("object", "array"):
            required = {sub.key: _MAXIMAL_SUB[(spec.key, sub.key)] for sub in spec.fields if sub.required}
            whole = required if spec.shape == "object" else [required]
            for sub in spec.fields:
                if sub.required:
                    continue
                field, value = _READ_SUB[spec.key]
                with_null = {**required, sub.key: None}
                assert typed(_read({**base, spec.key: whole})) == _expected(etype, **{field: value}), f"{spec.key}.{sub.key}"
                assert typed(_read({**base, spec.key: with_null if spec.shape == "object" else [with_null]})) == (
                    _expected(etype, **{field: value})), f"{spec.key}.{sub.key}"


# 子表里必有子键的一个合法取值（上一个用例组装带子表的对象时用）
_MAXIMAL_SUB = {("votes", "yes"): 1, ("votes", "total"): 1, ("reportRefs", "kind"): "k", ("reportRefs", "ref"): "r"}
# 带可缺子键的对象与数组只给必有子键（取上表的值）时读出的值：键 → (事件对象里的字段名, 读出的值)
_READ_SUB = {
    "cost": ("cost", Cost(tokens=None, time_worked_s=None)),
    "reportRefs": ("report_refs", (ReportRef(kind="k", ref="r", label=None),)),
}


def test_scope_done_error_group_omitted_or_null_in_any_mix_is_plain():
    """同进同出的一组整组省掉、整组写 null、两种写法混用，都等于普通的 scope_done。"""
    for mix in ({"status": None, "errorType": None, "message": None}, {"status": None}, {"errorType": None, "message": None},
                {"message": None}):
        assert typed(_read({**_SCOPE_DONE, **mix})) == _expected("scope_done", session_id="x"), mix


# ---- 官方 worker 写出的事件（应当接受的一方）----


@pytest.mark.parametrize("line", [line for _name, line in _OFFICIAL_LINES], ids=[name for name, _line in _OFFICIAL_LINES])
def test_every_official_worker_sample_is_accepted(line: str):
    """两个官方 worker 写出的事件行样本（core/tests/fixtures/official_worker_events.json，每条注明出自哪个 emit 点）全部过得了协议
    核对：任一条被拒即是核对收得过紧，或 worker 的写法变了而样本没有跟上。样本只是样本，不承担覆盖 worker 走得到的全部分支；解析不多核
    由字段变异护栏里按字段表生成的合法取值组合守（cli/tests/test_event_field_mutations.py）。"""
    event_from_line(line)


def test_official_samples_cover_the_session_origins_and_releases():
    events = [event_from_line(line) for _name, line in _OFFICIAL_LINES]
    assert {e.origin for e in events if isinstance(e, SessionOpened)} == {"created", "discovered", "attempted"}
    assert {e.release for e in events if isinstance(e, SessionClosed)} == {"confirmed", "unconfirmed"}
    assert any(isinstance(e, ScopeDone) and e.scope_id == "unknown" and e.error_type == "precheck_failed" for e in events)


# ---- 解析只取字段表里的键 ----


class _ReadRecorder(dict):
    """记下解析经 get、[] 与 in 读过哪些键（路径以「.」连接，数组的项写成 []）；迭代不算读。嵌套的对象与数组里的对象一并包住。"""

    def __init__(self, data: dict, prefix: str, reads: set[str]) -> None:
        super().__init__({k: _record(v, f"{prefix}{k}", reads) for k, v in data.items()})
        self._prefix, self._reads = prefix, reads

    def get(self, key, default=None):
        self._reads.add(self._prefix + key)
        return super().get(key, default)

    def __getitem__(self, key):
        self._reads.add(self._prefix + key)
        return super().__getitem__(key)

    def __contains__(self, key):
        self._reads.add(self._prefix + key)
        return super().__contains__(key)


def _record(value, path: str, reads: set[str]):
    """把 value（位于 path）包成记读的对象；顶层的 path 是空串。"""
    if isinstance(value, dict):
        return _ReadRecorder(value, f"{path}." if path else "", reads)
    if isinstance(value, list):
        return [_record(v, f"{path}[]", reads) for v in value]
    return value


def _table_paths() -> dict[str, set[str]]:
    """字段表里每种事件认识的键的路径；不透明对象只到它自己的键。"""
    out: dict[str, set[str]] = {}
    for etype, spec in EVENT_SPECS.items():
        paths = {"type"}
        for f in spec.fields:
            paths.add(f.key)
            prefix = f"{f.key}." if f.shape == "object" else f"{f.key}[]."
            paths.update(prefix + sub.key for sub in f.fields)
        out[etype] = paths
    return out


def test_parsing_reads_only_the_keys_in_the_field_table():
    """解析只取各事件类型认识的键（ADR 0024「事件的读法」条）：用记下读键的对象包住解码之后的值，解析读过的路径都在字段表里；
    样本合起来读遍字段表的每一条路径，表里没有用不到的条目。不透明对象的内部只遍历、不按键取。"""
    table = _table_paths()
    union: dict[str, set[str]] = {t: set() for t in table}
    for _name, line in _BASES:
        reads: set[str] = set()
        value = json.loads(line)
        value["zz_unknown"] = {"deep": 1}
        _event_from_value(_record(value, "", reads))
        etype = value["type"]
        assert reads <= table[etype], reads - table[etype]
        union[etype] |= reads
    assert union == table


def _with_unknown_keys(event: dict) -> dict:
    """event 的一份副本：顶层，与字段表里给出了值的带子表的对象（votes、cost）和数组的每一项（reportRefs）各多一个不认识的键。不透明
    对象（device、providerMinutes）里的键是数据，不在此列。"""
    out = copy.deepcopy(event)
    out["zz_written_by_a_later_release"] = {"deep": [1, {"x": None}]}
    for spec in EVENT_SPECS[out["type"]].fields:
        value = out.get(spec.key)
        if spec.shape == "object" and isinstance(value, dict):
            value["zz_later"] = 1
        elif spec.shape == "array" and isinstance(value, list):
            for item in value:
                item["zz_later"] = "x"
    return out


@pytest.mark.parametrize("line", [line for _name, line in _BASES], ids=[name for name, _line in _BASES])
def test_unknown_keys_at_the_top_and_inside_known_objects_leave_the_event_unchanged(line: str):
    """读事件的一方忽略不认识的键（ADR 0037 决策 7「读的一方」、ADR 0024「事件的读法」条）：每种事件的最大写法与两个官方 worker 的
    样本，顶层与认识的对象、数组项里各多一个不认识的键，读出的事件与不带这些键时相等。"""
    event = json.loads(line)
    unknown = _with_unknown_keys(event)
    nested = [spec.key for spec in EVENT_SPECS[event["type"]].fields if spec.shape in ("object", "array") and event.get(spec.key)]
    assert unknown != event and all(unknown[k] != event[k] for k in nested), "前提：每一层都多了一个键"
    assert outcome(event_from_line, json.dumps(unknown, ensure_ascii=False)) == event_from_line(line)


# ---- 退出码约定（out-of-band 协议通道，ADR 0024「退出码约定」/ 0028）----
# 常量与翻译只在 wire 一处，adapter 不另抄一份：本组守那份单一事实源。
def test_ex_worker_network_value_is_protocol_pinned():
    """80 是跨语言约定值（两个引擎 worker 各自硬编码）——改这个数即改协议，须同步两 worker。"""
    from gherkai_core.wire import EX_WORKER_NETWORK
    assert EX_WORKER_NETWORK == 80


def test_raise_for_worker_exit_maps_codes():
    """码→异常的分类（ADR 0034 机制二「退出信息」）：0 不抛；80 → WorkerNetworkError（可重试的 network_error）；其余非零含负码
    → WorkerExitError 带原码。负码（SIGKILL 为 -9）曾按干净退出处理——进程非干净终止本身即终态信号，不再放行。"""
    from gherkai_core.errors import WorkerExitError, WorkerNetworkError
    from gherkai_core.wire import raise_for_worker_exit

    assert outcome(raise_for_worker_exit, 0, code_label="returncode") is None   # 正常退出
    killed = outcome(raise_for_worker_exit, -9, code_label="returncode")  # SIGKILL 强杀：非零 → 终态信号
    assert (killed, killed.error.exit_code) == (Raised(WorkerExitError, "worker 异常退出 returncode=-9"), -9)
    net = outcome(raise_for_worker_exit, 80, code_label="returncode")
    assert (net, net.error.exit_code) == (Raised(WorkerNetworkError, "worker 建连失败（网络/SSL 瞬时故障），退出码 80"), 80)
    # 网络故障是退出码异常的子类
    assert WorkerNetworkError.__mro__ == (WorkerNetworkError, WorkerExitError, RuntimeError, Exception, BaseException, object)
    one = outcome(raise_for_worker_exit, 1, code_label="exitCode")
    assert (one, one.error.exit_code) == (Raised(WorkerExitError, "worker 异常退出 exitCode=1"), 1)


def test_raise_for_worker_exit_label_names_the_transport_field():
    """code_label 只进消息文本：诊断行说出调用方给的退出码字段名，翻译本身与它无关。"""
    from gherkai_core.errors import WorkerExitError
    from gherkai_core.wire import raise_for_worker_exit

    # 非 80 不进 network_error 分类：确切的类型是 WorkerExitError
    assert outcome(raise_for_worker_exit, 1, code_label="returncode") == Raised(WorkerExitError, "worker 异常退出 returncode=1")
    assert outcome(raise_for_worker_exit, 137, code_label="exitCode") == Raised(WorkerExitError, "worker 异常退出 exitCode=137")


# ---- 标准 JSON 的两种读法（ADR 0037 决策 7「读的一方」的「标准 JSON」条）：read_record_json 读会被原样写回记录的内容，read_display_json
# 读只供显示的内容（证据文件，命令行工具读 worker 的能力自述与匹配查询的回答，ADR 0036「4.」「回答的读法」条）----
_OBJECT = '{"engine": "novaact", "targets": [{"device": "desktop", "ui_kinds": ["web"]}]'   # 一个对象去掉末尾的 }
_READS = ["read_record_json", "read_display_json"]


@pytest.mark.parametrize("read", _READS)
def test_standard_json_is_read_as_written(read):
    """标准 JSON 照常读出，两种读法相同；`\\ud83d\\ude00` 这样成对的代理项读成一个字符；整数的位数在解析器的上限之内照常读出，超出双精度
    浮点数范围的整数照原值读出。"""
    from gherkai_core import wire

    assert getattr(wire, read)(_OBJECT + ', "later": [1.5, null, true, "\\ud83d\\ude00", 123456789012345678901234567890, 1e-400, '
                               + "1" + "0" * 400 + "]}") == {
        "engine": "novaact", "targets": [{"device": "desktop", "ui_kinds": ["web"]}],
        "later": [1.5, None, True, "\U0001F600", 123456789012345678901234567890, 0.0, 10 ** 400]}


@pytest.mark.parametrize("text, literal", [
    (_OBJECT + ', "later": NaN}', "NaN"), (_OBJECT + ', "later": Infinity}', "Infinity"),
    (_OBJECT + ', "later": [-Infinity]}', "-Infinity"), (_OBJECT + ', "later": NaN, "later": 1}', "NaN"),
], ids=["nan", "infinity", "negative-infinity-nested", "nan-overridden-by-a-later-key"])
@pytest.mark.parametrize("read", _READS)
def test_non_json_literals_anywhere_are_not_json(text, literal, read):
    """NaN、Infinity、-Infinity 出现在任何位置（不认识的键里、嵌套里、被后一个重复键盖掉的值里）都按不是 JSON，两种读法相同：抛
    `NonStandardJsonConstant`，点名读到的那一个；它是 ValueError，不是文法合法而读不成的 `UnreadableJsonValue`。"""
    from gherkai_core import wire
    from gherkai_core.wire import NonStandardJsonConstant

    got = outcome(getattr(wire, read), text)
    assert (got, got.error.literal) == (Raised(NonStandardJsonConstant, f"{literal} 不属标准 JSON"), literal)
    assert NonStandardJsonConstant.__mro__ == (NonStandardJsonConstant, ValueError, Exception, BaseException, object)


@pytest.mark.parametrize("text", [
    _OBJECT + ', "later": 1e400}', _OBJECT + ', "later": [-1e400]}', _OBJECT + ', "later": 1.5e999}',
    _OBJECT + ', "note": "\\ud800", "n": 1e400}',
], ids=["overflow", "negative-overflow-nested", "overflow-with-a-fraction", "with-a-lone-surrogate"])
@pytest.mark.parametrize("read", _READS)
def test_a_number_read_as_infinite_is_rejected_by_both_readings(text, read):
    """数值须是有限数：按双精度读成无穷的数字字面量（超出双精度浮点数范围），两种读法相同，抛 `UnwritableJson`（文法合法而读不成的
    `UnreadableJsonValue` 之一），`problem` 是 `non_finite_number`，同一段文本另有不成对的代理项时同样报这一种；异常的文字是陈述这一种的
    半句（「有……」），读入口接在自己的主语之后。"""
    from gherkai_core import wire
    from gherkai_core.wire import UnreadableJsonValue, UnwritableJson

    got = outcome(getattr(wire, read), text)
    assert (got, got.error.problem) == (Raised(UnwritableJson, "有超出双精度浮点数范围的数字"), "non_finite_number")
    assert UnwritableJson.__mro__ == (UnwritableJson, UnreadableJsonValue, ValueError, Exception, BaseException, object)


_LONE_SURROGATES = [
    (', "note": "\\ud800"}', "note", "\ud800"),
    (', "\\udc00": 1}', "\udc00", 1),
    (', "note": "a\\ude00b"}', "note", "a\ude00b"),
    (', "pattern": "^(?<e>[\\ud800-\\udbff][\\udc00-\\udfff])$"}', "pattern", "^(?<e>[\ud800-\udbff][\udc00-\udfff])$"),
]
_LONE_SURROGATE_IDS = ["lone-high-surrogate", "lone-low-surrogate-in-a-key", "lone-low-surrogate-inside", "surrogate-ranges-of-a-pattern"]


@pytest.mark.parametrize("extra, key, value", _LONE_SURROGATES, ids=_LONE_SURROGATE_IDS)
def test_lone_surrogates_are_rejected_in_content_written_back_to_records(extra, key, value):
    """会被写回记录的内容（`read_record_json`）：字符串或键里不成对的代理项读不成，抛 `UnwritableJson`，`problem` 是 `lone_surrogate`，
    文字是陈述这一种的半句。"""
    from gherkai_core.wire import UnreadableJsonValue, UnwritableJson, read_record_json

    got = outcome(read_record_json, _OBJECT + extra)
    assert (got, got.error.problem) == (Raised(UnwritableJson, "有不成对的代理项"), "lone_surrogate")
    assert UnwritableJson.__mro__ == (UnwritableJson, UnreadableJsonValue, ValueError, Exception, BaseException, object)


@pytest.mark.parametrize("extra, key, value", _LONE_SURROGATES, ids=_LONE_SURROGATE_IDS)
def test_lone_surrogates_are_read_in_content_only_displayed(extra, key, value):
    """只供显示的内容（`read_display_json`）：字符串或键里不成对的代理项照常读出（不带 u 标志的正则用代理项区间匹配基本平面之外的字符），
    读出的值与文本里写的相同。"""
    from gherkai_core.wire import read_display_json

    assert read_display_json(_OBJECT + extra) == {"engine": "novaact", "targets": [{"device": "desktop", "ui_kinds": ["web"]}],
                                                  key: value}


@pytest.mark.parametrize("text", [
    "1" * 4301, _OBJECT + ', "later": ' + "1" * 4301 + "}", _OBJECT + ', "later": [-' + "9" * 5000 + "]}",
    _OBJECT + ', "later": ' + "1" * 4301 + ', "later": 1}',
], ids=["bare", "in-an-unknown-key", "negative-nested", "overridden-by-a-later-key"])
@pytest.mark.parametrize("read", _READS)
def test_an_integer_with_more_digits_than_the_interpreter_reads_is_its_own_kind(text, read):
    """合法 JSON 里位数超过解释器整数位数上限（缺省 4300 位）的整数字面量，出现在任何位置（含被后一个重复键盖掉的值里），两种读法相同：抛
    `IntegerTooLong`（文法合法而读不成的 `UnreadableJsonValue` 之一），不是 `UnwritableJson` 也不是 `json.JSONDecodeError`，文字是陈述这一种
    的半句、不带解释器的原话；上限之内照常读出。"""
    import sys

    from gherkai_core import wire
    from gherkai_core.wire import IntegerTooLong, UnreadableJsonValue

    assert sys.get_int_max_str_digits() == 4300  # 前提：用例按缺省的上限写
    assert outcome(getattr(wire, read), text) == Raised(IntegerTooLong, "有位数超出可读范围的整数")
    # 它不是 UnwritableJson，也不是 json.JSONDecodeError
    assert IntegerTooLong.__mro__ == (IntegerTooLong, UnreadableJsonValue, ValueError, Exception, BaseException, object)
    assert typed(outcome(getattr(wire, read), "1" * 4300)) == typed(int("1" * 4300))


@pytest.mark.parametrize("read", _READS)
def test_text_that_is_not_json_or_nested_too_deep_raises_value_error(read):
    """不是 JSON 与嵌套深到解析器读不了，两种读法都抛 ValueError（调用方只接一种异常），不是 RecursionError，也不是文法合法而读不成的
    `UnreadableJsonValue`。"""
    from gherkai_core import wire

    # 不是 JSON 的，异常是解析器自己的 json.JSONDecodeError（ValueError 的子类）
    assert outcome(getattr(wire, read), "{不是 JSON") == Raised(
        json.JSONDecodeError, "Expecting property name enclosed in double quotes: line 1 column 2 (char 1)")
    assert outcome(getattr(wire, read), "[" * 100000 + "]" * 100000) == Raised(ValueError, "JSON 的嵌套超出解析器能读的层数")


def test_the_session_id_limit_is_255_bytes():
    """会话标识的字节上限：别处的用例拿这个常量拼输入，取值在这里钉住。"""
    from gherkai_core.wire import MAX_SESSION_ID_BYTES

    assert MAX_SESSION_ID_BYTES == 255
