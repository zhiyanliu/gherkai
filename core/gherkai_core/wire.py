"""wire 协议（ADR 0024）：core↔worker 的 JSON 序列化层 + 退出码约定。

core 把 Job 序列化成 JSON 喂 worker stdin；worker 逐行吐 ADR 0024 事件到专用事件通道（fd，号经
EVENTS_FD 传给 worker；非 stdout——stdout 留给引擎 SDK 噪声，ADR 0024 三通道分离），
core 读行反序列化成 model.Event。这是两端（core 子进程 adapter + 语言无关的 worker）共用的形状约定。

事件行之外，协议还有一条 **out-of-band 通道：worker 退出码**（桌面 worker 建连失败发生在 scope_started 之前、
不发 scope_done，事件通道上至多有会话事件、没有能承载失败原因的判定事件，ADR 0024「退出码约定」/ 0028）——
故 `EX_WORKER_NETWORK` 与「退出码 → 异常」的翻译也归这里，各 Engine adapter 只负责把自己传输里的码取出来交给它
（见文件末段）。

设计：dataclass ↔ plain dict ↔ JSON。事件按 "type" 字段分派回正确的 Event 子类。
保持手写映射（不靠 dataclasses.asdict 自动），因为 wire 形状是跨语言契约——
worker 可能是 Python 或 Node，两端都按这里的 JSON 形状实现，必须显式、稳定。
"""
from __future__ import annotations

import json

from gherkai_core.errors import WorkerExitError, WorkerNetworkError
from gherkai_core.redact import redact_secrets
from gherkai_core.model import (
    Cost,
    DeviceFarmRequest,
    Event,
    Job,
    ReportRef,
    ResourceUri,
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
    Target,
    Votes,
)


# ============================================================================
# core → worker：Job 序列化
# ============================================================================


def _argument_to_json(arg: StepArgument | None) -> dict | None:
    if arg is None:
        return None
    if arg.kind == "docString":
        return {"kind": "docString", "content": arg.content}
    return {"kind": "dataTable", "rows": [list(r) for r in (arg.rows or ())]}


def _step_to_json(step: Step) -> dict:
    d: dict = {"index": step.index, "keyword": step.keyword, "text": step.text}
    arg = _argument_to_json(step.argument)
    if arg is not None:
        d["argument"] = arg
    return d


def _scenario_to_json(sc: Scenario) -> dict:
    return {
        "id": sc.id,
        "name": sc.name,
        "steps": [_step_to_json(s) for s in sc.steps],
    }


# worker↔core 协议的版本（ADR 0024「协议版本与 job 行的固定键集」）：**一个数、两个方向各带**——能力自述的 `schema_version`（worker 到 core，
# 由 compose 核）与 job 行的 `schemaVersion`（core 到 worker，由 worker 建会话前核）写的都是它，任一方向出现不兼容变化就一起加 1；
# 读端不等于自己认的即按版本不一致处置、不留分支。它与 run 记录格式版本（`serialize.DEFINITION_SCHEMA_VERSION`）是两个数，各自编号、
# 各自递增，取值相同只是巧合；本数由 1 升为 2 是因为 match 查询条目从裸字符串改为 {keyword, text} 对象（递增理由见 ADR 0024 同条）。
PROTOCOL_SCHEMA_VERSION = 2


def job_to_json(job: Job) -> dict:
    """Job → JSON dict（喂 worker stdin，ADR 0024 输入形状）。

    键集固定（ADR 0024「协议版本与 job 行的固定键集」、0048 决策 3）：`schemaVersion` 恒写；`timeoutS` 供 worker 建会话前与
    max_session_s 比较作自检、桌面 worker 另据它设定浏览器会话的服务端存活上限；协议仍允许它为 null（不为去掉这个取值升协议版本），
    core 产出的 job 恒有预算（ADR 0054 决策十）；`target` 桌面也写 desktop/web；`deviceRequest` 非设备 job 写 null。
    字段集合由 Python 到 TS 的往返测试守（engines/fixtures/job-lines.json）。
    """
    return {
        "schemaVersion": PROTOCOL_SCHEMA_VERSION,
        "scope": {"id": job.scope_id, "name": job.scope_name},
        "engine": job.engine,
        "scenarios": [_scenario_to_json(sc) for sc in job.scenarios],
        # assertionVotes：AI 断言（Then）投票次数（治判定抖动，ADR 0014/0024）。worker 据此执行 N 次取多数票。
        # camelCase 与协议其余字段一致；前缀 assertion 点明只作用于 AI 断言（动作 step 无投票）。
        "assertionVotes": job.assertion_votes,
        "timeoutS": job.timeout_s,
        "target": _target_to_json(job.target),
        "deviceRequest": _device_request_to_json(job.device_request) if job.device_request is not None else None,
    }


def _target_to_json(t: Target) -> dict:
    out: dict = {"device": t.device, "uiKind": t.ui_kind}
    if t.app is not None:
        # 发给 worker 的应用条目是完整形态（definition 里只有完整形态，ADR 0048 决策 3）；五项都写出
        out["app"] = {"alias": t.app.alias, "bucket": t.app.bucket, "key": t.app.key, "sha256": t.app.sha256, "appId": t.app.app_id}
    return out


def _device_request_to_json(r: DeviceFarmRequest) -> dict:
    out: dict = {"provider": r.provider, "billingMethod": r.billing_method, "projectArn": r.project_arn,
                 "acquireTimeoutS": r.acquire_timeout_s}
    if r.device_arn is not None:
        out["deviceArn"] = r.device_arn
    if r.os_version is not None:
        out["osVersion"] = r.os_version
    return out


def job_to_line(job: Job) -> str:
    """Job → 单行 JSON 字符串（写 worker stdin）。"""
    return json.dumps(job_to_json(job), ensure_ascii=False)


# ============================================================================
# worker → core：Event 反序列化
# ============================================================================


def _cost_from_json(d: dict | None) -> Cost | None:
    if d is None:
        return None
    # 只认 engine 报的原生量（平铺、各 optional，ADR 0024）：tokens / time_worked_s，无折算美元
    return Cost(
        tokens=d.get("tokens"),
        time_worked_s=d.get("time_worked_s"),
    )


def _votes_from_json(d: dict | None) -> Votes | None:
    if d is None:
        return None
    return Votes(yes=d["yes"], total=d["total"])


def _report_refs_from_json(items: list | None) -> tuple[ReportRef, ...]:
    if not items:
        return ()
    # 不透明搬运（ADR 0027）：原样读 kind/ref/label，不校验 kind 值、不解释 ref。
    # ref 包成 ResourceUri 仅为命名意图（worker 报的 file://…/s3://… 指针），运行时仍是该字符串。
    return tuple(
        ReportRef(kind=r["kind"], ref=ResourceUri(r["ref"]), label=r.get("label"))
        for r in items
    )


# step_done / scenario_done 的判定只许三态（ADR 0024「status 三态」、0031 决定四）：skipped / aborted / pending / running 是
# core 内态，由 core 本地赋、不经 wire（scope 内短路另走独立的 step_skipped 事件）。
_WIRE_STATUSES = ("passed", "failed", "error")


# 会话标识的长度上限（ADR 0024「字段语义」节 sessionId 条的「长度上限」）：session_opened、scope_started、scope_done 三处的
# sessionId 至多这么多字节（按 UTF-8 计）。代表会话取自这三处、写进运行态里这个 job 的条目，云端运行态是一条有大小上限的记录，
# 一个 run 的 job 数上限要靠进条目的每个字段都有上界才成立（ADR 0025「一个 run 的规模上限」）；会话标识是其中唯一来自 worker 的
# 字段。session_closed 的 sessionId 只作配对键、不进运行态，不在此列。
MAX_SESSION_ID_BYTES = 255


def _session_id_from_json(d: dict, event_type: str) -> str | None:
    """进运行态的三处 sessionId：字符串或 null；别的类型或超过 MAX_SESSION_ID_BYTES 字节，与别的字段违约同样按不符合协议报错。
    只核类型与长度、不解析内容，它对 core 仍不透明。"""
    sid = d.get("sessionId")
    if sid is None:
        return None
    if not isinstance(sid, str):
        raise ValueError(f"{event_type} 的 sessionId 须为字符串或 null，收到 {sid!r}（不符合 worker↔core 协议）")
    size = len(sid.encode("utf-8"))
    if size > MAX_SESSION_ID_BYTES:
        raise ValueError(
            f"{event_type} 的 sessionId 有 {size} 字节（按 UTF-8 计），超过了上限 {MAX_SESSION_ID_BYTES} 字节（不符合 worker↔core 协议）"
        )
    return sid


def _wire_status_from_json(d: dict, event_type: str) -> Status:
    status = d.get("status")
    if status not in _WIRE_STATUSES:
        # 与 scope_done 的 status 校验同一口径，按 worker 违约报错：三态之外的值会破坏 scenario 内归约只见 worker 三态的前提
        raise ValueError(f"{event_type} 的 status 只允许 \"passed\" / \"failed\" / \"error\"，收到 {status!r}（不符合 worker↔core 协议）")
    return Status(status)


def event_from_json(d: dict) -> Event:
    """JSON dict（worker 事件通道一行）→ model.Event，按 "type" 分派（ADR 0024）。

    事件通道随形态而异：子进程态下是专用 fd（号经 EVENTS_FD 传给 worker）；Fargate 态下是 DDB events 表
    记录的 body（ADR 0024 三通道分离）。两态的行内容同一形状，故都归这里反序列化。
    """
    t = d.get("type")
    if t == "scope_started":
        return ScopeStarted(scope_id=d["scopeId"], session_id=_session_id_from_json(d, "scope_started"))
    if t == "scenario_started":
        return ScenarioStarted(scenario_id=d["scenarioId"])
    if t == "step_started":
        return StepStarted(scenario_id=d["scenarioId"], step_index=d["stepIndex"])
    if t == "step_done":
        return StepDone(
            scenario_id=d["scenarioId"],
            step_index=d["stepIndex"],
            status=_wire_status_from_json(d, "step_done"),
            votes=_votes_from_json(d.get("votes")),
            cost=_cost_from_json(d.get("cost")),
            error_type=d.get("errorType"),
            message=redact_secrets(d.get("message")),  # 隧道凭据不进判定记录（ADR 0035 决策 5）：盖住解码后的视图（含第三方 worker），原始事件行不改
            report_refs=_report_refs_from_json(d.get("reportRefs")),  # step 级产物：两引擎的 kind=evidence + Nova 的 kind=trajectory（ADR 0042 决策一 / 0027 下沉）
        )
    if t == "step_skipped":
        # scope 内短路（ADR 0031 决定六 / 0024）：独立事件、无 status/votes/cost——加法解析，
        # 不碰上面 step_done 的三态校验。core 据此本地赋 StepResult(SKIPPED, shortcircuited=True)。
        return StepSkipped(scenario_id=d["scenarioId"], step_index=d["stepIndex"])
    if t == "scenario_done":
        return ScenarioDone(
            scenario_id=d["scenarioId"],
            status=_wire_status_from_json(d, "scenario_done"),
            report_refs=_report_refs_from_json(d.get("reportRefs")),
        )
    if t == "scope_done":
        # scope 级 error 的可选三字段（ADR 0051 决策 4 / 0024）：同进同出、status 只许 "error"。部分出现或 status 取别的值
        # 都是 worker 违约，按协议层 fail-loud（与未知事件类型同一口径）——core 要按 status 分支，猜不得。
        present = [k for k in ("status", "errorType", "message") if k in d]
        if present and len(present) != 3:
            raise ValueError(f"scope_done 的 status / errorType / message 须同时出现或同时缺省，现只有 {present}（不符合 worker↔core 协议）")
        if present and d["status"] != "error":
            raise ValueError(f"scope_done 的 status 只允许 \"error\"，收到 {d['status']!r}（不符合 worker↔core 协议）")
        if present and (not isinstance(d["errorType"], str) or not d["errorType"]):
            # 键在而值为 null / 空串与缺键同罪：scope 级 error 没有归因，使用方无从处置
            raise ValueError(f"scope_done 的 errorType 须为非空字符串，收到 {d['errorType']!r}（不符合 worker↔core 协议）")
        return ScopeDone(
            scope_id=d["scopeId"],
            session_id=_session_id_from_json(d, "scope_done"),
            report_refs=_report_refs_from_json(d.get("reportRefs")),
            status=Status.ERROR if present else None,
            error_type=d.get("errorType") if present else None,
            message=redact_secrets(d.get("message")) if present else None,  # 预热失败的消息可能带地址（ADR 0035 决策 5）
        )
    if t == "session_opened":
        # 会话打开（ADR 0051 决策 4；设备与桌面 worker 都发）：origin 封闭集合（core 按它分支：attempted 不写代表会话、
        # 永远在未确认集里）；sessionId 为 null 时 name 必须有值（配对键回退）。device 不透明原样搬运。
        origin = d.get("origin")
        if origin not in ("created", "discovered", "attempted"):
            raise ValueError(f"session_opened 的 origin 取值未知：{origin!r}（不符合 worker↔core 协议）")
        name = d.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError("session_opened 缺 name（sessionId 可为 null，name 是配对键的回退，必须有值）")
        return SessionOpened(scope_id=d["scopeId"], name=name, origin=origin,
                             session_id=_session_id_from_json(d, "session_opened"), device=d.get("device"))
    if t == "session_closed":
        # sessionId 只作配对键、不进运行态，不核类型与长度（ADR 0024 sessionId 条的「长度上限」）
        release = d.get("release")
        if release not in ("confirmed", "unconfirmed"):
            raise ValueError(f"session_closed 的 release 取值未知：{release!r}（不符合 worker↔core 协议）")
        name = d.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError("session_closed 缺 name（sessionId 可为 null，name 是配对键的回退，必须有值）")
        observed = d.get("observedS")
        if observed is not None and (isinstance(observed, bool) or not isinstance(observed, (int, float))):
            # core 要把它合计成设备占用时长：非数值在协议层按 worker 违约报，不留到求和时才抛
            raise ValueError(f"session_closed 的 observedS 须为数值或 null，收到 {observed!r}（不符合 worker↔core 协议）")
        return SessionClosed(scope_id=d["scopeId"], name=name, release=release,
                             session_id=d.get("sessionId"),
                             observed_s=observed,  # null 保持 None、不改成 0（null 不等于 0，ADR 0051 决策 7）
                             provider_minutes=d.get("providerMinutes"))
    raise ValueError(f"未知事件 type: {t!r}（不符合 worker↔core 协议）")


def event_from_line(line: str) -> Event:
    """worker 事件通道一行（子进程态下取 EVENTS_FD 的 fd，Fargate 态下取 DDB events 表 body）→ model.Event。"""
    return event_from_json(json.loads(line))


# ============================================================================
# worker → core：退出码（out-of-band 信号，ADR 0024「退出码约定」/ 0028）
# ============================================================================

# worker 网络故障专用退出码：桌面 worker 建连失败、重试耗尽时以这个退出码退出（失败发生在 scope_started 之前、不发 scope_done，
# 事件通道上至多有各次尝试的会话事件，没有能承载失败原因的判定事件；设备 worker 的执行前失败走 scope_done，不使用这个退出码）。
# 值避开 POSIX sysexits(64-78)/shell 保留(126-128+n)/信号区。**两个引擎 worker 各自硬编码同一个值**
# （Nova: engines/novaact/gherkai_worker_novaact/run_scope.py；Midscene: engines/midscene/src/worker/run-scope.mts
#  ——语言边界抄不掉）；core 侧只此一处，Engine adapter 一律 import 本常量与下面的翻译函数，别各抄一份
# （抄一份即两处漂移，靠注释维持一致的人工约束）。
EX_WORKER_NETWORK = 80


def raise_for_worker_exit(rc: int, *, code_label: str) -> None:
    """worker 退出码 → 异常（协议翻译的单一事实源，同步路径的子进程 adapter 调它，ADR 0028「关键不变量:退出码携带 network 信号」节）。

    80 → `WorkerNetworkError`（schedule 记 network_error、可重试整 job，ADR 0028）；其余非零（含负码：被信号强杀，
    SIGKILL 为 -9）→ `WorkerExitError`（带原码；进程非干净终止本身即终态信号，ADR 0034 机制二）；0 → 不抛。
    终结函数据异常上的 exit_code 判「退出码非零」一行，不从消息文本解析。后台推进的退出码不经这里：观察者写成退出记录，
    由终结函数在投影里判定（ADR 0034 机制二）。

    code_label 只进消息文本：诊断行说出退出码取自哪个字段（子进程 adapter 传 `returncode`，也是既有测试匹配的措辞）。
    """
    if rc == EX_WORKER_NETWORK:
        raise WorkerNetworkError(f"worker 建连失败（网络/SSL 瞬时故障），退出码 {rc}", rc)
    if rc != 0:
        raise WorkerExitError(rc, f"worker 异常退出 {code_label}={rc}")
