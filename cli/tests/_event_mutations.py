"""字段变异护栏（`test_event_field_mutations.py`）的用例生成与三种执行方式的驱动（ADR 0024「事件的读法」条「字段变异用例是实施
护栏」一句及其判据）。

这组测试声称守的范围只有下面三条，范围之外的不算它守的：
1. 生成的变异用例在解析与之后各步都不出错：解析不收的只抛协议违约（说明有界、不含令牌原文）；解析收下的，之后三种执行方式的归约、
   终结、落库、报告生成与命令行的机读输出都不抛错，机读输出与存下的判定明细、manifest 是标准 JSON，报告入口页不原样回显取值里的
   标记，三路的终态与判定明细相同（比哪几样见第 3 条）。用例是有限的一组：按字段逐个换成
   通用取值与上下文取值（`generate_cases`）、结构性的改法、整行写法（`whole_line_cases`）、验收样例（`accept_samples`）与官方样本
   （`official_sequences`），一个用例只改一处，或把同一路径的全部出现处改成同一个值；这组之外的取值与多处同时改的组合不在其内。官方
   样本只是样本，不承担覆盖 worker 走得到的全部分支。
2. 解析器不多核：每种事件各字段合法取值的整个笛卡儿积（`legal_combinations`）里，只有违反 ADR 写明的两处字段关系（`DECLARED_RELATIONS`，
   字段表里的关系须与它相同）的组合被拒，其余全部接受，任意两个字段的全部取值配对因此都在其内。取值只分到这几类：缺省的两种写法、各
   枚举值（errorType 取已知的各类别与一个未知类别）、一个代表取值，票数另取过半与不过半两种（读端按多数票重算判定是条文点名的
   被拒做法）；其余字段同一类里不同取值之间的区别不在其内，按那些取值的大小判断的关系查不出。只解析，不走流水线。
3. 三路比较比的是 JSON 的值连同类型（`canonical`：true 与 1、1 与 1.0 都不相等），比这几样：终态（运行态里每个 job 的状态、会话标识与
   说明，run 的状态与说明）；按运行态点名的标识从各自的判定存储读回的明细；CLI 的 status --json 与 explain --json；前台每次执行中的
   写之后的各 job 条目，与另两路的事件记录截到同一位置、以同一基线投影的结果。这几样里，排除表（`DETAIL_VOLATILE`、`DOC_VOLATILE`，
   每项写明它为什么各路不同）之外的差别都报出；表里的项换成只记有没有这个键与 JSON 类型的占位，不删键，只有某几种执行方式才有的
   一项（事件水位）另核只在那几种里出现、那几种之间按值比。run 标识与取自注入时钟的各个时刻按值比。报告的 report_index 只在前台
   与本机后台之间比；存下的判定明细与 manifest 的原始字节只核是标准 JSON、不跨路比，存下的写法各路不同而读回之后相同的报不出。三路
   一致而共同出错的不在比较之内，明细归属例外：每一路各自核 status --json 里的 result_id 等于这一路运行态里这个 job 点名的标识、
   指向这一路为这个 job 存下的那份明细（`ownership_problems`）。比较遇到意料之外的 JSON 类型（例如该是对象的位置是数组）时报出
   那个位置与实际的类型，不抛错。

放在名字唯一的模块里（与 `_fake_worker.py` 同理）：`cli/tests` 没有 `__init__.py`，`conftest.py` 以顶层模块名载入。护栏放在 cli 的测试
里，因为被接受的用例要走到命令行的机读输出（`run --json`、`status --json`、`explain --json`），core 的测试不能 import cli。

- 字段从 `wire.EVENT_SPECS` 枚举（唯一的枚举源）：每种事件认识的键、对象与数组的子键、不透明对象、封闭集合的取值（`wire.OneOf`），
  都由字段表给出，新增字段自动进用例；哪些键可以缺省同样只读字段表（`FieldSpec.required`）。例外有两处，预期另行声明，字段表变了，
  预期不随之变：字段关系按 ADR 的两处声明（`DECLARED_RELATIONS`）；errorType 的合法取值是已知的各类别与一个未知类别
  （`ERROR_TYPE_VALUES`）。
- 基准是两个 job 的 run（`BASES`）：设备 job A 走完整的事件序列，桌面 job B 在执行前被拒；各条基准事件是变异的落点（`TARGETS`）。
- 取值（`VALUES`）是一组通用值，另加上下文取值（另一个 job 的标识、定义之外的 scenario 与 step）；基准里取值在 model 的封闭集合之内的
  路径，再并入全部 Literal 与枚举值。`Raw` 把 JSON 解析器才认得的数字写法与三个非 JSON 字面量原样拼进事件行。
- 三种执行方式各有一个驱动（`run_foreground`、`run_local_detached`、`run_cloud`），都调生产代码：前台经调度循环、落库服务与真实的
  事件记录器，引擎替身 `LineEngine` 逐行调子进程读端的同一个处理函数（`subprocess_engine.line_to_event`）；本机后台与云端把原始行
  写进各自的事件存储，由推进步骤（`reconcile.tick`）投影与终结。三者之后都走 CLI 的 status --json 与 explain --json（云端在 moto 上），
  再由 `disagreements` 比较。
"""
from __future__ import annotations

import contextlib
import copy
import io
import itertools
import json
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import get_args, get_type_hints
from urllib.parse import unquote

import pytest

from gherkai_core import reconcile, wire
from gherkai_core.adapters.event_log.recording import EventRecordingEngine
from gherkai_core.adapters.event_log.sqlite import SqliteEventLog
from gherkai_core.adapters.subprocess_engine import line_to_event
from gherkai_core.errors import EventProtocolViolation
from gherkai_core.model import (DeviceFarmRequest, ErrorType, Event, Job, JobResult, JobState, RunMeta, RunState, Scenario,
                                SessionClosed, SessionOpened, Status, Step, Target)
from gherkai_core.named_details import load_named_details
from gherkai_core.persist import RunPersistence, initial_run_state
from gherkai_core.project import EventRecord, project, recover_from_events
from gherkai_core.schedule import ScheduleOpts, schedule
from gherkai_core.serialize import instant_to_iso, job_result_to_dict
from gherkai_runtime import compose

from gherkai_cli import render

# ============================================================================
# 基准 run
# ============================================================================

A, B = "A", "B"
SC_A, SC_B = "features/a.feature:3", "features/b.feature:5"
ARN = "arn:aws:devicefarm:us-west-2:123456789012:session:6f1c2a/9d8e7f/00000"
ARN_FOUND = "arn:aws:devicefarm:us-west-2:123456789012:session:6f1c2a/9d8e7f/00001"
# 基准里的产物引用都指向任何 run 目录之外的这个目录：三种执行方式的事件行因此逐字相同，报告链接也相同（树外一律给 file:// 绝对地址）。
# 引用落在 run 目录之内的情形另有一组用例，按执行方式各自生成事件行
OUTSIDE = "/gherkai-field-guard-elsewhere/项目 报告/build#4?x=%41"
# 带隧道令牌的地址：违约说明里不得出现令牌的原文。整串不超过回显上限（40 个字符），只截断、不脱敏时令牌会原样出现在说明里
TOKEN_MARK = "Tk5ecretMark"
TOKEN_URL = f"h://x/?gherkai_tunnel_token={TOKEN_MARK}"

T0 = datetime(2030, 1, 1, tzinfo=timezone.utc)


def _clock() -> datetime:
    return T0


JOB_A = Job(scope_id=A, scope_name="checkout", engine="midscene", timeout_s=600.0,
            scenarios=(Scenario(id=SC_A, name="下单", steps=(Step(0, "Given", "打开购物车"), Step(1, "Then", "看到总价"),
                                                             Step(2, "Then", "看到运费"))),),
            target=Target(device="android", ui_kind="web"),
            device_request=DeviceFarmRequest(project_arn="arn:aws:devicefarm:us-west-2:123456789012:project:p", os_version="15",
                                             billing_method="METERED"))
JOB_B = Job(scope_id=B, scope_name="login", engine="novaact", timeout_s=600.0,
            scenarios=(Scenario(id=SC_B, name="登录", steps=(Step(0, "Given", "打开首页"),)),))
JOBS = (JOB_A, JOB_B)


def _ref(kind: str, name: str, *, label: bool = True) -> dict:
    ref = {"kind": kind, "ref": f"file://{OUTSIDE}/{name}"}
    return {**ref, "label": kind} if label else ref


# 设备描述是不透明对象，worker 原样上报：里面放一个与比较时去掉的时刻同名的键（created_at），比较只按字段路径去掉时刻，它照样参与比较
_DEVICE = {"platform": "android", "model": "Pixel 8", "osVersion": "15", "unit": "u-1", "created_at": "2029-12-31T23:00:00Z"}
_CREATED = {"type": "session_opened", "scopeId": A, "sessionId": ARN, "name": "gherkai-A-1", "origin": "created", "device": _DEVICE}
_CREATED_CLOSED = {"type": "session_closed", "scopeId": A, "sessionId": ARN, "name": "gherkai-A-1", "release": "confirmed",
                   "observedS": 12.5, "providerMinutes": {"total": 1, "metered": 1, "unmetered": 0}}
_PRECHECK = {"type": "scope_done", "scopeId": "unknown", "status": "error", "errorType": "precheck_failed",
             "message": "job 行的协议版本为 3，本 worker 只认 2"}


@dataclass(frozen=True)
class Base:
    """一个基准 run：每个 job 的事件序列（事件对象，按发出的次序），与其中作为变异落点的各条事件（`targets`：名字 → (job, 下标)）。"""

    name: str
    events: Mapping[str, tuple[dict, ...]]
    targets: Mapping[str, tuple[str, int]]


# 主基准：A 是设备 job 的完整序列（已创建的会话带设备描述并确认关闭，两个 step_done 都带成本、其中一个带票数与归因，一个被短路的 step，
# 带产物引用的 scenario 与 scope 判定）；B 在执行前被拒，只有一条 scopeId 为 "unknown" 的 scope_done（Nova worker 的 precheck_job
# 不通过时这样写）
_MAIN_A = (
    _CREATED,
    {"type": "scope_started", "scopeId": A, "sessionId": ARN},
    {"type": "scenario_started", "scenarioId": SC_A},
    {"type": "step_started", "scenarioId": SC_A, "stepIndex": 0},
    {"type": "step_done", "scenarioId": SC_A, "stepIndex": 0, "status": "passed", "cost": {"tokens": 100, "time_worked_s": 1.5},
     "reportRefs": [_ref("evidence", "step-0/evidence.json", label=False)]},
    {"type": "step_started", "scenarioId": SC_A, "stepIndex": 1},
    {"type": "step_done", "scenarioId": SC_A, "stepIndex": 1, "status": "failed", "votes": {"yes": 1, "total": 3},
     "cost": {"tokens": 7, "time_worked_s": 0.5}, "errorType": "assertion_failed", "message": "AI 断言未过多数票（1/3）：看到总价",
     "reportRefs": [_ref("evidence", "step-1/evidence.json")]},
    {"type": "step_skipped", "scenarioId": SC_A, "stepIndex": 2},
    {"type": "scenario_done", "scenarioId": SC_A, "status": "failed", "reportRefs": [_ref("report", "a.html")]},
    _CREATED_CLOSED,
    {"type": "scope_done", "scopeId": A, "sessionId": ARN, "reportRefs": [_ref("summary", "summary.json")]},
)
# 执行前失败的变体：A 先有一次结果未知的创建尝试（开启与关闭都不带 sessionId），再有已创建与按名找回的两个真实会话，最后以 scope 级
# error 结束；B 同主基准。两个真实会话都带占用时长，「同一路径在全部出现处同值」时设备计量跨会话合计
_ERROR_A = (
    {"type": "session_opened", "scopeId": A, "name": "gherkai-A-0", "origin": "attempted"},
    {"type": "session_closed", "scopeId": A, "name": "gherkai-A-0", "release": "unconfirmed"},
    _CREATED,
    _CREATED_CLOSED,
    {"type": "session_opened", "scopeId": A, "sessionId": ARN_FOUND, "name": "gherkai-A-2", "origin": "discovered"},
    {"type": "session_closed", "scopeId": A, "sessionId": ARN_FOUND, "name": "gherkai-A-2", "release": "confirmed", "observedS": 3.0},
    {"type": "scope_done", "scopeId": A, "sessionId": ARN, "status": "error", "errorType": "acquire_timeout",
     "message": "在 600 秒内没有拿到可用设备"},
)

BASES: dict[str, Base] = {
    "main": Base("main", {A: _MAIN_A, B: (_PRECHECK,)}, {
        "A.session_opened.created": (A, 0), "A.scope_started": (A, 1), "A.scenario_started": (A, 2), "A.step_started": (A, 3),
        "A.step_done.voted": (A, 6), "A.step_skipped": (A, 7), "A.scenario_done": (A, 8), "A.session_closed.created": (A, 9),
        "A.scope_done": (A, 10), "B.scope_done.precheck": (B, 0),
    }),
    "error": Base("error", {A: _ERROR_A, B: (_PRECHECK,)}, {
        "A.session_opened.attempted": (A, 0), "A.session_closed.attempted": (A, 1), "A.scope_done.error": (A, 6),
    }),
}
# 变异的落点：(基准名, 落点名)
TARGETS: tuple[tuple[str, str], ...] = tuple((b.name, t) for b in BASES.values() for t in b.targets)


def run_meta(run_id: str, jobs: Sequence[Job] = JOBS) -> RunMeta:
    return RunMeta(run_id=run_id, created_at=instant_to_iso(T0), jobs=tuple(jobs), deadline_at=instant_to_iso(T0 + timedelta(days=1)))


# ============================================================================
# 字段路径（从字段表枚举）
# ============================================================================
# 路径是键与下标的元组：("cost", "tokens")、("reportRefs", 0, "kind")；数组只取第 0 项。("type",) 是分派的键，不在字段表的各项里。


def field_paths(etype: str) -> tuple[tuple, ...]:
    """字段表里这种事件认识的全部路径：type、各字段、对象与数组的子字段。不透明对象只到它自己（内部另用探针）。"""
    out: list[tuple] = [("type",)]
    for spec in wire.EVENT_SPECS[etype].fields:
        out.append((spec.key,))
        if spec.shape == "object":
            out += [(spec.key, sub.key) for sub in spec.fields]
        elif spec.shape == "array":
            out += [(spec.key, 0, sub.key) for sub in spec.fields]
    return tuple(out)


def field_spec(etype: str, path: tuple) -> wire.FieldSpec | None:
    """路径在字段表里的那一项；("type",) 为 None。"""
    if path == ("type",):
        return None
    spec = next(s for s in wire.EVENT_SPECS[etype].fields if s.key == path[0])
    return spec if len(path) == 1 else next(s for s in spec.fields if s.key == path[-1])


def optional_path(etype: str, path: tuple) -> bool:
    """这条路径在字段表里可以缺省：它自己可缺；子字段的父字段在事件里给出，可缺只看子字段这一项。"""
    spec = field_spec(etype, path)
    return spec is not None and not spec.required


# 字段表里的字段关系须正是 ADR 0024「事件的读法」条列出的这两处（第 11、12 项）。哪些组合违反它们，按这里的声明另行判断，不调字段表里
# 关系的 check：字段表多出一条关系或改了关系的判法时，预期不随之改变
DECLARED_RELATIONS: Mapping[str, tuple[wire.Together | wire.GivenWhen, ...]] = {
    "scope_done": (wire.Together(("status", "errorType", "message")),),
    "session_opened": (wire.GivenWhen("sessionId", by="origin", given_for=("created", "discovered"), absent_for=("attempted",)),),
}


def relation_violation(etype: str, event: dict) -> str | None:
    """事件违反 `DECLARED_RELATIONS` 里这种事件的关系时，解析应当给出的那一句；不违反时为 None。「缺省」是键不在或值为 null。句子
    照解析的措辞写（`test_wire.py` 逐字核它）；回显的取值按不超过回显上限的 ASCII 字符串写出，接受方向的代表取值都是这样的字符串。"""
    for relation in DECLARED_RELATIONS.get(etype, ()):
        if isinstance(relation, wire.Together):
            given = [k for k in relation.keys if event.get(k) is not None]
            if given and len(given) != len(relation.keys):
                return f"{etype} 的 {'、'.join(relation.keys)} 须同时给出或同时缺省，只给出了 {'、'.join(given)}"
        else:
            by_value, value = event.get(relation.by), event.get(relation.key)
            if by_value in relation.absent_for and value is not None:
                return f"{etype} 的 {relation.by} 为 {json.dumps(by_value)} 时 {relation.key} 须缺省，收到 {json.dumps(value)}"
            if by_value in relation.given_for and value is None:
                return f"{etype} 的 {relation.by} 为 {json.dumps(by_value)} 时缺少 {relation.key}"
    return None


def relations_hold(event: dict) -> bool:
    """事件满足 `DECLARED_RELATIONS` 里这种事件的全部字段关系；type 不是认识的事件类型时没有关系可核。"""
    etype = event.get("type")
    return not isinstance(etype, str) or relation_violation(etype, event) is None


def object_positions(event: dict) -> tuple[tuple, ...]:
    """事件里认识的对象所在的位置：顶层、对象字段、数组字段的第 0 项、不透明对象。不认识的键里的对象不算（它们只受整行的文本预检约束）。"""
    out: list[tuple] = [()]
    for spec in wire.EVENT_SPECS[event["type"]].fields:
        value = event.get(spec.key)
        if spec.shape in ("object", "opaque") and isinstance(value, dict):
            out.append((spec.key,))
        elif spec.shape == "array" and isinstance(value, list) and value and isinstance(value[0], dict):
            out.append((spec.key, 0))
    return tuple(out)


def get_at(obj, path: tuple):
    for step in path:
        obj = obj[step]
    return obj


def has_parent(event: dict, path: tuple) -> bool:
    try:
        holder = get_at(event, path[:-1])
    except (KeyError, IndexError, TypeError):
        return False
    return isinstance(holder, dict)


# ============================================================================
# 取值与事件行的写法
# ============================================================================


@dataclass(frozen=True)
class Raw:
    """原样拼进事件行的一段 JSON 文本：解析器才认得的数字写法（1e400、9007199254740993.0、-1e-400、1.0、1e2、超长的数字字面量）与
    三个非 JSON 字面量（NaN、Infinity、-Infinity）。"""

    text: str


@dataclass(frozen=True)
class Pairs:
    """按次序写出的键值对，允许重复的键（JSON 对象里重复的键由解析器取后一个）。"""

    items: tuple[tuple[str, object], ...]


ABSENT = object()  # 删掉这个键


def nested(levels: int) -> object:
    """嵌套 levels 层数组的取值（levels 为 0 时是一个数）。"""
    value: object = 1
    for _ in range(levels):
        value = [value]
    return value


# 一段 HTML 标记：取值里带它时，报告入口页里不得出现它的原样（入口页按 HTML 转义回显取值）
MARKUP = "<b>x</b>"


# BMP 之外的一个字符：写成只含 ASCII 的 JSON 字面量时是一对代理码元的转义，占 12 个字符
WIDE_CHAR = "\U0001FAE9"


def _strings() -> list[object]:
    return ["s", "", "x" * 100_000, "中文", WIDE_CHAR, "\ud800", TOKEN_URL, MARKUP]


def _numbers() -> list[object]:
    return [0, 1, -1, 2 ** 53, 2 ** 53 + 1, -(2 ** 53), 10 ** 30, Raw("1" * 64), Raw("1" * 65),
            2.5, -0.0, Raw("9007199254740993.0"), Raw("-1e-400"), Raw("1e400"), Raw("1.0"), Raw("1e2"),
            Raw("NaN"), Raw("Infinity"), Raw("-Infinity")]


# 通用取值（每条路径都用）。嵌套的数组另按路径的深度给出（`depth_values`），使整行恰为 32 层与 33 层
VALUES: tuple[object, ...] = (ABSENT, None, *_strings(), *_numbers(), True, False, [], [1], {}, {"k": 1})

# model 里的封闭集合（事件类型、Status 的全部取值、会话的 origin 与 release）：基准取值落在其中某一个里的路径，另用那个集合的全部取值
# （`values_for`）。errorType 的类别集保持开放（ADR 0024「字段语义」节 errorType 条），它的取值对核对与归约都只是一个字符串，不在其列
EVENT_TYPES: tuple[str, ...] = tuple(t.__dataclass_fields__["type"].default for t in get_args(Event))
CLOSED_SETS: tuple[tuple[str, ...], ...] = (
    EVENT_TYPES, tuple(s.value for s in Status), get_args(get_type_hints(SessionOpened)["origin"]),
    get_args(get_type_hints(SessionClosed)["release"]))
# 产物引用的 ref 另用的取值：按 URI 解析时抛错的括号，不带桶名或对象键的 s3 引用，别的 scheme，以及取不回绝对路径的 file 引用
REF_VALUES: tuple[str, ...] = ("file://[", "s3://", "s3://bkt", "http://x", "file://host/x", "file://rel")


def depth_values(path: tuple) -> tuple[object, ...]:
    """使整行恰为 32 层与 33 层的嵌套数组：路径上的值外面套着 len(path) 层容器（事件对象，加上路径经过的每个对象与数组）。"""
    return tuple(nested(total - len(path)) for total in (wire.MAX_EVENT_NESTING, wire.MAX_EVENT_NESTING + 1))


def context_values(target_scope: str) -> tuple[object, ...]:
    """上下文取值：另一个 job 的标识、本 job 自己的标识、定义之外的 scenario 与越界的 stepIndex。"""
    return (B if target_scope == A else A, target_scope, "features/nope.feature:1", 99)


def values_for(event: dict, target_scope: str, path: tuple) -> tuple[object, ...]:
    """一条路径要试的全部取值（次序固定、不重复）。"""
    out = [*VALUES, *depth_values(path), *context_values(target_scope)]
    current = get_at(event, path) if _present(event, path) else None
    for closed in CLOSED_SETS:
        if current in closed:
            out += closed
    if path[-1] == "ref":
        out += REF_VALUES
    unique: dict[tuple[str, str], object] = {}
    for v in out:
        unique.setdefault((type(v).__name__, show(v) if isinstance(v, str) and len(v) > 60 else repr(v)), v)
    return tuple(unique.values())


def _present(event: dict, path: tuple) -> bool:
    try:
        get_at(event, path)
    except (KeyError, IndexError, TypeError):
        return False
    return True


def encode(value: object, *, ascii: bool) -> str:
    """事件（或其中的一个值）写成 JSON 文本：dict 与 Pairs 写成对象，Raw 原样拼入，其余按 json.dumps 的写法。ascii 为真时非 ASCII
    字符写成 \\u 转义。"""
    if isinstance(value, Raw):
        return value.text
    if isinstance(value, (dict, Pairs)):
        items = value.items if isinstance(value, Pairs) else value.items()
        return "{" + ", ".join(f"{json.dumps(k, ensure_ascii=ascii)}: {encode(v, ascii=ascii)}" for k, v in items) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(encode(v, ascii=ascii) for v in value) + "]"
    return json.dumps(value, ensure_ascii=ascii)


def encode_line(event: object) -> tuple[str, ...]:
    """一条事件的事件行写法：非 ASCII 字符给原样与 \\u 转义两种；孤立的代理码元不能按 UTF-8 写出，只给转义写法。"""
    escaped = encode(event, ascii=True)
    plain = encode(event, ascii=False)
    if plain == escaped or not _utf8(plain):
        return (escaped,)
    return (plain, escaped)


def _utf8(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def show(value: object) -> str:
    """失败汇总里的取值说明：长串只给开头与长度。"""
    if value is ABSENT:
        return "<删键>"
    text = value.text if isinstance(value, Raw) else repr(value)
    return text if len(text) <= 60 else f"{text[:40]}…（共 {len(text)} 个字符）"


# ============================================================================
# 用例
# ============================================================================


@dataclass(frozen=True)
class Case:
    """一个变异用例：一个 run 里各 job 的事件行，改过的那几条的位置，以及它是不是应当接受的一方（被拒即失败）。"""

    label: str
    lines: Mapping[str, tuple[str, ...]]
    changed: tuple[tuple[str, int], ...]
    expect_accept: bool = False


def base_lines(base: Base) -> dict[str, list[str]]:
    """基准的事件行：按 Nova worker 的写法（json.dumps 的缺省分隔、非 ASCII 原样）。"""
    return {sid: [encode(ev, ascii=False) for ev in evs] for sid, evs in base.events.items()}


def with_value(event: dict, path: tuple, value: object) -> dict:
    """事件的一份拷贝，路径上的值换成 value（ABSENT 即删掉这个键）。"""
    out = copy.deepcopy(event)
    holder = get_at(out, path[:-1])
    if value is ABSENT:
        holder.pop(path[-1], None)
    else:
        holder[path[-1]] = value
    return out


def mutated_lines(base: Base, mutated: Mapping[tuple[str, int], object]) -> dict[str, tuple[str, ...]]:
    """基准的事件行里换掉改过的那几条（位置 → 改过的事件），每条取第一种写法（`encode_line`）。"""
    lines = base_lines(base)
    return {sid: tuple(encode_line(mutated[(sid, k)])[0] if (sid, k) in mutated else line for k, line in enumerate(ls))
            for sid, ls in lines.items()}


def _cases_from_events(base: Base, label: str, mutated: Mapping[tuple[str, int], object], *, expect_accept: bool) -> list[Case]:
    """把改过的几条事件写成事件行，组成用例；每条改过的事件有几种写法，就各出一个用例（其余各条按基准的写法）。"""
    lines = base_lines(base)
    variants: list[dict[tuple[str, int], str]] = [{}]
    for pos, ev in mutated.items():
        variants = [{**v, pos: text} for v in variants for text in encode_line(ev)]
    out = []
    for i, v in enumerate(variants):
        case_lines = {sid: tuple(v.get((sid, k), line) for k, line in enumerate(ls)) for sid, ls in lines.items()}
        suffix = "" if len(variants) == 1 else ("（原样）" if i == 0 else "（转义）")
        out.append(Case(label + suffix, case_lines, tuple(mutated), expect_accept))
    return out


def generate_cases(base_name: str, target: str, path: tuple) -> list[Case]:
    """一个落点上一条路径的全部用例：逐值替换；可缺的键删掉与写成 null 是应当接受的一方（字段关系照样成立时）；数组字段整项替换；
    对象位置上加不认识的键、重复的键两种先后；不透明对象内部的探针；以及「同一路径在全部出现处同值」（跨 step 与跨会话的合计）。"""
    base = BASES[base_name]
    scope, idx = base.targets[target]
    event = base.events[scope][idx]
    etype = event["type"]
    cases: list[Case] = []
    if not has_parent(event, path):
        return cases
    for value in values_for(event, scope, path):
        mutated = with_value(event, path, value)
        expect = (value is ABSENT or value is None) and optional_path(etype, path) and relations_hold(mutated)
        cases += _cases_from_events(base, f"{target} {_path_text(path)} = {show(value)}", {(scope, idx): mutated},
                                    expect_accept=expect)
    spec = field_spec(etype, path)
    if spec is not None and len(path) == 1:
        cases += _structural_cases(base, target, event, spec)
        cases += _relation_cases(base, target, event, path[0])
    cases += _everywhere_cases(base, target, etype, path)
    return cases


def _relation_cases(base: Base, target: str, event: dict, key: str) -> list[Case]:
    """ADR 写明的字段关系（`DECLARED_RELATIONS`）照样成立的几种改法，都是应当接受的一方，借关系里第一个键（同进同出的一组）或决定
    另一个键的那个键的用例出：
    - 同进同出的一组整组删掉、整组写 null、两种写法混用；
    - 一个键给不给出由另一个键的取值决定时，换成另一种取值并随之给出或删掉那个键（例：已创建的会话改成结果未知的尝试、去掉 sessionId）。"""
    scope, idx = base.targets[target]
    out: list[Case] = []
    for relation in DECLARED_RELATIONS.get(event["type"], ()):
        if isinstance(relation, wire.Together) and key == relation.keys[0]:
            for mix in itertools.product((ABSENT, None), repeat=len(relation.keys)):
                mutated = copy.deepcopy(event)
                for k, v in zip(relation.keys, mix):
                    mutated = with_value(mutated, (k,), v)
                label = "、".join(f"{k} = {show(v)}" for k, v in zip(relation.keys, mix))
                out += _cases_from_events(base, f"{target} {label}", {(scope, idx): mutated}, expect_accept=True)
        elif isinstance(relation, wire.GivenWhen) and key == relation.by:
            for choice in (*relation.given_for, *relation.absent_for):
                given = event.get(relation.key) if event.get(relation.key) is not None else "arn:guard:given"
                mutated = with_value(with_value(event, (relation.by,), choice), (relation.key,),
                                     given if choice in relation.given_for else ABSENT)
                out += _cases_from_events(base, f"{target} {relation.by} = {choice!r} 且 {relation.key} 随之给出或删掉",
                                          {(scope, idx): mutated}, expect_accept=True)
    return out


def _path_text(path: tuple) -> str:
    return "".join(f"[{p}]" if isinstance(p, int) else (p if i == 0 else f".{p}") for i, p in enumerate(path))


# 不认识的键里放的取值：解析之后不生效，只受整行的文本预检与三个非 JSON 字面量约束
_UNKNOWN_VALUES: tuple[object, ...] = (Raw("1e400"), Raw("NaN"), "\ud800", Raw("1" * 65), 2 ** 53 + 1, {"deep": nested(3)})
# 重复的键里被盖掉的取值，与生效的取值（取自基准）一起写两种先后
_OVERRIDDEN_VALUES: tuple[object, ...] = (Raw("1e400"), None, "\ud800")
# 不透明对象内部的探针
_OPAQUE_PROBES: tuple[object, ...] = (Raw("1e400"), 2 ** 53 + 1, -(2 ** 53), "\ud800", Raw("1" * 64), Raw("1" * 65), Raw("-1e-400"),
                                      Raw("9007199254740993.0"), [Raw("1e400")], {"k": "\ud800"})


def _structural_cases(base: Base, target: str, event: dict, spec: wire.FieldSpec) -> list[Case]:
    """以一个顶层字段为单位的结构性用例：它的位置上加不认识的键，重复这个键，不透明对象的内部探针，数组整项替换。"""
    scope, idx = base.targets[target]
    out: list[Case] = []
    key = spec.key
    pos = (scope, idx)
    if key in event:
        good = event[key]
        for bad in _OVERRIDDEN_VALUES:
            for order, pairs in (("先坏后好", ((key, bad), (key, good))), ("先好后坏", ((key, good), (key, bad)))):
                rest = tuple((k, v) for k, v in event.items() if k != key)
                out += _cases_from_events(base, f"{target} 重复的键 {key}（{order}，{show(bad)}）", {pos: Pairs(rest + pairs)},
                                          expect_accept=False)
    # 这个字段的位置上加不认识的键：顶层（借第一个字段的用例出），对象字段与数组第 0 项的内部
    positions = [p for p in object_positions(event) if (p == () and key == wire.EVENT_SPECS[event["type"]].fields[0].key)
                 or (p and p[0] == key and spec.shape != "opaque")]
    for p in positions:
        for value in _UNKNOWN_VALUES:
            mutated = copy.deepcopy(event)
            get_at(mutated, p)["zz_unknown"] = value
            out += _cases_from_events(base, f"{target} {_path_text(p) or '顶层'} 加不认识的键 = {show(value)}", {pos: mutated},
                                      expect_accept=False)
    if spec.shape == "opaque" and isinstance(event.get(key), dict):
        for probe in _OPAQUE_PROBES:
            for where, mutated in (("值", with_value(event, (key, "probe"), probe)), ("键名", with_value(event, (key, "\ud800"), 1))):
                if where == "键名" and probe is not _OPAQUE_PROBES[0]:
                    continue
                out += _cases_from_events(base, f"{target} {key} 内部的{where}探针 = {show(probe)}", {pos: mutated},
                                          expect_accept=False)
        for levels in range(wire.MAX_EVENT_NESTING - 3, wire.MAX_EVENT_NESTING):
            mutated = with_value(event, (key, "deep"), nested(levels))
            out += _cases_from_events(base, f"{target} {key} 内部嵌套 {levels} 层数组", {pos: mutated}, expect_accept=False)
        # 违约说明同时回显键名与取值、两者都到回显上限的写法：键是 40 个 BMP 之外的字符，值是同样 40 个字符后接一个孤立的代理码元（值因此
        # 被拒，键名与截断之后的值都进说明，每个字符写成一对 \uXXXX 转义）
        wide = WIDE_CHAR * wire.ECHO_MAX_CHARS
        out += _cases_from_events(base, f"{target} {key} 内部的长键与带孤立代理码元的长值", {pos: with_value(event, (key, wide), wide + "\ud800")},
                                  expect_accept=False)
    if spec.shape == "array" and isinstance(event.get(key), list) and event[key]:
        for value in (None, "s", 1, [], {}, {"kind": "k"}, {"ref": "r"}, {"kind": "", "ref": ""}, {"kind": "k", "ref": "r"}):
            mutated = with_value(event, (key, 0), value)
            out += _cases_from_events(base, f"{target} {key}[0] 整项 = {show(value)}", {pos: mutated}, expect_accept=False)
    return out


def _everywhere_cases(base: Base, target: str, etype: str, path: tuple) -> list[Case]:
    """同一路径在这个基准里全部出现处同值：只在这个落点是这种事件的第一个落点、且基准里这种事件不止一条带这条路径时生成，跨 step 的
    成本合计与跨会话的设备计量由此覆盖。"""
    first = next(t for t, (s, i) in base.targets.items() if base.events[s][i]["type"] == etype)
    if first != target:
        return []
    where = [(sid, i) for sid, evs in base.events.items() for i, ev in enumerate(evs) if ev["type"] == etype and has_parent(ev, path)]
    if len(where) < 2:
        return []
    out: list[Case] = []
    for value in (0, 1, 2 ** 53, Raw("9007199254740993.0"), Raw("-1e-400"), 2.5, "s", "中文", None, ABSENT):
        mutated = {pos: with_value(base.events[pos[0]][pos[1]], path, value) for pos in where}
        out += _cases_from_events(base, f"{etype} {_path_text(path)} 全部出现处 = {show(value)}", mutated, expect_accept=False)
    return out


def whole_line_cases() -> list[Case]:
    """整行用例：把主基准里 A 的 scope_started 换成各种整行。JSON 允许的两侧空白（空格、制表符、行尾的回车）与不认识的键里只受整行
    约束的内容（使整行恰为 32 层的嵌套、转义写出的孤立代理码元）是应当接受的一方；其余（不是对象、不认识的 type、不是 JSON、超过 32 层、
    超过 64 个字符的数字、三个非 JSON 字面量、JSON 不允许的 U+00A0）只看被拒时的违约。"""
    base = BASES["main"]
    scope, idx = base.targets["A.scope_started"]
    good = encode(base.events[scope][idx], ascii=False)

    def unknown(value: object) -> str:
        return encode(Pairs((("type", "scope_started"), ("scopeId", A), ("zz", value))), ascii=True)

    accepted = [" " + good, "  " + good + "\r", "\t" + good + " ", unknown(nested(wire.MAX_EVENT_NESTING - 1)), unknown("\ud800")]
    other = [
        "", "   ", "\t", "null", "[]", '"s"', "1", "true", "{}", '{"type": null}', '{"type": 1}', '{"type": "nope"}',
        '{"type": "scope_done"', "not json", good + " trailing", "\u00a0" + good, "[" * 33 + "]" * 33,
        unknown(nested(wire.MAX_EVENT_NESTING)), unknown(Raw("1" * 65)), unknown(Raw("NaN")), unknown(Raw("-Infinity")),
    ]
    lines = base_lines(base)
    out = []
    for texts, expect in ((accepted, True), (other, False)):
        for text in texts:
            case_lines = {sid: tuple(text if (sid, k) == (scope, idx) else line for k, line in enumerate(ls)) for sid, ls in lines.items()}
            out.append(Case(f"A.scope_started 整行 = {show(text)}", case_lines, ((scope, idx),), expect))
    return out


# ============================================================================
# 应当接受的样例
# ============================================================================


def accept_samples() -> list[Case]:
    """ADR 0024「事件的读法」条第 1 项的验收样例与几项边界：都应当接受，被拒即失败。每项一个用例，在主基准上改一条事件。"""
    base = BASES["main"]
    targets = base.targets
    ev = {name: base.events[s][i] for name, (s, i) in targets.items()}
    sid_255 = "a" * 252 + "é" + "a"  # 252 个单字节、一个两字节字符与一个单字节：恰为 255 字节
    samples: list[tuple[str, str, object]] = [
        ("数字段上的 9007199254740993.0（解码之后等于 2 的 53 次方）", "A.step_done.voted",
         with_value(ev["A.step_done.voted"], ("cost", "time_worked_s"), Raw("9007199254740993.0"))),
        ("数字段上的 -1e-400（解码之后是负零，按零算）", "A.session_closed.created",
         with_value(ev["A.session_closed.created"], ("observedS",), Raw("-1e-400"))),
        ("整数字段上的 2 的 53 次方", "A.step_done.voted", with_value(ev["A.step_done.voted"], ("cost", "tokens"), 2 ** 53)),
        ("票数总数为 2 的 53 次方", "A.step_done.voted", with_value(ev["A.step_done.voted"], ("votes", "total"), 2 ** 53)),
        ("先写 1e400、被后一个合法的同名键盖掉", "A.step_done.voted",
         _replace_key(ev["A.step_done.voted"], "cost", Pairs((("tokens", Raw("1e400")), ("tokens", 5))))),
        ("恰为 255 字节的 sessionId（四处）", "A.scope_started", with_value(ev["A.scope_started"], ("sessionId",), sid_255)),
        ("顶层不认识的键的值是 1e400", "A.scope_done", with_value(ev["A.scope_done"], ("zz_unknown",), Raw("1e400"))),
        ("device 里嵌 30 层数组，连事件与 device 两层对象恰为 32 层", "A.session_opened.created",
         with_value(ev["A.session_opened.created"], ("device", "layers"), nested(30))),
        ("cost 里不认识的子键写 1e400", "A.step_done.voted", with_value(ev["A.step_done.voted"], ("cost", "zz"), Raw("1e400"))),
        ("产物引用的路径里有空格、?、#、%41 与中文", "A.scenario_done",
         with_value(ev["A.scenario_done"], ("reportRefs", 0, "ref"), f"file://{OUTSIDE}/报 告?q=1#frag%41.html")),
        ("s3 引用的键里有 # 与 ?", "A.scope_done",
         with_value(ev["A.scope_done"], ("reportRefs", 0, "ref"), "s3://gherkai-artifacts/runs/build#4?x/summary.json")),
    ]
    out: list[Case] = []
    for label, target, mutated in samples:
        pos = targets[target]
        muts = {pos: mutated}
        if target == "A.scope_started":  # 255 字节的 sessionId 在 session_opened、session_closed、scope_done 上同样核
            muts = {p: with_value(base.events[p[0]][p[1]], ("sessionId",), sid_255)
                    for p in [(A, i) for i, e in enumerate(base.events[A]) if "sessionId" in e]}
        out += _cases_from_events(base, label, muts, expect_accept=True)
    return out


def _replace_key(event: dict, key: str, value: object) -> Pairs:
    return Pairs(tuple((k, value if k == key else v) for k, v in event.items()))


# 官方 worker 的样本夹具（core/tests/fixtures/official_worker_events.json，每条是原始行文本加出处 emit 点）
_FIXTURE_PATH = Path(__file__).resolve().parents[2] / "core" / "tests" / "fixtures" / "official_worker_events.json"


def official_sequences() -> list[tuple[str, Job, tuple[str, ...]]]:
    """夹具里的每个 sequence：(名字, 由夹具的 job 描述组装的 Job, 原始行文本)。设备目标的 job 带一份设备请求、应用目标带应用条目，
    使它过得了运行定义的校验；scenario 的 step 数照夹具。"""
    doc = json.loads(_FIXTURE_PATH.read_text(encoding="utf-8"))
    out = []
    for seq in doc["sequences"]:
        spec = seq["job"]
        target_spec = spec["target"]
        app = None
        if target_spec["uiKind"] == "app":
            from gherkai_core.model import AppRef
            app = AppRef(alias="shop", app_id="com.example.shop", bucket="gherkai-apps", key="shop.apk", sha256="0" * 64)
        target = Target(device=target_spec["device"], ui_kind=target_spec["uiKind"], app=app)
        request = None if target.is_desktop else DeviceFarmRequest(
            project_arn="arn:aws:devicefarm:us-west-2:123456789012:project:p", os_version="15", billing_method="METERED")
        scenarios = tuple(Scenario(id=sc["id"], name=sc["id"], steps=tuple(Step(i, "Given" if i == 0 else "Then", f"step {i}")
                                                                           for i in range(sc["steps"])))
                          for sc in spec["scenarios"])
        job = Job(scope_id=spec["scope_id"], scope_name=spec["scope_id"], engine=spec["engine"], scenarios=scenarios, timeout_s=600.0,
                  target=target, device_request=request)
        out.append((seq["name"], job, tuple(entry["line"] for entry in seq["lines"])))
    return out


# ============================================================================
# 接受方向：按字段表生成合法取值的组合
# ============================================================================
# 解析只核每个字段各自的类型与取值范围，另核 ADR 写明的两处字段关系（`DECLARED_RELATIONS`）；worker 的陈述是否自洽不核（ADR 0024
# 「事件的读法」条）。所以每种事件取各字段合法取值的整个笛卡儿积：违反那两处关系的组合被拒、句子是那两处关系的句子，其余组合全部接受。

# 不是封闭集合的字段，按取值函数各给一个代表取值；字段表里出现了这里没有的取值函数，生成组合时即失败并点名。会话标识取一个短的写法，
# 违约句里回显它时不截断。票数的总数取 3，赞成数取 3 与 1（`EXTRA_VALUES`）：过半与不过半各一种，读端按多数票重算判定时这一组查得出
REPRESENTATIVE: Mapping[object, object] = {
    wire._nonempty_text: "s",
    wire._text: "t",
    wire._message: "m",
    wire._session_id: "arn:guard:session",
    wire._nonneg_int: 3,
    wire._vote_total: 3,
    wire._nonneg_number: 1.5,
}
# 个别字段在代表取值之外另取的合法取值，按键名给：赞成数另取不过半的 1（总数为 3）
EXTRA_VALUES: Mapping[str, tuple[object, ...]] = {"yes": (1,)}
# errorType 的类别集保持开放（ADR 0024「字段语义」节 errorType 条）：已知的各类别（model 的 ErrorType）都取，再加一个未知的类别。
# 取值在这里声明、按键名用于每种事件的 errorType，不看字段表里它的取值函数：字段表把它收紧成封闭集合时，预期不随之收缩
UNKNOWN_CATEGORY = "brand_new_category"
ERROR_TYPE_VALUES: tuple[str, ...] = (*get_args(ErrorType), UNKNOWN_CATEGORY)
# 不透明对象（device、providerMinutes）的代表取值：键与类型不核，放一个字符串、一个数与一层嵌套
OPAQUE_REPRESENTATIVE: Mapping[str, object] = {"name": "v", "count": 1, "items": [0.5, {"flag": True, "none": None}]}


def legal_values(spec: wire.FieldSpec) -> tuple[object, ...]:
    """一个字段的合法取值，分这几类：可缺的给出缺省的两种写法（删键 `ABSENT` 与 null）；errorType 给出 `ERROR_TYPE_VALUES`（判断排在
    封闭集合之前，不看它的取值函数）；封闭集合给出每个取值；其余给出一个代表取值（`EXTRA_VALUES` 里点名的键另加几个）。对象由子表
    各子键的取值组合而成，数组给出空数组与只有一项的各种写法（那一项同样由子表组合而成），不透明对象给出一个代表取值。"""
    out: list[object] = [] if spec.required else [ABSENT, None]
    if spec.shape == "object":
        out += _combinations(spec.fields)
    elif spec.shape == "array":
        out += [[], *([item] for item in _combinations(spec.fields))]
    elif spec.shape == "opaque":
        out.append(copy.deepcopy(dict(OPAQUE_REPRESENTATIVE)))
    elif spec.key == "errorType":
        out += ERROR_TYPE_VALUES
    elif isinstance(spec.read, wire.OneOf):
        out += spec.read.choices
    elif spec.read in REPRESENTATIVE:
        out += [REPRESENTATIVE[spec.read], *EXTRA_VALUES.get(spec.key, ())]
    else:
        raise AssertionError(f"字段 {spec.key} 的取值函数 {spec.read!r} 没有代表取值，请补进 REPRESENTATIVE")
    return tuple(out)


def _combinations(fields: tuple[wire.FieldSpec, ...]) -> list[dict]:
    """各字段合法取值的笛卡儿积，每一种写成一个对象（取 `ABSENT` 的键不写）。"""
    keys = [f.key for f in fields]
    return [{k: v for k, v in zip(keys, combo) if v is not ABSENT}
            for combo in itertools.product(*(legal_values(f) for f in fields))]


@dataclass(frozen=True)
class Combination:
    """接受方向的一个组合：一条事件，与解析应当给出的结论（接受时为 None，被拒时是那一句）。"""

    event: dict
    rejection: str | None


def legal_combinations(etype: str) -> list[Combination]:
    """这种事件各字段合法取值的整个笛卡儿积（子表的组合在内），每个组合注明它是否违反 ADR 写明的字段关系。"""
    return [Combination(event, relation_violation(etype, event))
            for event in ({"type": etype, **combo} for combo in _combinations(wire.EVENT_SPECS[etype].fields))]


# ============================================================================
# 解析
# ============================================================================


@dataclass(frozen=True)
class Parsed:
    """一个用例里改过的那几条事件行的解析结果：都接受时是各条的事件，任一条被拒时是那一条的违约。"""

    events: tuple[Event, ...] | None
    rejection: Exception | None

    @property
    def key(self) -> str:
        """去重用：解析结果相同的被接受用例，走流水线的结果也相同。"""
        return repr(self.events)


def parse_changed(case: Case) -> Parsed:
    events = []
    for sid, i in case.changed:
        try:
            events.append(wire.event_from_line(case.lines[sid][i]))
        except Exception as e:  # 被拒的类型由用例核：这里把任何异常都交出
            return Parsed(None, e)
    return Parsed(tuple(events), None)


# 违约说明的长度上界：固定的部分（事件类型、字段位置、规则）不超过 200 个字符，至多回显两个取值（字段位置里的键名与收到的值），每个
# 至多 40 个码点；回显写成只含 ASCII 的 JSON 字符串字面量，一个码点至多占 12 个字符（BMP 之外的字符写成一对代理码元的 \uXXXX 转义，
# 孤立的代理码元与别的非 ASCII 字符占 6 个），加两侧引号与「（共 N 个字符）」
ESCAPED_CHARS_PER_CODE_POINT = len(json.dumps(WIDE_CHAR, ensure_ascii=True)) - 2
MESSAGE_MAX_CHARS = 200 + 2 * (ESCAPED_CHARS_PER_CODE_POINT * wire.ECHO_MAX_CHARS + 2 + 20)


def rejection_problems(exc: Exception) -> list[str]:
    """被拒的用例只核三样：是违约类型；说明能按 UTF-8 编码、长度有上界；说明里不出现令牌原文。不核措辞（解析的单测核）。"""
    if not isinstance(exc, EventProtocolViolation):
        return [f"被拒的类型是 {type(exc).__name__}（{str(exc)[:120]}），不是协议违约"]
    text = str(exc)
    problems = []
    if not _utf8(text):
        problems.append("违约说明不能按 UTF-8 编码")
    if len(text) > MESSAGE_MAX_CHARS:
        problems.append(f"违约说明有 {len(text)} 个字符，超过上界 {MESSAGE_MAX_CHARS}")
    if TOKEN_MARK in text:
        problems.append("违约说明里出现了令牌原文")
    return problems


# ============================================================================
# 机读输出
# ============================================================================


def _no_constant(name: str):
    raise ValueError(f"机读输出里有非标准的字面量 {name}")


def strict_json(data: str | bytes) -> object:
    """机读输出按 UTF-8 编码（字节按 UTF-8 严格解码），再严格解析：NaN、Infinity 一类非标准的字面量即抛错。"""
    text = data.decode("utf-8") if isinstance(data, bytes) else data
    text.encode("utf-8")
    return json.loads(text, parse_constant=_no_constant)


# ---- 三种执行方式之间的比较 ----
# 比的是 JSON 的值连同类型：两边写成规范的 JSON 文本再比（`canonical`），true 与 1、1 与 1.0 不相等，对象里键的先后不算差别。在这个
# 装置里取值的来源各路不同的量列在下面两张表里，比较之前换成只保留「有这个键」与 JSON 类型的占位（`masked`），键不删；只有某几种执行
# 方式才有的量（`Volatile.only`）另核有没有，有它的几种之间按值比；表之外的差别全部报出。来源相同的量不进表、按值比：run 标识由驱动给三路同一个；run 的起止时刻、期限与各 job 的认领时刻取自各执行方式自己的时钟，
# 三个驱动注入的是同一个固定时钟（`_clock`、`T0`），所以三路逐字相同，一路的取值或写法出错（例如时区的写法不同）即报出。表按字段路径
# 给出，不按键名在任意层匹配：不透明对象（会话的 device、provider_minutes）由 worker 原样上报，里面的键与取值全部参与比较，与时刻同名
# 的键（如 device 里的 created_at）也比。文档里出现了不在表里而各路取值不同的量，比较即报不同：确是来源各路不同的，按它的路径补进表里
# 并写明为什么。


@dataclass(frozen=True)
class Volatile:
    """在这个装置里各路不同的一项：字段路径（"*" 是数组的每一项或对象的每一个值）与它为什么各路不同。不带 `only` 的项取值的来源各路
    不同，换成只记 JSON 类型的占位；带 `only` 的项是有没有随执行方式不同：只有这几种执行方式有这个键，其余执行方式的文档里不得有它，
    有它的几种执行方式之间来源相同、按值比，不换成占位。"""

    path: tuple[str, ...]
    why: str
    only: frozenset[str] | None = None


_DURATION_WHY = ("时长按各执行方式的测量口径取值，不在比较之列（ADR 0024「时长的两种测量口径与整秒精度边界」条）：前台取调度的单调时钟"
                 "在事件到达时的读数，本机后台取事件库里记下的到达时刻，云端取事件项的 expires_at 减 TTL")
DETAIL_VOLATILE: tuple[Volatile, ...] = (
    Volatile(("duration_ms",), _DURATION_WHY),
    Volatile(("scenarios", "*", "duration_ms"), _DURATION_WHY),
    Volatile(("scenarios", "*", "steps", "*", "duration_ms"), _DURATION_WHY),
)
DOC_VOLATILE: Mapping[str, tuple[Volatile, ...]] = {
    "status --json": (
        Volatile(("high_water_mark",), "事件水位是投影读到的最大序号，只有从事件存储投影的本机后台与云端有，前台不经投影；两路写进事件存储"
                                       "的序号相同，水位按值比", only=frozenset({"本机后台", "云端"})),
        Volatile(("artifacts", "*"), "产物落点是各后端自己的存放位置：本机两路的 run 目录在各自的根目录之下，云端是表与桶的地址"),
        Volatile(("jobs", "*", "result_id"), "明细标识在每次保存之前随机生成（`named_details.new_result_id`），"
                                             "它是不是运行态点名的那一份、属不属于这个 job，另由 `ownership_problems` 在每一路各自核"),
    ),
    "explain --json": (Volatile(("scopes", "*", "scenarios", "*", "steps", "*", "duration_ms"), _DURATION_WHY),),
}


def canonical(value: object) -> str:
    """比较用的规范写法：键按字典序排好的 JSON 文本。布尔、整数与浮点写出来各不相同（true、1、1.0），比较因此连同 JSON 的类型一起比。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def json_kind(value: object) -> str:
    """一个 JSON 值的类型，整数与浮点分开（与 `canonical` 的比法一致）。"""
    if value is None:
        return "null"
    for kind, name in ((bool, "布尔"), (int, "整数"), (float, "浮点"), (str, "字符串"), (list, "数组"), (dict, "对象")):
        if isinstance(value, kind):
            return name
    raise TypeError(f"不是 JSON 的值：{type(value).__name__}")


def masked(doc: object, entries: Sequence[Volatile], mode: str) -> tuple[object, list[str], list[str]]:
    """文档的一份拷贝，entries 各位置上已有的值换成只记 JSON 类型的占位，键不删；另给出两组问题：按 `only` 核出的（不该有这个键的
    执行方式有它，或该有的没有），与沿路径往下走时形态不合的位置（`_locations`，那一支不换占位，原样留在拷贝里参与比较）。带 `only`
    的项有没有随执行方式不同，从拷贝里拿掉，它的取值只在 `only` 的几种执行方式之间按值比（见 `_only_values`）。"""
    out = copy.deepcopy(doc)
    problems: list[str] = []
    shape: list[str] = []
    for entry in entries:
        for holder, key in _locations(out, entry.path, shape):
            present = key in holder
            if entry.only is not None:
                if present != (mode in entry.only):
                    problems.append(f"{_path_text(entry.path)} {'不该出现' if present else '缺失'}"
                                    f"（只有{'、'.join(sorted(entry.only))}有它：{entry.why}）")
                holder.pop(key, None)
            elif present:
                holder[key] = f"<{json_kind(holder[key])}>"
    return out, problems, list(dict.fromkeys(shape))


def _only_values(doc: object, entry: Volatile) -> list[list]:
    """带 `only` 的一项在文档里各位置上的 [有没有这个键, 取值]（没有这个键的取值记为 null），按次序排成一列，按值比。形态不合的位置
    由 `masked` 报，这里不另报。"""
    return [[key in holder, holder.get(key)] for holder, key in _locations(doc, entry.path, [])]


def _locations(node: object, path: tuple[str, ...], shape: list[str], at: tuple = ()) -> Iterator[tuple[dict, str]]:
    """路径的最后一个键所在的各个对象，与那个键（键本身可以不在对象里）；"*" 展开成数组的每一项或对象的每一个值。路径末尾的 "*" 只
    用于对象（它的每一个键）。沿路径往下走时遇到的值不是这一步要的容器（键要对象，中间的 "*" 要数组或对象，末尾的 "*" 要对象）时，
    把那个位置（`at` 是从文档顶层走到这里的键与下标）与它实际的 JSON 类型记进 shape，那一支不再往下走、不抛错；键不在对象里不算。"""
    head, rest = path[0], path[1:]
    if head == "*" and not rest:
        if isinstance(node, dict):
            yield from ((node, key) for key in list(node))
        else:
            shape.append(_shape_problem(at, node, "对象"))
    elif head == "*":
        if isinstance(node, (list, dict)):
            for k, item in list(enumerate(node) if isinstance(node, list) else node.items()):
                yield from _locations(item, rest, shape, (*at, k))
        else:
            shape.append(_shape_problem(at, node, "数组或对象"))
    elif isinstance(node, dict):
        if not rest:
            yield node, head
        elif head in node:
            yield from _locations(node[head], rest, shape, (*at, head))
    else:
        shape.append(_shape_problem(at, node, "对象"))


def _shape_problem(at: tuple, value: object, want: str) -> str:
    return f"{_path_text(at) or '整份'} 是{json_kind(value)}，应为{want}"


def first_difference(a: object, b: object, path: str = "") -> str | None:
    """两个 JSON 值第一处不同的位置与两边的写法；相同时为 None。只给出差别的说明，相等与否以 `canonical` 为准。"""
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(set(a) | set(b)):
            where = f"{path}.{key}" if path else key
            if key not in a or key not in b:
                left = "没有这个键" if key not in a else canonical(a[key])[:120]
                right = "没有这个键" if key not in b else canonical(b[key])[:120]
                return f"{where}：{left} 与 {right}"
            found = first_difference(a[key], b[key], where)
            if found:
                return found
        return None
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return next((d for i, (x, y) in enumerate(zip(a, b)) if (d := first_difference(x, y, f"{path}[{i}]"))), None)
    return None if canonical(a) == canonical(b) else f"{path or '整份'}：{canonical(a)[:120]} 与 {canonical(b)[:120]}"


def _differences(head: str, values: Mapping[str, object]) -> list[str]:
    """几种执行方式的同一个量：规范写法都相同时没有问题；不同时给一句，写明与第一种执行方式第一处不同的位置。"""
    names = list(values)
    if len({canonical(v) for v in values.values()}) <= 1:
        return []
    first = names[0]
    parts = [f"{first}与{name}在 {first_difference(values[first], values[name])}" for name in names[1:]
             if canonical(values[name]) != canonical(values[first])]
    return [f"{head}：" + "；".join(parts)]


def terminal_view(state: RunState) -> dict:
    """三种执行方式比的终态：每个 job 的 (status, session_id) 与说明，run 级的 (status, message)。执行中的写只比 jobs 一项。"""
    jobs = sorted(state.jobs.items())
    return {"run": (state.status.value, state.message),
            "jobs": {sid: (js.status.value, js.session_id) for sid, js in jobs},
            "job_messages": {sid: js.message for sid, js in jobs}}


# ============================================================================
# 引擎替身：逐行走前台读端的同一个处理函数
# ============================================================================


class _LineHandle:
    """LineEngine 的句柄：事件行读完即以 0 退出；被停下时同样按以 0 退出记（被接受的用例里调度循环不会停它）。"""

    def __init__(self) -> None:
        self.exited: int | None = None

    def stop(self, grace_period_s: float) -> None:
        if self.exited is None:
            self.exited = 0

    def returncode(self) -> int | None:
        return self.exited

    def wait(self, timeout: float | None = None) -> int:
        return 0 if self.exited is None else self.exited


class LineEngine:
    """按 job 给出预设事件行的引擎替身：run_scope(job, raw_sink=None) 与 SubprocessEngine 的形状相同，能被真实的 EventRecordingEngine
    包起来。每一行按「解析、落库、交出」的次序处理，经的是子进程读端的同一个函数（`subprocess_engine.line_to_event`），行尾补上传输
    的换行符再按 UTF-8 编码成字节交给它。"""

    def __init__(self, lines: Mapping[str, Sequence[str]]) -> None:
        self._lines = {sid: tuple(ls) for sid, ls in lines.items()}

    def run_scope(self, job: Job, raw_sink=None) -> tuple[_LineHandle, Iterator[Event]]:
        handle = _LineHandle()
        return handle, self._events(job, raw_sink, handle)

    def _events(self, job: Job, raw_sink, handle: _LineHandle) -> Iterator[Event]:
        for line in self._lines.get(job.scope_id, ()):
            yield line_to_event((line + "\n").encode("utf-8"), raw_sink, scope_id=job.scope_id)
        handle.exited = 0


# ============================================================================
# 三种执行方式
# ============================================================================


@dataclass
class Outcome:
    """一种执行方式执行完一个用例之后要比较与核对的各项。"""

    state: RunState
    details: dict[str, dict]  # scope_id → 按运行态点名、从判定存储读回的明细（原样；比较时按 DETAIL_VOLATILE 换成占位）
    stored: list[bytes]  # 存下的判定明细与 manifest 的原始字节
    records: list[EventRecord]  # 这种执行方式的事件存储读回的全部记录
    docs: dict[str, object] = field(default_factory=dict)  # 机读输出：名字 → 严格解析之后的文档（原样）
    report_index: object = None
    in_flight: list[tuple[str, int, RunState, dict]] = field(default_factory=list)  # 前台执行中的写（见 run_foreground）
    html: list[str] = field(default_factory=list)
    # 判定存储里存下的每一份明细：标识（取自存放它的文件名或对象键）→ 按这个标识读回的那一份的 scope_id（读不回时为 None）
    stored_details: dict[str, str | None] = field(default_factory=dict)


def _details(run_id: str, state: RunState, result_store) -> dict[str, dict]:
    details = load_named_details(run_id, state.jobs.values(), result_store)
    return {sid: job_result_to_dict(jr) for sid, jr in details.items()}


def _record_stored_detail(outcome: Outcome, run_id: str, name: str, data: bytes, result_store) -> None:
    """记下存下的一份明细：原始字节，与标识（存放的文件名或对象键的末段去掉 .json，再按存放时的转写还原）→ 读回的那一份的 scope_id。"""
    outcome.stored.append(data)
    result_id = unquote(name.removesuffix(".json"))
    detail = result_store.load_job_result(run_id, result_id)
    outcome.stored_details[result_id] = None if detail is None else detail.scope_id


def _main(argv: list[str]) -> tuple[int, str]:
    """进程内调 CLI 的 main，取 stdout。stderr 的提示行不核。"""
    import gherkai_cli.__main__ as cli_main

    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        rc = cli_main.main(argv)
    return rc, out.getvalue()


def _cli_docs(location: Sequence[str], run_id: str, outcome: Outcome) -> None:
    """三种执行方式都调 CLI 的 status --json 与 explain --json（location 是定位到这个后端的参数；status 的退出码按 run 的状态给，通过
    为 0、其余终态为 1；explain 为 0），再把 explain 的文档按 `explain --all --full` 渲染成文本（与 CLI 文本形态同一个渲染函数）。"""
    status_rc = 0 if outcome.state.status is Status.PASSED else 1
    for name, argv, want in (("status --json", ["status", run_id, "--json"], status_rc),
                             ("explain --json", ["explain", run_id, "--json"], 0)):
        rc, text = _main([*argv, *location])
        if rc != want:
            raise AssertionError(f"{name} 以退出码 {rc} 结束（应为 {want}）")
        outcome.docs[name] = strict_json(text)
    render.render_explain_text(outcome.docs["explain --json"], expand_passed=True, full=True).encode("utf-8")


def _local_outputs(root: Path, run_id: str, outcome: Outcome, result_store) -> None:
    run_dir = root / run_id
    for path in sorted((run_dir / "jobs").glob("*.json")):
        _record_stored_detail(outcome, run_id, path.name, path.read_bytes(), result_store)
    manifest = (run_dir / "manifest.json").read_bytes()
    outcome.stored.append(manifest)
    outcome.report_index = strict_json(manifest)["report_index"]
    outcome.html.append((run_dir / "index.html").read_text(encoding="utf-8"))


def _explain_recovered(meta: RunMeta, records: list[EventRecord], state: RunState) -> None:
    """在同一份记录上补调事件流补取与 explain 的渲染：被接受的 run 里每个 job 都有明细，CLI 的 explain 走不到补取这一支。每个 job
    当作没有判定明细、会话记录取自事件流。每个 job 交出这个 scope 的全部记录（事件、退出记录与截断记录），与 CLI 的补取
    （`_explain_recover`）交给 `recover_from_events` 的相同。"""
    results, recovered = [], {}
    for job in meta.jobs:
        mine = [r for r in records if r.scope_id == job.scope_id]
        rec = recover_from_events(job, mine, recorded=set())
        recovered[job.scope_id] = rec
        results.append(JobResult(job=job, status=state.jobs[job.scope_id].status, sessions=list(rec.sessions)))
    doc = render.explain_to_dict(run_id=meta.run_id, status=state.status.value, results=results, recovered=recovered,
                                 session_sources={job.scope_id: "events" for job in meta.jobs},
                                 evidence_reader=lambda refs: (None, "unreadable"))
    strict_json(json.dumps(doc, ensure_ascii=False))
    render.render_explain_text(doc, expand_passed=True, full=True).encode("utf-8")


class _CountingRunStore:
    """记下执行中的写（`update_job_state`）的次数，其余原样转发：前台每次执行中的写之后给运行态拍一张快照。"""

    def __init__(self, inner) -> None:
        self._inner = inner
        self.writes = 0

    def update_job_state(self, run_id: str, job_state: JobState) -> bool:
        self.writes += 1
        return self._inner.update_job_state(run_id, job_state)

    def __getattr__(self, name: str):
        return getattr(self._inner, name)


def run_foreground(root: Path, run_id: str, lines: Mapping[str, Sequence[str]], *, jobs: Sequence[Job] = JOBS,
                   lock_holder) -> Outcome:
    """前台：组合根的本机三层存储加落库服务，引擎是包了真实事件记录器的 LineEngine，调度循环取并发 1、不起读线程（执行中的写与
    事件的位置一一对应）。收尾之后核报告已生成，再走文本汇总、`run --json` 与 CLI 的 status、explain。

    执行中的写：包一层落库服务的 on_event，调过真实的之后，若这条事件引起了执行中的写，记下 (job, 这条事件在 job 里的下标, 写之前
    的运行态, 写之后各 job 的 (status, session_id))。"""
    meta = run_meta(run_id, jobs)
    run_store, result_store, report_store, make_artifacts = compose.build_local_stores(report_dir=root, lock_holder=lock_holder)
    counting = _CountingRunStore(run_store)
    persistence = RunPersistence(run_id, counting, result_store, report_store, clock=_clock)
    persistence.begin(meta, started_at=instant_to_iso(T0))
    event_log = SqliteEventLog(compose.events_db_path(root, run_id))
    engine = EventRecordingEngine(LineEngine(lines), event_log)
    outcome_in_flight: list[tuple[str, int, RunState, dict]] = []
    positions: dict[str, int] = {}
    progress: list[str] = []

    def on_event(job: Job, event: Event) -> None:
        index = positions.get(job.scope_id, -1) + 1
        positions[job.scope_id] = index
        before_writes = counting.writes
        before = run_store.load_run_state(run_id)
        persistence.on_event(job, event)
        if counting.writes > before_writes:
            after = run_store.load_run_state(run_id)
            outcome_in_flight.append((job.scope_id, index, before, terminal_view(after)["jobs"]))

    execution = schedule(meta, lambda _name: engine, lambda job, ev: progress.append(render.progress_line(job, ev)),
                         ScheduleOpts(max_concurrency=1, heartbeat_interval_s=0.0, wall_clock=_clock, record=persistence),
                         on_job_complete=persistence.on_job_complete, on_event=on_event)
    finalized = persistence.finalize(execution)
    if finalized.report_index is None:
        raise AssertionError("前台收尾时报告没有生成（报告生成的异常被隔离了）")
    for line in progress:
        line.encode("utf-8")
    render.render_text(finalized.result).encode("utf-8")
    run_json = json.dumps(render.run_json_doc(finalized.result, artifacts=make_artifacts(run_id, finalized.report_index)),
                          ensure_ascii=False, indent=2)
    state = run_store.load_run_state(run_id)
    outcome = Outcome(state=state, details=_details(run_id, state, result_store), stored=[], records=event_log.records(),
                      in_flight=outcome_in_flight)
    outcome.docs["run --json"] = strict_json(run_json)
    _local_outputs(root, run_id, outcome, result_store)
    _cli_docs(["--report-dir", str(root)], run_id, outcome)
    _explain_recovered(meta, outcome.records, state)
    return outcome


class _NoLauncher:
    """后台推进的启动器替身：认领之后不起 worker，事件由测试写进事件存储。"""

    def launch(self, job: Job, *, cutoff_at: datetime) -> None:
        pass


def _tick(run_id: str, meta: RunMeta, event_log, run_store, result_store, *, want: reconcile.TickOutcome) -> None:
    """推进一轮，并发上限取 job 数：第一轮认领全部 job（CONTINUE），事件与退出记录写进之后的第二轮终结全部 job（COMMITTED）。"""
    out = reconcile.tick(run_id, meta, event_log, run_store, _NoLauncher(), len(meta.jobs), clock=_clock, result_store=result_store)
    if out.outcome is not want:
        raise AssertionError(f"推进的结果是 {out.outcome}，应为 {want}")


def run_local_detached(root: Path, run_id: str, lines: Mapping[str, Sequence[str]], *, jobs: Sequence[Job] = JOBS,
                       lock_holder) -> Outcome:
    """本机后台：建 run 之后推进一轮（认领），把原始行写进事件库并写退出码 0 的退出记录，再推进到 run 结束；报告用会抛出异常的那一个
    入口生成（推进器宿主用的入口隔离报告的异常）。之后走 CLI 的 status、explain。"""
    meta = run_meta(run_id, jobs)
    run_store, result_store, report_store, _make_artifacts = compose.build_local_stores(report_dir=root, detached=True,
                                                                                       lock_holder=lock_holder)
    run_store.create_run(meta, initial_run_state(meta, started_at=instant_to_iso(T0)))
    event_log = SqliteEventLog(compose.events_db_path(root, run_id))
    _tick(run_id, meta, event_log, run_store, result_store, want=reconcile.TickOutcome.CONTINUE)
    for job in meta.jobs:
        for seq, line in enumerate(lines.get(job.scope_id, ()), start=1):
            event_log.append_event(job.scope_id, seq, line, 1000.0 + seq)
        event_log.record_exit(job.scope_id, 0)
    _tick(run_id, meta, event_log, run_store, result_store, want=reconcile.TickOutcome.COMMITTED)
    reconcile.generate_report_from_record(run_id, meta, run_store, result_store, report_store, created_at=instant_to_iso(T0))
    state = run_store.load_run_state(run_id)
    outcome = Outcome(state=state, details=_details(run_id, state, result_store), stored=[], records=event_log.records())
    _local_outputs(root, run_id, outcome, result_store)
    _cli_docs(["--report-dir", str(root)], run_id, outcome)
    _explain_recovered(meta, outcome.records, state)
    return outcome


@dataclass
class Cloud:
    """moto 上的 runs 表与 events 表（`test_event_field_mutations.py` 的模块级夹具建一次）与 S3 句柄。产物桶每个 run 另建一个：桶里只有
    这个 run 的对象，按前缀列出判定明细时不随用例数变慢。events 表有两种句柄：Table 资源只用来写种子数据，读写退出记录的
    `DdbEventLog` 用低层 client，与生产的装配相同。"""

    runs_table: object
    events_table: object
    events_client: object
    s3: object


# 云端的报告前缀（产物桶里判定明细与报告所在的前缀），建 run 与 CLI 的 --report-dir 用同一个；region 同样两处共用
CLOUD_REPORT_PREFIX = "reports"
CLOUD_REGION = "us-east-1"


def run_cloud(cloud: Cloud, run_id: str, lines: Mapping[str, Sequence[str]], *, jobs: Sequence[Job] = JOBS) -> Outcome:
    """云端：DynamoDB 运行存储加 S3 判定存储（`compose.build_cloud_stores`，注入模块级的表与 S3 句柄），事件按 worker 的写法（pk、seq、
    body、expires_at 四项）写进 events 表，退出记录经 DdbEventLog 写；推进两轮到 run 结束，再从记录生成 S3 报告，之后走 CLI 的云端
    status 与 explain。

    资源名只由前缀推出（`compose.resolve_cloud_target`）：每个 run 用前缀 `<run 标识>-`，产物桶因此每个 run 一个（桶里只有这个 run 的
    对象，按前缀列出判定明细时不随用例数变慢）；推出的两张表名在 CLI 建句柄的那一步换成模块级的那两张（`_cloud_cli_hooks`）。"""
    from gherkai_core.adapters.event_log.ddb import EVENTS_TTL_S, DdbEventLog
    from gherkai_core.adapters.fargate_engine import BODY_ATTR, EXPIRES_AT_ATTR, PK_ATTR, SK_ATTR, events_pk

    meta = run_meta(run_id, jobs)
    target = compose.resolve_cloud_target(prefix=f"{run_id}-", region=CLOUD_REGION)
    cloud.s3.create_bucket(Bucket=target.bucket)
    run_store, result_store, report_store = compose.build_cloud_stores(
        table=target.runs_table, bucket=target.bucket, prefix=CLOUD_REPORT_PREFIX, region=CLOUD_REGION, detached=True,
        ddb_table=cloud.runs_table, s3=cloud.s3)
    run_store.create_run(meta, initial_run_state(meta, started_at=instant_to_iso(T0)))
    event_log = DdbEventLog(cloud.events_client, cloud.events_table.name, run_id, [j.scope_id for j in meta.jobs])
    _tick(run_id, meta, event_log, run_store, result_store, want=reconcile.TickOutcome.CONTINUE)
    with cloud.events_table.batch_writer() as batch:  # 一次批量写入代替逐条写入：条目的形态与 worker 逐条写的相同
        for job in meta.jobs:
            for seq, line in enumerate(lines.get(job.scope_id, ()), start=1):
                batch.put_item(Item={PK_ATTR: events_pk(run_id, job.scope_id), SK_ATTR: seq, BODY_ATTR: line,
                                     EXPIRES_AT_ATTR: int(1000 + seq + EVENTS_TTL_S)})
    for job in meta.jobs:
        event_log.record_exit(job.scope_id, 0)
    _tick(run_id, meta, event_log, run_store, result_store, want=reconcile.TickOutcome.COMMITTED)
    reconcile.generate_report_from_record(run_id, meta, run_store, result_store, report_store, created_at=instant_to_iso(T0))
    state = run_store.load_run_state(run_id)
    outcome = Outcome(state=state, details=_details(run_id, state, result_store), stored=[], records=event_log.records())
    base = compose._normalize_prefix(CLOUD_REPORT_PREFIX) + run_id
    for obj in cloud.s3.list_objects_v2(Bucket=target.bucket, Prefix=f"{base}/jobs/").get("Contents", []):
        data = cloud.s3.get_object(Bucket=target.bucket, Key=obj["Key"])["Body"].read()
        _record_stored_detail(outcome, run_id, obj["Key"].rsplit("/", 1)[1], data, result_store)
    outcome.stored.append(cloud.s3.get_object(Bucket=target.bucket, Key=f"{base}/manifest.json")["Body"].read())
    outcome.html.append(cloud.s3.get_object(Bucket=target.bucket, Key=f"{base}/index.html")["Body"].read().decode("utf-8"))
    with _cloud_cli_hooks(cloud, target):
        _cli_docs(["--backend", "cloud", "--region", CLOUD_REGION, "--prefix", target.prefix, "--report-dir", CLOUD_REPORT_PREFIX],
                  run_id, outcome)
    _explain_recovered(meta, outcome.records, state)
    return outcome


class _RenamedTableClient:
    """低层 DynamoDB client 的转发：调用里的表名按给定的对照换掉，其余原样交给真实的 client（moto 上的）。CLI 的云端命令按前缀推出
    events 表名，测试里的 events 表是模块级建好的一张，名字不同。"""

    def __init__(self, client, names: Mapping[str, str]):
        self._client = client
        self._names = dict(names)

    def __getattr__(self, name):
        call = getattr(self._client, name)

        def renamed(**kwargs):
            if "TableName" in kwargs:
                kwargs["TableName"] = self._names.get(kwargs["TableName"], kwargs["TableName"])
            return call(**kwargs)

        return renamed


@contextlib.contextmanager
def _cloud_cli_hooks(cloud: Cloud, target) -> Iterator[None]:
    """CLI 的云端 status 与 explain 在 moto 上执行所需的替换，只在这一段里生效：建 runs 表句柄的那一步按推出的表名给出模块级的那张表，
    建低层 DynamoDB client 的那一步（读 events 表用）给出模块级的 client、把推出的 events 表名换成模块级那张表的名字，建 S3 client 的
    那一步给出模块级的句柄（三处都是组合根里建句柄的钩子，之后的读取全是生产代码）；后端版本戳的读取与比对放行（moto 上没有部署
    写下的版本戳参数，比对的行为不在这里核）。"""
    tables = {target.runs_table: cloud.runs_table}
    events = _RenamedTableClient(cloud.events_client, {target.events_table: cloud.events_table.name})
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(compose, "_make_ddb_table", lambda table, *, region, profile: tables[table])
        mp.setattr(compose, "_make_ddb_client", lambda **_kw: events)
        mp.setattr(compose, "_make_s3_client", lambda **_kw: cloud.s3)
        mp.setattr(compose, "read_backend_version", lambda **_kw: "<版本戳>")
        mp.setattr(compose, "check_version_skew", lambda *_a, **_kw: ("ok", ""))
        yield


def project_at(meta: RunMeta, records: list[EventRecord], scope_id: str, index: int, baseline: RunState) -> dict:
    """读端记录截到前台那一次执行中的写所在的位置（定义次序在它之前的 job 全部记录，它自己到这条事件为止，之后的 job 没有记录），
    以前台写之前的运行态为基线投影，给出各 job 的 (status, session_id)。"""
    order = [j.scope_id for j in meta.jobs]
    earlier = set(order[:order.index(scope_id)])
    kept = [r for r in records if r.scope_id in earlier
            or (r.scope_id == scope_id and r.kind == "event" and r.seq is not None and r.seq <= index + 1)]
    return terminal_view(project(meta, kept, baseline))["jobs"]


# ============================================================================
# 三种执行方式走同一个用例，比较结果
# ============================================================================


@dataclass
class Runner:
    """在三种执行方式上走用例：本机的两种各用一个根目录，云端共用模块级的 moto 资源；run 标识按序号生成，互不重复。lock_holder 收下
    建 run 时的生命期锁，每个用例走完即放开（run 已结束）。"""

    root: Path
    cloud: Cloud
    lock_holder: object
    serial: Iterator[int]

    def run(self, lines: Mapping[str, Sequence[str]], jobs: Sequence[Job] = JOBS) -> tuple[dict[str, Outcome], list[str]]:
        """三种执行方式各走一遍；返回各自的结果与出错的步骤（「执行方式：异常」，每种执行方式至多一条）。"""
        run_id = f"guard-{next(self.serial):06d}"
        steps = (("前台", lambda: run_foreground(self.root / "foreground", run_id, lines, jobs=jobs, lock_holder=self.lock_holder)),
                 ("本机后台", lambda: run_local_detached(self.root / "detached", run_id, lines, jobs=jobs, lock_holder=self.lock_holder)),
                 ("云端", lambda: run_cloud(self.cloud, run_id, lines, jobs=jobs)))
        outcomes: dict[str, Outcome] = {}
        errors: list[str] = []
        for name, step in steps:
            try:
                outcomes[name] = step()
            except Exception as e:  # 被接受的用例之后任何一步抛错都是要报的结果，这里记下、不中断别的执行方式
                errors.append(f"{name}：{type(e).__name__}: {str(e)[:300]}")
        self.lock_holder.close_all()
        return outcomes, errors


def ownership_problems(outcome: Outcome) -> list[str]:
    """明细归属（一路之内核，不跨路比）：这一路 status --json 里一个 job 的 result_id 是这一路为它存下、读回的那份明细的标识，并且
    等于这一路运行态里这个 job 点名的标识（`JobState.result_id`；同一个 job 可以存下不止一份明细，只核归属查不出指向没有被点名的那一份）。
    没有点名明细的 job 不带这个键（运行态的序列化在取值为空时不写它，`serialize.run_state_to_dict`），这一路也就没有为它存下明细；
    带的，这一路存下了以它为标识的明细，读回的那一份属于这个 job。生产的读端按这个键决定这个 job 有没有被点名的明细、取哪一份
    （`named_details.load_named_details`）。一个 job 至多报一句，按上面的次序报第一处不符；文档的形态不合（整份不是对象、jobs 不是
    数组、一项不是对象、scope_id 不是字符串、result_id 既不缺省也不是字符串）同样报一句，写明位置与实际的 JSON 类型，不抛错。"""
    doc = outcome.docs["status --json"]
    if not isinstance(doc, dict):
        return [f"status --json 的整份是{json_kind(doc)}，应为对象"]
    if not isinstance(doc.get("jobs"), list):
        return [f"status --json 的 jobs {_found(doc, 'jobs')}，应为数组"]
    named = {sid: js.result_id for sid, js in outcome.state.jobs.items()}
    stored_for: dict[str | None, list[str]] = {}
    for result_id, scope_id in outcome.stored_details.items():
        stored_for.setdefault(scope_id, []).append(result_id)
    problems: list[str] = []
    for i, job in enumerate(doc["jobs"]):
        if not isinstance(job, dict):
            problems.append(f"status --json 的 jobs[{i}] 是{json_kind(job)}，应为对象")
            continue
        scope_id, result_id = job.get("scope_id"), job.get("result_id")
        if not isinstance(scope_id, str):
            problems.append(f"status --json 的 jobs[{i}].scope_id {_found(job, 'scope_id')}，应为字符串")
        elif scope_id not in named:
            problems.append(f"status --json 的 jobs[{i}].scope_id {scope_id!r} 不是这一路运行态里的 job")
        elif result_id is not None and not isinstance(result_id, str):
            problems.append(f"{scope_id} 的 result_id 是{json_kind(result_id)}，应为字符串或缺省")
        elif result_id is None and stored_for.get(scope_id):
            problems.append(f"{scope_id} 没有 result_id，这一路却为它存下了明细 {sorted(stored_for[scope_id])}")
        elif result_id is not None and result_id not in outcome.stored_details:
            problems.append(f"{scope_id} 的 result_id {result_id!r} 之下没有存下的明细")
        elif result_id is not None and outcome.stored_details[result_id] != scope_id:
            problems.append(f"{scope_id} 的 result_id {result_id!r} 读回的明细属于 {outcome.stored_details[result_id]}")
        elif result_id != named[scope_id]:
            problems.append(f"{scope_id} 的 result_id {result_id!r} 不是这一路运行态点名的 {named[scope_id]!r}")
    return problems


def _found(holder: dict, key: str) -> str:
    """一个键在对象里的情形：「缺失」，或「是」加它的 JSON 类型。"""
    return "缺失" if key not in holder else f"是{json_kind(holder[key])}"


def disagreements(outcomes: Mapping[str, Outcome], jobs: Sequence[Job] = JOBS) -> list[str]:
    """三种执行方式的结果要相同的几项（ADR 0024「事件的读法」条的判据），按 JSON 的值连同类型比（`canonical`），不同的各给一句，句首
    是不同的那一项：
    - 终态：每个 job 的 (status, session_id) 与说明，run 级的 (status, message)；从各自的判定存储读回的明细（DETAIL_VOLATILE 上的
      时长换成占位，不透明对象里的内容全部参与比较）；
    - CLI 的 status --json、explain --json（DOC_VOLATILE 上的产物落点、明细标识与时长换成占位，有没有这个键、取值的 JSON 类型照样比；
      只有某几种执行方式才有的事件水位另核有没有，有它的几种之间按值比；起止时刻、期限、认领时刻与 run 标识按值比）；判定明细与
      这两份文档沿比较表的路径往下走时遇到形态不合的值（`_locations`），各报一句，写明位置与实际的 JSON 类型；
    - 明细归属：每一路各自核 status --json 里各 job 的 result_id 等于这一路运行态点名的标识、指向这一路为这个 job 存下的那份明细
      （`ownership_problems`）；
    - 报告的 report_index 只在前台与本机后台之间比：云端的链接按 ADR 0027「href 相对化」节等于引用本身，本机按 run 目录相对化，
      两者按设计不同；
    - 执行中的写：前台每次执行中的写之后各 job 的 (status, session_id)，与本机后台、云端的读端记录截到同一位置、以同一基线投影的结果；
    - 存下的判定明细与 manifest 都是标准 JSON，报告入口页不原样回显取值里的标记。"""
    out: list[str] = []
    f, l = outcomes["前台"], outcomes["本机后台"]
    out += _differences("终态不同", {name: terminal_view(o.state) for name, o in outcomes.items()})
    details: dict[str, dict[str, object]] = {}
    for name, o in outcomes.items():
        details[name] = {}
        for sid, d in o.details.items():
            details[name][sid], problems, shape = masked(d, DETAIL_VOLATILE, name)
            out += [f"判定明细不合执行方式：{name}的 {sid} 的 {p}" for p in problems]
            out += [f"判定明细形态不合：{name}的 {sid} 的 {p}" for p in shape]
    out += _differences("判定明细不同", details)
    for doc, entries in DOC_VOLATILE.items():
        seen: dict[str, object] = {}
        for name, o in outcomes.items():
            seen[name], problems, shape = masked(o.docs[doc], entries, name)
            out += [f"{doc} 不合执行方式：{name}的 {p}" for p in problems]
            out += [f"{doc} 形态不合：{name}的 {p}" for p in shape]
        out += _differences(f"{doc} 不同", seen)
        for entry in entries:
            if entry.only is not None:
                out += _differences(f"{doc} 不同", {name: _only_values(o.docs[doc], entry)
                                                     for name, o in outcomes.items() if name in entry.only})
    for name, o in outcomes.items():
        out += [f"明细归属不符：{name}的 {p}" for p in ownership_problems(o)]
    out += _differences("report_index 在前台与本机后台不同", {"前台": f.report_index, "本机后台": l.report_index})
    meta = run_meta("in-flight", jobs)
    for scope_id, index, before, after in f.in_flight:
        for name in ("本机后台", "云端"):
            projected = project_at(meta, outcomes[name].records, scope_id, index, before)
            if canonical(projected) != canonical(after):
                out.append(f"执行中的写不同（{scope_id} 的第 {index} 条事件之后）：前台 {after}，{name} {projected}")
    for name, o in outcomes.items():
        for data in o.stored:
            try:
                strict_json(data)
            except ValueError as e:
                out.append(f"{name} 存下的文档不是标准 JSON：{e}")
        if any(MARKUP in page for page in o.html):
            out.append(f"{name} 的报告入口页原样回显了取值里的标记")
    return out
