"""core 领域模型 ↔ 朴素 dict（单一序列化真理源，ADR 0027/0016）。

序列化的是 core 的领域模型，故属 core——cli 的 --json、RunStore（RunMeta/RunState）与
ResultStore（JobResult）的落盘都复用这里，不各写一份（避免漂移）。
手写映射（不靠 dataclasses.asdict/反射）：形状是对外契约（CI/WebUI 消费），须显式、稳定。

往返一致（round-trip）：`X_to_dict` 与 `X_from_dict` 须保持 from_dict(to_dict(x)) == x——有 round-trip 单测护栏。
run 的结果（RunResult）只有写端 `to_dict`：它是 `run --json` 与报告 manifest 的输出形态，从记录组装、不往回读，读回 run 读的是记录本身
（运行态与判定明细），所以不设 RunResult 的读端。
**规范化一律归写端**（读端只忠实还原落盘内容）：这样 to_dict 的产物本身是规范形、往返恒等；反之（读端规范化）
落盘内容会随内存值的偶然形态漂、且往返把值悄悄变形。带规范化的字段有两个：`RunMeta.extra_http_headers`
（无序 header 表、tuple 只是 frozen 载体）：写端按键排序 + 空表当 None，故往返保 mapping 恒等、键序落定字典序；
会话记录的 `release`：写端把 None（没收到 session_closed）归为 unconfirmed（契约只列 confirmed / unconfirmed），
故 release 为 None 的 SessionRecord 往返后为 unconfirmed，`confirmed` 判定不变。
Job 的往返只对 definition 形态成立：`job_from_dict` 读时恒做结构校验（ADR 0048 决策 3），plan 形态的非桌面 Job
（没有设备请求、应用条目只有别名与包名）只经 `job_to_dict` 写出（`plan --json`），不读回，读到即按定义违约拒绝。

注：worker 协议的 Job 序列化在 wire.py（单向 Job→JSON 喂 worker，协议形状）；这里的 Job↔dict 是
**双向持久化**（RunMeta 落盘要能读回完整 Job），用途不同、各自一份、各自被 round-trip 测护。

cost 只含 engine 报的原生量、不折美元（ADR 0024）；report_refs 是不透明搬运（kind/ref/label 原样，ADR 0027）。
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from typing import Final

from gherkai_core.model import (
    DETAIL_STATUSES,
    ENGINES,
    SESSION_ORIGINS,
    SESSION_RELEASES,
    STEP_ARGUMENT_KINDS,
    AppRef,
    DeviceFarmRequest,
    Job,
    JobOutcome,
    JobResult,
    JobState,
    ReportRef,
    ResourceUri,
    RunListing,
    RunMeta,
    RunResult,
    RunState,
    RunStateRead,
    Scenario,
    SessionRecord,
    Status,
    Step,
    StepArgument,
    StepResult,
    Target,
    Votes,
)


# ============================================================================
# definition：Job / Scenario / Step ↔ dict（双向，RunMeta 落盘用）
# ============================================================================


def _argument_to_dict(arg: StepArgument | None) -> dict | None:
    if arg is None:
        return None
    if arg.kind == "docString":
        return {"kind": "docString", "content": arg.content}
    return {"kind": "dataTable", "rows": [list(r) for r in (arg.rows or ())]}


def _argument_from_dict(d: dict | None) -> StepArgument | None:
    """step 的多行参数（可省：无参数的 step 不带 argument 键，契约页如此登记）；有则 kind 与对应正文键必在，不补空值。kind 不在封闭集合
    STEP_ARGUMENT_KINDS 里即定义违约。"""
    if d is None:
        return None
    kind = _require(d, "kind", "step 参数")
    if kind not in STEP_ARGUMENT_KINDS:
        from gherkai_core.errors import DefinitionContractError
        raise DefinitionContractError(f"definition 里的 step 参数 kind 未知：{kind!r}")
    if kind == "docString":
        return StepArgument(kind="docString", content=_require(d, "content", "docString 参数"))
    return StepArgument(kind="dataTable", rows=tuple(tuple(r) for r in _require(d, "rows", "dataTable 参数")))


def _step_to_dict(s: Step) -> dict:
    d: dict = {"index": s.index, "keyword": s.keyword, "text": s.text}
    arg = _argument_to_dict(s.argument)
    if arg is not None:
        d["argument"] = arg
    return d


def _step_from_dict(d: dict) -> Step:
    return Step(index=_require(d, "index", "step"), keyword=_require(d, "keyword", "step"), text=_require(d, "text", "step"),
                argument=_argument_from_dict(d.get("argument")))


def _scenario_def_to_dict(sc: Scenario) -> dict:
    return {"id": sc.id, "name": sc.name, "steps": [_step_to_dict(s) for s in sc.steps]}


def _scenario_def_from_dict(d: dict) -> Scenario:
    return Scenario(id=_require(d, "id", "scenario"), name=_require(d, "name", "scenario"),
                    steps=tuple(_step_from_dict(s) for s in _require(d, "steps", "scenario")))


# run 记录格式版本（ADR 0037 决策 7「三个号各管什么」）：一个 run 的全部记录共用的格式编号。它管提交记录（本机 `run_meta.json`；
# 云端的头、`meta_json` 与 jobs 对象）、运行态（公共部分除外，那是跨版本不变的约定）、判定明细、本机 run 目录的布局、运行态短锁与
# run 目录改名之后的生命期锁、本机事件库与云端的退出记录，以及运行定义里记下的 worker 协议版本 `worker_protocol_version`。
# 号只记在提交记录里，持久化的键是 `schema_version`（建 run 时写下、此后不改）；运行态与别的记录不另带号。读端只认这一个值：提交记录
# 里没有这个号读作 0（1.5 之前写出的 run），有而不是整数即形态违约，与它不等的按别的格式写出处理，不为别的值留读法分支。运行定义的
# 必有键恒写、不适用的值写 null，缺键是定义违约（同一决策「读的一方」）。一次改动要不要给它加号，按同一决策「加号的纪律」判。
RUN_RECORD_FORMAT_VERSION = 2


def definition_from_json(text: str) -> dict:
    """存下的 definition 文本 → dict。读得到内容而它不是一个 JSON 对象，与缺键、形态不对同属定义违约（抛 DefinitionContractError），
    读端与推进器按同一种情形处理；读取本身的失败（文件或网络）不在这里，由调用方原样抛出。文本按标准 JSON 读（`wire.read_record_json`，
    ADR 0037 决策 7「读的一方」的「标准 JSON」条），读不成的同属定义违约，说明照实写是哪一种：文法不对或有 NaN 一类字面量的说不是合法的
    JSON；文法合法而读不成的三种（读成无穷的数字、不成对的代理项、超出可读范围的整数）各说各的。这句说明经推进器的拒绝那一行到日志，
    解析器的报错原文留在异常链上、不进说明。"""
    from gherkai_core.errors import DefinitionContractError
    from gherkai_core.wire import UnreadableJsonValue, read_record_json
    try:
        d = read_record_json(text)
    except UnreadableJsonValue as e:
        raise DefinitionContractError(f"definition 里{e}") from e
    except ValueError as e:
        raise DefinitionContractError("definition 不是合法的 JSON") from e
    if not isinstance(d, dict):
        raise DefinitionContractError(f"definition 须为 JSON 对象，现为 {type(d).__name__}")
    return d


def definition_schema_version(d: dict) -> int:
    """从 definition 的 dict 读 run 记录格式版本：缺键读作 0（1.5 之前写出、没有这个号的记录）；不是整数即定义违约，显式 null 也是
    （云端读 META 顶层属性按同一口径区分缺键与 null）。"""
    v = d.get("schema_version", 0)
    if isinstance(v, bool) or not isinstance(v, int):
        from gherkai_core.errors import DefinitionContractError
        raise DefinitionContractError(f"definition 的 schema_version 须为整数，现为 {v!r}")
    return v


def require_definition_schema(d: dict) -> None:
    """读 definition 的第一步：run 记录格式版本不等于本读端的那一个即抛 UnsupportedDefinitionSchema（带原样的写出版本供说明点名）。"""
    found = definition_schema_version(d)
    if found != RUN_RECORD_FORMAT_VERSION:
        from gherkai_core.errors import UnsupportedDefinitionSchema
        raise UnsupportedDefinitionSchema(found, RUN_RECORD_FORMAT_VERSION, cli_version=d.get("cli_version"))


def _require(d: dict, key: str, what: str):
    """必有键的读法：键必须在（值可为 null），缺键按定义违约报（ADR 0037 决策 7「读的一方」）。"""
    if not isinstance(d, dict) or key not in d:
        from gherkai_core.errors import DefinitionContractError
        # 诊断只列已有键、不附整份 dict：run 级 dict 内联还原后可达数百 KB、还含隧道请求头，整份 repr 既无界也会把密文带进日志
        have = f"已有键 {sorted(d)}" if isinstance(d, dict) else f"它不是对象而是 {type(d).__name__}"
        raise DefinitionContractError(f"definition 里的 {what} 缺键 {key}（必有键恒写，不适用的值写 null）；{have}")
    return d[key]


def job_to_dict(job: Job) -> dict:
    """Job(definition) → dict（双向，RunMeta 落盘）。必有键恒写、不适用的值写 null（ADR 0037 决策 7「运行定义的必有键与 null」）：
    timeout_s 恒为正数（ADR 0054 决策十）、target 桌面也写 desktop/web、device_request 非设备 job 写 null。"""
    return {
        "scope_id": job.scope_id,
        "scope_name": job.scope_name,
        "engine": job.engine,
        "scenarios": [_scenario_def_to_dict(sc) for sc in job.scenarios],
        "assertion_votes": job.assertion_votes,
        "timeout_s": job.timeout_s,  # 恒为有限正数；读端把 null 当定义违约（validate_job_definition）
        "target": _target_to_dict(job.target),  # ADR 0048 决策 3
        "device_request": _device_request_to_dict(job.device_request) if job.device_request is not None else None,
    }


def job_from_dict(d: dict) -> Job:
    """dict → Job（缺任一个必有键即定义违约）。读完恒按 ADR 0048 决策 3 做推进器读 definition 时的那次结构校验
    （违约抛 DefinitionContractError）；只读完整的 definition 形态，plan 形态的非桌面 Job 通不过这次校验。"""
    engine = _require(d, "engine", "job")
    if engine not in ENGINES:  # 封闭集合（model.ENGINES）：集合外的值是定义违约，不交给装配去找一个不存在的引擎
        from gherkai_core.errors import DefinitionContractError
        raise DefinitionContractError(f"definition 里 job 的 engine 不是认得的引擎名（现为 {engine!r}，可取 {list(ENGINES)}）")
    job = Job(
        scope_id=_require(d, "scope_id", "job"),
        scope_name=_require(d, "scope_name", "job"),
        engine=engine,
        scenarios=tuple(_scenario_def_from_dict(sc) for sc in _require(d, "scenarios", "job")),
        assertion_votes=_require(d, "assertion_votes", "job"),
        timeout_s=_require(d, "timeout_s", "job"),
        target=_target_from_dict(_require(d, "target", "job")),
        device_request=_device_request_from_dict(_require(d, "device_request", "job")),
    )
    from gherkai_core.target import validate_job_definition  # 读时校验（ADR 0048 决策 3）；延迟导入避免 model/serialize 环
    validate_job_definition(job)
    return job


def _definition_error(what: str, d, e: Exception) -> "DefinitionContractError":
    from gherkai_core.errors import DefinitionContractError
    return DefinitionContractError(f"definition 里的 {what} 形态不对（{type(e).__name__}：{e}）：{d!r}")


def _target_to_dict(t: Target) -> dict:
    out: dict = {"device": t.device, "ui_kind": t.ui_kind}
    if t.app is not None:
        # plan 形态只有 alias 与 app_id、位置三项省略；definition 形态五项齐全（ADR 0048 决策 3）
        app = {"alias": t.app.alias, "app_id": t.app.app_id}
        for k in ("bucket", "key", "sha256"):
            v = getattr(t.app, k)
            if v is not None:
                app[k] = v
        out["app"] = app
    return out


def _target_from_dict(d) -> Target:
    """target 恒为对象（桌面网页也写 desktop/web，ADR 0048 决策 3 / 0037 决策 7）。形态不对（不是对象、缺 device / ui_kind、
    应用条目缺别名或包名）按定义违约报，不让 KeyError / TypeError 漏出去——读时校验承诺的是 DefinitionContractError。"""
    if not isinstance(d, dict):
        raise _definition_error("target", d, TypeError("target 须为对象（桌面网页也写 desktop/web）"))
    try:
        app = d.get("app")
        app_ref = None
        if app is not None:
            app_ref = AppRef(alias=app.get("alias"), app_id=app.get("app_id"), bucket=app.get("bucket"), key=app.get("key"),
                             sha256=app.get("sha256"))  # 缺项留 None，由 validate_job_definition 按「五项齐全」拒绝
        return Target(device=d.get("device"), ui_kind=d.get("ui_kind"), app=app_ref)
    except (AttributeError, TypeError) as e:
        raise _definition_error("target", d, e) from None


def _device_request_to_dict(r: DeviceFarmRequest) -> dict:
    out: dict = {"provider": r.provider, "billing_method": r.billing_method, "project_arn": r.project_arn,
                 "acquire_timeout_s": r.acquire_timeout_s}
    if r.device_arn is not None:
        out["device_arn"] = r.device_arn
    if r.os_version is not None:
        out["os_version"] = r.os_version
    return out


def _device_request_from_dict(d: dict | None) -> DeviceFarmRequest | None:
    """读端不补缺省值：definition 里存的是组合根解析出的具体值（ADR 0048 决策 3 / 0053），缺键就留 None、由 validate_job_definition 拒绝；
    形态不对按定义违约报。"""
    if d is None:
        return None
    try:
        return DeviceFarmRequest(project_arn=d.get("project_arn"), device_arn=d.get("device_arn"), os_version=d.get("os_version"),
                                 billing_method=d.get("billing_method"), acquire_timeout_s=d.get("acquire_timeout_s"),
                                 provider=d.get("provider"))
    except (AttributeError, TypeError) as e:
        raise _definition_error("device_request", d, e) from None


# ============================================================================
# 判定：JobResult / RunResult ↔ dict
# ============================================================================


def ref_to_dict(rr: ReportRef) -> dict:
    """ReportRef → dict。**公开名**：与 `job_to_dict`/`to_dict` 同列的共享入口——`jobs/*.json`、`run --json`
    与 cli 的 explain 文档都用这一份（不透明搬运 kind/ref/label，ADR 0027），故不做私有符号被外部依赖。"""
    return {"kind": rr.kind, "ref": rr.ref, "label": rr.label}


def _ref_from_dict(d: dict) -> ReportRef:
    # ref 包成 ResourceUri 仅为命名意图（带 scheme 的资源指针）；运行时仍是原字符串。
    return ReportRef(kind=d["kind"], ref=ResourceUri(d["ref"]), label=d.get("label"))


def _votes_from_dict(d: dict | None) -> Votes | None:
    return Votes(yes=d["yes"], total=d["total"]) if d else None


def _session_to_dict(s: SessionRecord) -> dict:
    """SessionRecord → dict（ADR 0051 决策 7，机读键见 cli-json-contract 的 jobs[].sessions[]）。release 为 None（没收到
    session_closed）时写端归为 unconfirmed：契约只列 confirmed / unconfirmed，终结时没收到即视为未确认（ADR 0034 机制二 U 集）。"""
    return {"session_id": s.session_id, "name": s.name, "origin": s.origin,
            "release": s.release if s.release is not None else "unconfirmed",
            "observed_s": s.observed_s, "provider_minutes": s.provider_minutes, "device": s.device}


def _session_from_dict(d: dict) -> SessionRecord:
    """判定明细里的一条会话记录 → SessionRecord。origin 与 release 是封闭集合（`model.SESSION_ORIGINS`、`SESSION_RELEASES`）：集合外的
    值读不出（ValueError），release 缺席或为 null 读作没有收到会话关闭。"""
    origin, release = d["origin"], d.get("release")
    if origin not in SESSION_ORIGINS:
        raise ValueError(f"判定明细里会话的 origin 不是认得的取值（现为 {origin!r}）")
    if release is not None and release not in SESSION_RELEASES:
        raise ValueError(f"判定明细里会话的 release 不是认得的取值（现为 {release!r}）")
    return SessionRecord(session_id=d.get("session_id"), name=d["name"], origin=origin,
                         release=release, observed_s=d.get("observed_s"),
                         provider_minutes=d.get("provider_minutes"), device=d.get("device"))


def _detail_status(value) -> Status:
    """判定明细里 scenario 与 step 的状态值：封闭集合（`model.DETAIL_STATUSES`），集合外的值（含 aborted 与两个前置态）读不出
    （ValueError）。"""
    if value not in DETAIL_STATUSES:
        raise ValueError(f"判定明细里 scenario 或 step 的状态不是认得的取值（现为 {value!r}）")
    return Status(value)


def _device_keys(sessions: list[SessionRecord], observed_s: float | None, missing: int | None) -> dict:
    """会话记录与两个设备计量键（ADR 0051 决策 4、7），出现条件各自独立：

    - `sessions`：有会话记录或计量键有值即写出。桌面 worker 也发会话事件，桌面 job 因此也可带它；设备 job 没有会话记录时随计量键写成空数组。
    - `device_observed_s` / `device_observed_missing`：两键同层成对，只在有值时写出。有值与否由 `project.apply_device_metering` 按目标
      决定（只给设备 job 填），本函数不按会话记录推断——桌面 job 带会话记录时也不出现两个 null 计量键。
    """
    metered = observed_s is not None or missing is not None
    d: dict = {}
    if sessions or metered:
        d["sessions"] = [_session_to_dict(s) for s in sessions]
    if metered:
        d["device_observed_s"] = observed_s
        d["device_observed_missing"] = missing
    return d


def job_result_to_dict(jr: JobResult, *, include_job: bool = True) -> dict:
    """JobResult → dict。两种形态，由 include_job 选，顶层 def 字段也随之不同（避免任一形态里出现冗余）：

    - include_job=True（默认，ResultStore 落单 job）：嵌完整 `job`(definition) → 文件**自包含**，
      读者按运行态里的标识取回一份明细之后，不依赖 run_meta 即可拿到完整 def。**不再另抄顶层 scope_id/
      scope_name/engine**——def 已自包含，消费者从 `d["job"]["scope_id"]` 取（唯一真值源、无"读哪个"歧义）。
    - include_job=False（聚合 to_dict(RunResult)）：**不嵌** def——def 唯一地活在同一 dict 的 run_meta.jobs[]
      里（三层切分：definition 层）；jobs[] 的这一项只背判定 + **顶层 `scope_id` 作 join key**（消费端按它对到
      run_meta.jobs[] 里的定义）。这样整 RunResult 序列化时同一批 Job 不出现两份（normalize）。

    即：顶层 scope_id 仅在【聚合形态】出现（join key，结构必需）；【自包含形态】顶层无 def 字段、全在 `job` 里。
    """
    d: dict = {}
    if include_job:
        d["job"] = job_to_dict(jr.job)   # 自包含：def 真值全在此，顶层不再抄
    else:
        d["scope_id"] = jr.scope_id      # 聚合：唯一的顶层 def 字段就是 join key（from_dict 据此 join run_meta）
    d.update({
        "status": jr.status.value,
        "duration_ms": jr.duration_ms,
        "total_tokens": jr.total_tokens,
        "total_time_worked_s": jr.total_time_worked_s,
        "session_id": jr.session_id,
        "error_type": jr.error_type,
        "message": jr.message,
        **_device_keys(jr.sessions, jr.device_observed_s, jr.device_observed_missing),
        "report_refs": [ref_to_dict(rr) for rr in jr.report_refs],
        "scenarios": [
            {
                "scenario_id": sr.scenario_id,
                "status": sr.status.value,
                "duration_ms": sr.duration_ms,
                "report_refs": [ref_to_dict(rr) for rr in sr.report_refs],
                "steps": [
                    {
                        "index": st.index,
                        "status": st.status.value,
                        "duration_ms": st.duration_ms,
                        "votes": ({"yes": st.votes.yes, "total": st.votes.total} if st.votes else None),
                        "error_type": st.error_type,
                        "message": st.message,  # step 级失败原因原文（ADR 0042 决策三）
                        "report_refs": [ref_to_dict(rr) for rr in st.report_refs],  # step 级产物：两引擎的 kind=evidence + Nova 的 kind=trajectory（ADR 0042 决策一 / 0027）
                        "shortcircuited": st.shortcircuited,  # scope 内短路标记（ADR 0031 决定六）
                    }
                    for st in sr.steps
                ],
            }
            for sr in jr.scenarios
        ],
    })
    return d


def job_result_from_dict(d: dict, *, job: Job | None = None) -> JobResult:
    """dict → JobResult（ResultStore 读单 job 用）。

    definition 来源（二选一，对应 job_result_to_dict 的两种形态）：
    - 自包含形态：dict 内嵌 `job` → 直接重建（ResultStore 单 job 文件走这条）。
    - 聚合形态：dict 无 `job`，由调用方经 `job=` 传入（按顶层 scope_id 从运行定义里找到的那个 Job）。
    顶层 scope_id 仅在【聚合形态】出现、是 join key（非 def 来源）；【自包含形态】顶层无 def 字段。
    """
    from gherkai_core.model import ScenarioResult  # 局部 import 避免顶层顺序耦合

    if job is None:
        job = job_from_dict(d["job"])  # 自包含形态：从嵌套 def 重建

    return JobResult(
        job=job,
        status=Status(d["status"]),
        scenarios=[
            ScenarioResult(
                scenario_id=s["scenario_id"],
                status=_detail_status(s["status"]),
                duration_ms=s.get("duration_ms"),
                report_refs=tuple(_ref_from_dict(r) for r in s.get("report_refs", [])),
                steps=[
                    StepResult(
                        index=st["index"],
                        status=_detail_status(st["status"]),
                        duration_ms=st.get("duration_ms"),
                        votes=_votes_from_dict(st.get("votes")),
                        error_type=st.get("error_type"),
                        # 下面三个明细键缺键时各取 StepResult 的内存默认值（ADR 0031 决定六「判定结果读端对三个明细键的缺省」条）：
                        # 这三个是判定明细的可省键，不走运行定义的必有键规则：缺键只表示这一步没有这项明细、不改变判定；index 与 status 缺键即读失败
                        message=st.get("message"),  # step 级失败原因原文（ADR 0042 决策三），缺键取 None
                        report_refs=tuple(_ref_from_dict(r) for r in st.get("report_refs", [])),  # step 级产物，缺键按空列表读
                        shortcircuited=st.get("shortcircuited", False),  # scope 内短路标记，缺键取 False
                    )
                    for st in s.get("steps", [])
                ],
            )
            # scenarios 是判定轴上的键，必有：缺键读不出（KeyError），不拿空列表兜底（ADR 0037 决策 7「读的一方」）
            for s in d["scenarios"]
        ],
        session_id=d.get("session_id"),
        total_tokens=d.get("total_tokens"),
        total_time_worked_s=d.get("total_time_worked_s"),
        duration_ms=d.get("duration_ms"),
        report_refs=tuple(_ref_from_dict(r) for r in d.get("report_refs", [])),
        error_type=d.get("error_type"),
        message=d.get("message"),
        # 会话记录与计量（ADR 0051 决策 4、7）：写端按 `_device_keys` 的出现条件省键，读端缺键取空列表与 None；
        # 没有会话记录的桌面 job 三个键都不出现，带会话记录的桌面 job 只出现 sessions
        sessions=[_session_from_dict(s) for s in d.get("sessions", [])],
        device_observed_s=d.get("device_observed_s"),
        device_observed_missing=d.get("device_observed_missing"),
    )


def job_result_from_json(data: bytes) -> JobResult:
    """存下的一份判定明细的字节 → JobResult（两个判定存储读单 job 用，自包含形态，见 `job_result_from_dict`）。

    两个判定存储都把读到的字节原样交来，解码与解析都在这里：先按 UTF-8 严格解码，再按标准 JSON 读（`wire.read_record_json`，ADR 0037
    决策 7「读的一方」的「标准 JSON」条）。读不成抛 ValueError，说明照实写是哪一种：不是 UTF-8 编码的文本；文法不对或有 NaN 一类
    字面量的说判定明细不是合法的 JSON；文法合法而读不成的三种（读成无穷的数字、不成对的代理项、超出可读范围的整数）各说各的。这句说明
    经处置（settle-runs 说明报告为什么没有生成）到使用方终端，解码器与解析器的报错原文留在异常链上、不进说明。形态不对时的异常照
    `job_result_from_dict`。"""
    from gherkai_core.wire import UnreadableJsonValue, read_record_json
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ValueError("判定明细不是 UTF-8 编码的文本") from e
    try:
        d = read_record_json(text)
    except UnreadableJsonValue as e:
        raise ValueError(f"判定明细里{e}") from e
    except ValueError as e:
        raise ValueError("判定明细不是合法的 JSON") from e
    return job_result_from_dict(d)


def _job_outcome_to_dict(o: JobOutcome) -> dict:
    """run 结果里一个 job 的 dict：状态取运行态（ADR 0030 决定三「状态的权威是运行态」条）。有判定明细的项在 scope_id 与 status 之后带
    明细的其余各键（聚合形态，同 `job_result_to_dict(include_job=False)`）；没有明细的项（由结束写结束的 job）只有 scope_id、status
    与运行态里的 job 级说明 message 三个键，message 没有时为 null。"""
    if o.detail is None:
        return {"scope_id": o.scope_id, "status": o.status.value, "message": o.state.message}
    d = job_result_to_dict(o.detail, include_job=False)
    d["status"] = o.status.value  # 键序不变（scope_id、status 在前），值取运行态
    return d


def to_dict(result: RunResult) -> dict:
    """RunResult → 朴素 dict（机器可读：`run --json` 与报告 manifest 消费）。只有写端：它是输出形态，不往回读（见模块头）。

    normalize（ADR 0016 三层切分）：definition 只在 run_meta.jobs[] 序列化一次；jobs[] 按运行定义的次序列出全部 job、经 scope_id
    引 def。run 级与各 job 的 status 与 message 取运行态；有判定明细的 job 另带明细各键，没有的只带 job 级说明。
    """
    return {
        "run_id": result.run_id,         # 便利：消费端/manifest 直读（经 property，真值在 run_meta）
        "run_meta": run_meta_to_dict(result.run_meta),
        "status": result.status.value,
        "message": result.message,  # run 级说明（结束的原因，取自运行态，ADR 0031 决定三「结束写」小节）：键恒在，没有时为 null
        "duration_ms": result.duration_ms,
        "total_tokens": result.total_tokens,
        "total_time_worked_s": result.total_time_worked_s,
        # 设备计量的 run 级合计（ADR 0051 决策 7）：run 里没有设备 job 时省键
        **({"device_observed_s": result.device_observed_s, "device_observed_missing": result.device_observed_missing}
           if result.device_observed_s is not None or result.device_observed_missing is not None else {}),
        "jobs": [_job_outcome_to_dict(o) for o in result.jobs],
    }


# ============================================================================
# definition 信封 RunMeta + 控制面 RunState ↔ dict（RunStore 落盘，ADR 0016）
# ============================================================================


def run_meta_to_dict(meta: RunMeta) -> dict:
    """RunMeta → dict（run_meta.json；云端提交记录把它拆成两份：去掉 `jobs` 之后的部分是头的 meta_json，`jobs` 整份是 jobs 对象，
    见 `DynamoDBRunStore.create_run`）。必有键恒写、不适用写 null（ADR 0037 决策 7「运行定义的必有键与 null」）：
    序列化层忠实往返、不替语义层把关（0 的 max_concurrency、空串的 steps_dir、空 dict 的 worker_task_defs 都原样落）。"""
    return {
        "schema_version": RUN_RECORD_FORMAT_VERSION,
        "cli_version": meta.cli_version,  # 只记不比（ADR 0037 决策 7）
        "worker_protocol_version": meta.worker_protocol_version,  # 后端的闸与 explain 的补取拿它比（ADR 0037 决策 7）；恒为整数
        "run_id": meta.run_id,
        "created_at": meta.created_at,
        "deadline_at": meta.deadline_at,  # 运行期限（ADR 0054 决策二）；云端另摊成 META 条目的顶层属性
        "jobs": [job_to_dict(j) for j in meta.jobs],
        # extra_http_headers（ADR 0035 决策 4）：落盘存 dict 形式（可读）、**键序在写端规范化**（sorted）——规范化归写端、读端原样
        # 保序，from_dict 才是 to_dict 的忠实逆。判真而非 `is not None`：空表与 None 语义合一（都是「不注入额外头」），一律写 null，
        # 别落个 {} 让读端再把 `()` 悄悄变形（往返不恒等）。
        "extra_http_headers": dict(sorted(meta.extra_http_headers)) if meta.extra_http_headers else None,
        "max_concurrency": meta.max_concurrency,  # ADR 0034 机制四；None 表示提交侧没有给（推进器按各自口径回落）
        "steps_dir": meta.steps_dir,  # ADR 0037 决策 4；None 表示无使用方 step（云端后端恒 None）
        "worker_variant": meta.worker_variant,  # ADR 0038；本机后端 None。两者各自独立，序列化层不做「有 A 必有 B」的把关
        "worker_task_defs": dict(meta.worker_task_defs) if meta.worker_task_defs is not None else None,
        "session_warmup_url": meta.session_warmup_url,  # ADR 0051 决策 13；不经隧道为 None
    }


def instant_from_iso(v) -> datetime:
    """记录里的时刻（ISO 串）→ 带时区的 datetime，墙钟时刻在 core 里的类型（见 `run_deadline` 模块头）。

    不是字符串、读不出时刻或不带时区都抛 ValueError：不带时区的时刻在别的机器上比较会差出时区偏移，与带时区的 datetime 比较时
    Python 也只会抛 TypeError。读运行期限的定义校验与执行方比较时刻共用这一处解析，不各写一份。"""
    if not isinstance(v, str):
        raise ValueError(f"时刻须为 ISO 字符串，现为 {v!r}")
    t = datetime.fromisoformat(v)
    if t.tzinfo is None:
        raise ValueError(f"时刻须带时区，现为 {v!r}")
    return t


def instant_to_iso(t: datetime) -> str:
    """带时区的 datetime → 记录里的写法：UTC 的 ISO 串，与组合根写时间戳的形态（`compose.now_iso`）相同，同一份运行态里的各个时刻
    不会混两种写法。不带时区即抛 ValueError（无从换算成 UTC）。"""
    if t.tzinfo is None:
        raise ValueError(f"时刻须带时区，现为 {t!r}")
    return t.astimezone(timezone.utc).isoformat()


def _deadline_at_from_dict(d: dict) -> str:
    """读运行期限（ADR 0054 决策二）：键必须在，值必须是带时区的 ISO 时刻，由它推出的时刻在可表示的范围之内（取法在
    `run_deadline.deadline_from_iso`）。每个 run 都有期限，没有「不适用写 null」的情形，null 与读不出时刻的值都是定义违约，与空预算同一
    处理；在读 definition 这一处拒绝，执行方拿到的期限恒可比较、拿来推算也不会越界。

    `run_deadline` 在模块顶部导入本模块，这里在函数里导入它。"""
    from gherkai_core.run_deadline import deadline_from_iso

    v = _require(d, "deadline_at", "run_meta")
    try:
        deadline_from_iso(v)
    except ValueError:
        from gherkai_core.errors import DefinitionContractError
        raise DefinitionContractError(
            f"definition 里 run_meta 的 deadline_at 须为带时区的 ISO 时刻，且在可表示的时刻范围之内（现为 {v!r}）") from None
    return v


def _max_concurrency_from_dict(d: dict) -> int | None:
    """run_meta 的 max_concurrency：整数或 null（bool 是 int 的子类，同样不接受）。推进器拿它与并发上限比较、按它决定这一步认领
    几个 job，别的类型到那里才以 TypeError 出错，认不出是定义违约；所以在读 definition 时拒绝。取值范围不在这里把关（见
    run_meta_to_dict 的说明）。"""
    v = _require(d, "max_concurrency", "run_meta")
    if v is not None and (isinstance(v, bool) or not isinstance(v, int)):
        from gherkai_core.errors import DefinitionContractError
        raise DefinitionContractError(f"definition 里 run_meta 的 max_concurrency 须为整数或 null（现为 {v!r}）")
    return v


def _worker_protocol_version_from_dict(d: dict) -> int:
    """run_meta 的 worker_protocol_version：必须是整数（bool 是 int 的子类，同样不接受）。它没有「不适用」的情形，null 与缺键一样是
    定义违约，不读作 0：0 在协议版本上没有定义，读作 0 会把形态不对的记录说成协议版本不同（ADR 0037 决策 7 总则 1）。核在读整份
    definition 的这一处，读它的各入口（后端的闸、explain、处置）对同一份定义得出同一结论；拿值与本方比的是调用方。"""
    v = _require(d, "worker_protocol_version", "run_meta")
    if isinstance(v, bool) or not isinstance(v, int):
        from gherkai_core.errors import DefinitionContractError
        raise DefinitionContractError(f"definition 里 run_meta 的 worker_protocol_version 须为整数（现为 {v!r}）")
    return v


def run_meta_from_dict(d: dict) -> RunMeta:
    """dict → RunMeta。第一步核 run 记录格式版本（不等于本读端的即抛 UnsupportedDefinitionSchema），其后每个键都必须在（缺键是定义违约）。"""
    require_definition_schema(d)
    hdrs = _require(d, "extra_http_headers", "run_meta")
    wtd = _require(d, "worker_task_defs", "run_meta")
    return RunMeta(
        run_id=_require(d, "run_id", "run_meta"),
        created_at=_require(d, "created_at", "run_meta"),
        deadline_at=_deadline_at_from_dict(d),
        worker_protocol_version=_worker_protocol_version_from_dict(d),
        jobs=tuple(job_from_dict(j) for j in _require(d, "jobs", "run_meta")),
        extra_http_headers=tuple(hdrs.items()) if hdrs else None,  # 原样保序（键序已由写端规范化）；null 与空表都读回 None
        max_concurrency=_max_concurrency_from_dict(d),
        steps_dir=_require(d, "steps_dir", "run_meta"),
        worker_variant=_require(d, "worker_variant", "run_meta"),
        worker_task_defs=dict(wtd) if wtd is not None else None,  # dict 原样复制（键是 engine 名，值是 revision ARN）
        cli_version=_require(d, "cli_version", "run_meta"),
        session_warmup_url=_require(d, "session_warmup_url", "run_meta"),
    )


def run_state_to_dict(state: RunState) -> dict:
    """RunState → dict（run_state.json；DDB STATE 的各属性与它对齐）。运行态的形态（公共部分除外）归 run 记录格式版本
    `RUN_RECORD_FORMAT_VERSION` 管（ADR 0037 决策 7「三个号各管什么」）：这里写出的键（run 级与 job 条目的，含 omit-when-None 的那些）
    有改动时，按同一决策「加号的纪律」判要不要给它加号。"""
    # started_at/ended_at 用 omit-when-None：无值时（如 --no-report 下在内存里算出的运行态没有开始时刻、或还没结束的 run 没有结束
    # 时刻）写成永远的 "null" 是噪音（读者会当 bug）。键缺失语义（即未取时钟）比 null（即取了为空）更诚实；
    # 有值时（建 run 写下 started_at，使 run 成为终态的那次写同时写下 ended_at，ADR 0031 决定三；写序见 ADR 0030 决定三）键自然出现。
    # 读端（run_state_from_dict）把这几个可省键的缺键按缺省读（jobs 恒写，缺键读不出）；别的格式写出的记录，status、explain 与两个
    # 处置入口在读运行态之前由按 run 比记录格式版本的那一道检查挡下（ADR 0037 决策 7）。
    d: dict = {"run_id": state.run_id, "status": state.status.value}
    if state.started_at is not None:
        d["started_at"] = state.started_at
    if state.ended_at is not None:
        d["ended_at"] = state.ended_at
    # high_water_mark：仅无状态批量运行投影写时有值（ADR 0034 机制三）；同步 run 路径为 None。
    # omit-when-None（同 started_at/ended_at）：没有值时不写出，读端按缺省读。
    if state.high_water_mark is not None:
        d["high_water_mark"] = state.high_water_mark
    # run 级说明：结束的原因（ADR 0031 决定三「结束写」小节的说明表；读不到可用运行定义的几种原因见 ADR 0037 决策 7）；
    # job 都由执行结果结束的 run 没有它。omit-when-None
    if state.message is not None:
        d["message"] = state.message
    d["claim_count"] = state.claim_count  # 认领计数（ADR 0034 机制三「run 级状态只进不退」条①）：恒写，建 run 时即为 0
    # state.jobs 是 Map（scope_id → JobState，ADR 0030）：落盘 JSON 是 list，读端按 scope_id 重建 Map。
    # 必须 .values() 迭代——直接 `for js in state.jobs` 会迭代 dict 的 key（str）、js.scope_id 即 AttributeError。
    d["jobs"] = [
        {"scope_id": js.scope_id, "status": js.status.value, "session_id": js.session_id,
         **({"claimed_at": js.claimed_at} if js.claimed_at is not None else {}),  # omit-when-None（ADR 0034 job timeout）
         # 点名的标识，只在终态点名了一份明细时出现，omit-when-None（ADR 0030 决定三「点名」条）
         **({"result_id": js.result_id} if js.result_id is not None else {}),
         **({"message": js.message} if js.message is not None else {})}  # job 级说明，omit-when-None（ADR 0030 决定五）
        for js in state.jobs.values()
    ]
    return d


def _integral(value) -> int | None:
    """整数值的数 → int：本机读回的 int 与云端数值属性读回的 Decimal（须有限且是整数值）都收；bool、别的类型与带小数的值为 None。"""
    from decimal import Decimal

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, Decimal) and value.is_finite() and value == value.to_integral_value():
        return int(value)
    return None


def state_integer(raw: dict, key: str, *, missing: int | None) -> int | None:
    """运行态里两端都写的两个整数属性（认领计数 `claim_count`、高水位 `high_water_mark`）的读法。两个 run store 按本格式解析运行态时
    共用这一处，同一条记录在两端读得出与读不出相同（ADR 0041 决策七「云端实现」条末）：没有这个属性取 `missing`；有则须为整数值的数
    （见 `_integral`），转成 int；bool、字符串、null 与带小数的值抛 ValueError。说明与 `state_string` 同一种写法，只点名字段与规则，
    不写读到的值与它在解释器里的类型：这一句经 `status`、`explain` 到使用方终端（ADR 0039），云端读回的数值是 Decimal，照写会带出
    解释器内部的写法。"""
    if key not in raw:
        return missing
    value = _integral(raw[key])
    if value is None:
        raise ValueError(f"运行态的 {key} 须为整数")
    return value


def state_string(raw: dict, key: str, *, owner: str = "运行态", required: bool = False) -> str | None:
    """运行态里字符串属性的读法，按模型的声明核类型：两个 run store 按本格式解析运行态（`run_state_from_raw`、`job_state_from_entry`）与
    列举只经公共部分读的行（`_common_view`）都经这一处，同一条记录在两端读得出与读不出相同（ADR 0041 决策七「云端实现」条末）。

    `required` 的属性（run 标识、本机 job 条目里的 scope_id）缺席、为 null 与别的非字符串值都不合；可省的属性缺席或为 null 读作 None，
    空串照原样读出。不合即抛 ValueError，说明由 `owner`（这个属性属于哪一项）与属性名点明是哪个字段，缺席与类型不对各一句，不写读到的
    值在解释器里是哪种类型，也不带解释器的报错原文：这一句经 `status`、`explain` 到使用方终端（ADR 0039）。"""
    if key not in raw:
        if required:
            raise ValueError(f"{owner}的 {key} 缺失")
        return None
    value = raw[key]
    if value is None and not required:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{owner}的 {key} 须为字符串")
    return value


def job_state_from_entry(scope_id: str, entry: dict) -> JobState:
    """运行态里一个 job 条目 → JobState，两个 run store 按本格式解析运行态时经这一处（`run_state_from_raw`）：本机 jobs 列表里的一项
    （scope_id 取自条目，已按 `state_string` 核过），云端 jobs Map 里的一项（scope_id 是 Map 的键，条目里没有这一项）。状态须为认得的取值
    （`_status_of`），其余属性按 JobState 的声明核类型（`state_string`）；不合即抛 ValueError，说明点名这个 job 与不合的那一项，属「读不出」
    的口径（`UNREADABLE_RECORD_ERRORS`）。"""
    owner = f"运行态里 job {scope_id} "
    status = _status_of(entry)
    if status is None:
        raise ValueError(f"{owner}的状态缺失或不是认得的状态值")
    return JobState(scope_id=scope_id, status=status,
                    session_id=state_string(entry, "session_id", owner=owner),
                    claimed_at=state_string(entry, "claimed_at", owner=owner),
                    result_id=state_string(entry, "result_id", owner=owner),
                    message=state_string(entry, "message", owner=owner))


# run 级状态读不出时的说明：公共部分的解析（`common_run_status`）与按本格式的完整解析（`run_state_from_raw`）同用这一句。
_RUN_STATUS_UNREADABLE: Final = "run 级状态缺失或不是认得的状态值"


def _status_of(raw: dict) -> Status | None:
    """记录里的一个状态值（run 级的，或一个 job 条目的 `status`）：是七个取值之一的字符串即给出对应的 Status，缺失或别的值为 None。
    公共部分的解析与按本格式的完整解析同用这一处，一个状态值认不认得只有一套判据；说明由调用方按自己读的是哪一项给出，不带解释器
    或枚举的报错原文（ADR 0039）。"""
    value = raw.get("status")
    if not isinstance(value, str) or value not in COMMON_STATUS_VALUES:
        return None
    return Status(value)


# 运行态的 jobs 缺失或不是约定的容器形态时的说明：公共部分的解析（`_common_job_statuses`）与按本格式的完整解析（`run_state_from_raw`）
# 同用这一句。它经 `status`、`explain` 到使用方终端（ADR 0039），只点名读不出的那一项，不带解释器的报错原文。
_JOBS_NOT_WELL_FORMED: Final = "job 清单缺失或形态不对"


def _state_job_entries(raw: dict, *, cloud: bool) -> Iterator[tuple[str, dict]]:
    """按本格式完整解析时 jobs 的各条目，依次给出（scope_id, 条目）。jobs 是判定轴上的键、恒写：缺失或不是约定的容器形态（本机是对象的
    列表，云端是以 scope_id 为键、值为对象的 Map），在给出第一项之前抛 ValueError（`_JOBS_NOT_WELL_FORMED`），不读成空（读成空会让结束写
    把这个 run 记成 passed，ADR 0037 决策 7「读的一方」）。本机条目的 scope_id 按 `state_string` 核，云端的是 Map 的键。"""
    jobs = raw.get("jobs")
    if cloud:
        if not isinstance(jobs, dict) or not all(isinstance(entry, dict) for entry in jobs.values()):
            raise ValueError(_JOBS_NOT_WELL_FORMED)
        yield from jobs.items()
        return
    if not isinstance(jobs, list) or not all(isinstance(entry, dict) for entry in jobs):
        raise ValueError(_JOBS_NOT_WELL_FORMED)
    for entry in jobs:
        yield state_string(entry, "scope_id", owner="运行态里 job 条目", required=True), entry


def run_state_from_raw(raw: dict, *, cloud: bool) -> RunState:
    """按本格式完整解析一份运行态 → RunState，两个 run store 都经这一处（本机 `run_state_from_dict`，云端 `ddb._run_state_from_item`）；
    `raw` 是本机 run_state.json 解析出的对象（`cloud` 为 False）或云端的 STATE 条目（`cloud` 为 True），调用方都已按公共部分解析过它。
    jobs 的容器形态在这里核（`_state_job_entries`），每个条目经 `job_state_from_entry`，内存模型里是以 scope_id 为键的 Map（ADR 0030）。run 标识、起止时刻与 run 级说明按 RunState 的声明核类型（`state_string`），两个整数属性经
    `state_integer`；不合即抛「读不出」口径之内的异常。"""
    jobs = {scope_id: job_state_from_entry(scope_id, entry) for scope_id, entry in _state_job_entries(raw, cloud=cloud)}
    status = _status_of(raw)
    if status is None:
        raise ValueError(_RUN_STATUS_UNREADABLE)
    return RunState(
        run_id=state_string(raw, "run_id", required=True),
        status=status,
        jobs=jobs,
        started_at=state_string(raw, "started_at"),
        ended_at=state_string(raw, "ended_at"),
        # 没有值时不写出：缺键读作 None（ADR 0034 机制三）
        high_water_mark=state_integer(raw, "high_water_mark", missing=None),
        message=state_string(raw, "message"),
        claim_count=state_integer(raw, "claim_count", missing=0),  # 缺键读作 0（ADR 0034 机制三「run 级状态只进不退」条①）
    )


def run_state_from_dict(d: dict) -> RunState:
    """run_state.json 的内容 → RunState（本机按本格式的完整解析）。JSON 里 jobs 是 list，读回时按 scope_id 重建 Map；判据见
    `run_state_from_raw`。"""
    return run_state_from_raw(d, cloud=False)


# run_state.json 里属于 RunState 模型的顶层键：`run_state_to_dict` 与 `run_state_from_dict` 读写的就是这些键，单一事实源在此。本机 run store 的每个写入口把文件里
# 不在这个集合里的顶层键（建 run 时写下的附加键，如后台执行标记）原样带回（ADR 0030 决定四「改写运行态时原样保留不认识的部分」条）。模型加键时同步加在这里：漏加的
# 键取值为空、不落键时，文件里的旧值会被当成附加键带回。测试比对这个集合与 run_state_to_dict 的产物。这里的键有改动时，
# 按 `RUN_RECORD_FORMAT_VERSION` 那里的注释判要不要加号（它也管运行态除公共部分之外的形态）。
RUN_STATE_KEYS = frozenset({
    "run_id", "status", "started_at", "ended_at", "high_water_mark", "message", "claim_count", "jobs"})

# run_state.json 里每个 job 条目属于 JobState 模型的键，与上面的顶层键集同一处登记（ADR 0030 决定四「改写运行态时原样保留不认识的
# 部分」条）：本机 run store 的每个写入口按 scope_id 把读到的条目里不在这个集合里的键带回，同名时以模型为准；云端 adapter 整体替换
# jobs 时据它分出读到的条目里不认识的属性（云端条目以 scope_id 为 Map 的键，条目里没有 scope_id 这一项）。模型加键时同步加在这里，
# 理由与上一个集合相同；测试比对它与 JobState 的字段集、与 run_state_to_dict 写出的条目键集。
JOB_STATE_KEYS = frozenset({"scope_id", "status", "session_id", "claimed_at", "result_id", "message"})


# 一份记录「读不出」的口径：读到了内容而解析不了时，上面各读端抛出的异常类别（JSON 损坏或编码不对、形态违约与定义违约、记录格式
# 版本不同、状态值不是认得的取值、字段类型不对）。读取本身的失败（OSError）不在其内，那是读不到这个后端。列举 run（两个 adapter）与处置
# 判断运行态、提交记录读不读得出都按它，口径只在这一处登记（ADR 0041 决策七、ADR 0054 决策六）。
UNREADABLE_RECORD_ERRORS: Final = (ValueError, KeyError, TypeError, AttributeError)


# ============================================================================
# 运行态的公共部分（ADR 0037 决策 7「运行态的公共部分」，跨版本不变的约定）：两个 run store 的列举与云端后端各入口的闸共用这里的
# 一处解析；解析的先后与核哪几项见 ADR 0041 决策七「云端实现」条末
# ============================================================================

# 公共部分里状态的七个取值：任何格式都不新增、不改名、不改含义，其中 pending 与 running 表示未结束。公共部分按字符串核它们，不经本格式
# 的模型；测试钉住这两个集合与 ADR 列出的取值相同。
COMMON_STATUS_VALUES: Final = frozenset(s.value for s in Status)
UNFINISHED_STATUS_VALUES: Final = frozenset({Status.PENDING.value, Status.RUNNING.value})

# 云端 STATE 条目里写入序号的属性名（ADR 0030 决定六「STATE item 带写入序号」条）。它属云端的公共部分：公共部分的解析在这里核它的形态，
# DDB adapter 的各写入口按它加一与设条件（`ddb._write_seq_increment`）。本机的运行态没有它。
WRITE_SEQ_KEY: Final = "write_seq"


class CommonPartUnreadable(ValueError):
    """运行态的公共部分读不出。`what` 是读不出的那一项（名词短语），调用方拼进自己的说明；它属 `UNREADABLE_RECORD_ERRORS` 的口径。"""

    def __init__(self, what: str) -> None:
        super().__init__(what)
        self.what = what


def write_seq_of(item: dict) -> int | None:
    """云端 STATE 条目里的写入序号：没有这个属性为 None；有则须为整数值的数（见 `_integral`），否则抛 `CommonPartUnreadable`。属性在而
    值为 null（DynamoDB 的 NULL 类型，读回同样是 None）按读不出处理、不当作缺属性：对一个在而为 null 的属性，整体替换 jobs 时「仍没有
    这个属性」的条件永不成立，当作缺属性只会重读到次数用尽，把读不出的记录报成写入竞争。公共部分的解析与 DDB adapter 整体替换 jobs 的
    三个写入口共用这一种读法。"""
    if WRITE_SEQ_KEY not in item:
        return None
    seq = _integral(item[WRITE_SEQ_KEY])
    if seq is None:
        raise CommonPartUnreadable("写入序号不是整数")
    return seq


def _common_job_statuses(raw: dict, *, cloud: bool) -> dict[str, Status]:
    """公共部分里各 job 的状态，按 scope_id：本机的 jobs 是列表、每项是带字符串 scope_id 的对象；云端的是以 scope_id 为键的 Map、每项是
    对象。每项的 status 须为七个取值之一。容器或条目的形态不对、某项的状态读不出，抛 `CommonPartUnreadable`；条目里的其余属性不理会。"""
    jobs = raw.get("jobs")
    if cloud:
        if not isinstance(jobs, dict):
            raise CommonPartUnreadable(_JOBS_NOT_WELL_FORMED)
        entries = list(jobs.items())
    else:
        if not isinstance(jobs, list) or not all(isinstance(e, dict) and isinstance(e.get("scope_id"), str) for e in jobs):
            raise CommonPartUnreadable(_JOBS_NOT_WELL_FORMED)
        entries = [(e["scope_id"], e) for e in jobs]
    statuses: dict[str, Status] = {}
    for scope_id, entry in entries:
        status = _status_of(entry) if isinstance(entry, dict) else None
        if status is None:
            raise CommonPartUnreadable("某个 job 的状态缺失或不是认得的状态值")
        statuses[scope_id] = status
    return statuses


def common_run_status(raw, *, cloud: bool) -> Status:
    """按运行态的公共部分解析一份运行态，返回 run 级状态；读不出抛 `CommonPartUnreadable`。两个 run store 的列举、按标识读运行态的两种
    读法（`full_run_state`、`run_state_read`）、各条件写入口判断 run 是否已结束，以及云端后端各入口的闸（DDB adapter 的
    `read_state_common` 与结束写的 error 变体）都经这一处，一套判据。`raw` 是本机 run_state.json 解析出的值（`cloud` 为 False），或
    云端的 STATE 条目（`cloud` 为 True）。

    先后：先读 run 级状态，不是七个取值之一即读不出，这条记录没有状态可归；已是终态的到此为止，不核 jobs 与写入序号（run 是否结束只看
    run 级状态）；未结束的再核 jobs 的容器形态与各 job 的状态值（`_common_job_statuses`），云端另核写入序号的形态（`write_seq_of`），
    后端的闸与结束写要用它们，任何一项不合同样读不出。只解析结构与状态：起止时刻与说明的类型由按本格式的完整解析与列举只经公共部分读
    的行另核（`state_string`）；条目与顶层里的其余属性（云端的认领标记、别的格式的属性）不理会；云端的状态分组不核，它只供索引查询。"""
    if not isinstance(raw, dict):
        raise CommonPartUnreadable("运行态不是对象")
    status = _status_of(raw)
    if status is None:
        raise CommonPartUnreadable(_RUN_STATUS_UNREADABLE)
    if status.value in UNFINISHED_STATUS_VALUES:
        _common_job_statuses(raw, cloud=cloud)
        if cloud:
            write_seq_of(raw)
    return status


def listed_status(raw, *, cloud: bool) -> Status | None:
    """列举时一行的 run 级状态（`RunListing.status`）：公共部分读得出即它的 run 级状态（`common_run_status`），读不出为 None。清单的成员
    与不给 run 标识的处置的范围都按它定（ADR 0041 决策七「本机与云端的不对称」、ADR 0054 决策八）。"""
    try:
        return common_run_status(raw, cloud=cloud)
    except CommonPartUnreadable:
        return None


def full_run_state(raw, *, cloud: bool, parse: Callable[[dict], RunState]) -> RunState:
    """按标识读完整运行态的那一种读法（`RunStore.load_run_state`）。两个 run store 都经这一处，adapter 不各写一份。`raw` 同
    `common_run_status`；`parse` 是这个 run store 按本格式完整解析运行态的那一处（本机 `run_state_from_dict`，云端
    `ddb._run_state_from_item`）。

    先过公共部分的解析（`common_run_status`），读不出即抛它的 `CommonPartUnreadable`；再按本格式完整解析（每个字段按模型的声明核类型），
    解析不了即抛 `parse` 的原异常。公共部分读得出是完整解析读得出的前提：本格式解析得了而公共部分读不出的记录（如云端未结束的 run 的
    写入序号不是整数）同样读不出，所以显示完整运行态的命令（`status`、`explain`）、处置与执行方对同一条记录得出同一个读不出、同一句
    说明（ADR 0054 决策八「等待中的 status --wait」）。run 级状态已是终态的，公共部分不核 jobs 与写入序号，只有完整解析这一关。"""
    common_run_status(raw, cloud=cloud)
    return parse(raw)


def run_state_read(raw, *, cloud: bool, parse: Callable[[dict], RunState]) -> RunStateRead:
    """按标识读运行态、先按 run 级状态判断是否已结束的那一种读法（`RunStore.load_run_state_unless_finished`，结果的三种形态见
    `RunStateRead`）。两个 run store 都经这一处，adapter 不各写一份。`raw` 与 `parse` 同 `full_run_state`。

    先按公共部分读 run 级状态（`common_run_status`）：读不出即读不出；已是终态即已结束，不解析其余部分（ADR 0054 决策六末条）。未结束的
    再按本格式完整解析（`parse`），解析得了即读得出，否则读不出。读不出时带的原异常与 `full_run_state` 对同一条记录抛出的相同（公共部分
    读不出取公共部分的那一个，否则取完整解析的那一个），处置的说明与显示完整运行态的命令对这条记录说的一样。"""
    try:
        status = common_run_status(raw, cloud=cloud)
    except CommonPartUnreadable as exc:
        return RunStateRead(status=None, error=exc)
    if status.value not in UNFINISHED_STATUS_VALUES:
        return RunStateRead(status=status)
    try:
        return RunStateRead(status=status, state=parse(raw))
    except UNREADABLE_RECORD_ERRORS as exc:
        return RunStateRead(status=status, error=exc)


def _listing_detached(raw: dict) -> bool:
    """后台执行标记（ADR 0034 端到端 cloud 第 1b 步）：没有这一项为 False，有则须为布尔，否则抛 ValueError、这一行按无法读取显示。"""
    value = raw.get("detached", False)
    if not isinstance(value, bool):
        raise ValueError(f"运行态的 detached 须为布尔，现为 {type(value).__name__}")
    return value


def _common_view(run_id: str, raw: dict, status: Status, *, cloud: bool) -> RunState:
    """标出记录格式的行要显示的运行态，只取公共部分：run 级状态（已由 `common_run_status` 读出）、起止时刻、run 级说明与各 job 的状态。
    jobs 在这里对已结束的 run 同样要核：job 计数要用。起止时刻与说明是清单要显示的字段，类型与按本格式解析时同一处核（`state_string`），
    人读表格与 `list-runs --json` 都不会带出非字符串的值。条目的说明、认领计数与高水位不在其内，留空。"""
    jobs = _common_job_statuses(raw, cloud=cloud)
    return RunState(run_id=run_id, status=status, jobs={sid: JobState(scope_id=sid, status=st) for sid, st in jobs.items()},
                    started_at=state_string(raw, "started_at"), ended_at=state_string(raw, "ended_at"),
                    message=state_string(raw, "message"))


def listing_row(run_id: str, raw, status: Status | None, header: tuple[int, str | None] | None,
                deadline_at: datetime | None, *, cloud: bool, parse: Callable[[dict], RunState]) -> RunListing:
    """列举的一项（ADR 0041 决策七「core 端口」「写出版本的标记」「云端实现」条末）。两个 run store 的列举都经这一处判断一行读不读得出，
    adapter 不各写一份读法。

    `status` 是公共部分读出的 run 级状态（`listed_status`），为 None 时这一行没有状态可归，运行态与后台执行标记都为空。头里的记录格式
    版本与本机相同（`RUN_RECORD_FORMAT_VERSION`）的按本格式完整解析：`parse` 是这个 run store 按标识读运行态用的那一处（它按模型的声明
    核每个字段的类型，清单要显示的字段在其内），之后再核后台执行标记。头读不到或记录格式不同（标出记录格式的行）只经公共部分读
    （`_common_view`，要显示的字段按同一处核类型），没有后台执行标记。任何一步读不出（`UNREADABLE_RECORD_ERRORS`），运行态与后台执行
    标记都为空，这一行按无法读取显示；它的 `status` 照旧，成员按它定。"""
    state: RunState | None = None
    detached: bool | None = None
    if status is not None:
        try:
            if header is not None and header[0] == RUN_RECORD_FORMAT_VERSION:
                state, detached = parse(raw), _listing_detached(raw)
            else:
                state = _common_view(run_id, raw, status, cloud=cloud)
        except UNREADABLE_RECORD_ERRORS:
            state, detached = None, None
    return RunListing(run_id=run_id, status=status, state=state, detached=detached, header=header, deadline_at=deadline_at)


def listing_header(schema_version: int, cli_version) -> tuple[int, str | None]:
    """列举项的提交记录头部（记录格式版本, 写出版本），`schema_version` 已由读头的一方核为整数。写出版本不是字符串（含 null 与数值）时
    取 None，版本列显示「未知」、机读为 null；这不算读不到头（ADR 0041 决策七「写出版本的标记」：写出版本只用于说明，它的形态不决定
    一行能不能被查看）。不把数字转成版本串：写方只写字符串或 null，转出的串不对应任何一个版本。"""
    return schema_version, (cli_version if isinstance(cli_version, str) else None)


def listing_deadline(header: tuple[int, str | None] | None, raw) -> datetime | None:
    """只读头的两处读运行期限（列举 run 与 `status` 的期限提示和 `deadline_at` 键，ADR 0041 决策三、决策七「人读形态」「写出版本的
    标记」）：`header` 是同一份提交记录的头部（记录格式版本、写出版本），`raw` 是记录里 `deadline_at` 的原值。头读得到、记录格式与本机相同
    （`RUN_RECORD_FORMAT_VERSION`）时按 `run_deadline.deadline_from_iso` 解析，与读整份运行定义时的校验同一取法；头读不到、记录格式
    不同（期限只对同一格式的 run 读）、值缺失、不是带时区的合法时刻，或由它推出的时刻越出可表示的范围时为 None。期限在这两处只用于
    提示与展示，读不到不是错误，两个 adapter 共用这一处取法。"""
    from gherkai_core.run_deadline import deadline_from_iso  # 理由同 `_deadline_at_from_dict`

    if header is None or header[0] != RUN_RECORD_FORMAT_VERSION:
        return None
    try:
        return deadline_from_iso(raw)
    except ValueError:
        return None
