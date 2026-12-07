"""`--json` 字段契约的护栏（ADR 0041 决策五）：真渲染器出样例 → 递归收全部键名 → 逐个断言出现在
docs/internals/cli-json-contract.md 对应命令的那一节里（反引号包裹）。文档漏键即红——文档不靠人读维护，靠真值集对照（CLAUDE.md 文档纪律）。

按节核对而非全页：同名键在别的节写过（如 plan 的 `keywords`）不能替本节的漏写兜底。节间「形状同 `run --json`」式的引用
由 `SECTION_REFS` 显式登记放行。

list-workers 的样例要 moto，护栏放 deploy_aws/tests/test_workers.py，读同一份文档。
"""
from __future__ import annotations

import dataclasses
import json
import platform
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from gherkai_core import model as M
from gherkai_core.project import assemble_run_result
from gherkai_core.run_status import RUN_ENDINGS
from gherkai_core.serialize import run_state_to_dict
from gherkai_core.target import validate_job_definition
from gherkai_core.wire import WORKER_PROTOCOL_VERSION

from gherkai_cli import __main__ as m
from gherkai_cli import render
from gherkai_cli.config import DevicePlatformConfig, DevicesConfig, ProjectConfig
from gherkai_cli.device_selection import build_device_request, resolve_device_selection
from gherkai_runtime import compose

from _backend_data_versions import stub_backend_data_versions
from _exits import cli_exit, installed_as, json_doc

DOC = Path(__file__).resolve().parents[2] / "docs" / "internals" / "cli-json-contract.md"

# 节引用白名单：契约页对与另一节形状相同的子结构只写一处，本节写一句「形状同 …」指过去（不复制表格，免得两处各自漂移）。
# 外层键是被核对的节，内层键是样例里的键名、值是该键**以下**各键另可在哪一节里找到（在本节写出同样算数；该键本身只在本节核对）。只登记文档里确有这句
# 引用的结构，删了引用句就该删这里的条目。
SECTION_REFS: dict[str, dict[str, str]] = {
    "plan": {"jobs": "run"},  # plan 一节：`jobs[]` 与 `run_meta.jobs[]` 结构相同
    # explain 一节：`sessions[]` 与 `report_refs[]` 的形状同 `run --json`；`steps[]` 的 `votes` 同 `run --json` 的 `steps[]`
    "explain": {"sessions": "run", "report_refs": "run", "votes": "run"},
}

def _resolution(engine: str, variant: str) -> compose.WorkerResolution:
    """`resolve_worker_variant` 替身给出的一个引擎的解析结果：记录里的协议版本与本命令行工具相同、能力对象是最小的一份。"""
    return compose.WorkerResolution(engine=engine, variant=variant, revision_arn=f"arn:{engine}:7", digest="sha256:0",
                                    worker_protocol_version=WORKER_PROTOCOL_VERSION,
                                    capabilities={"engine": engine, "targets": [{"device": "desktop", "ui_kinds": ["web"]}]},
                                    pushed_at="2026-09-08T00:00:00+00:00")


def _sections() -> dict[str, str]:
    """契约页按 `## ` 标题切节：键是标题里 `gherkai` 之后的命令名（`run`、`list-deterministic`、`deploy list-workers`…，
    到第一个占位、省略号或选项为止），值是该节全文（含其下的 `###` 子节）。第一个 `## ` 之前的头部与通则不属于任何命令。"""
    sections: dict[str, str] = {}
    for chunk in re.split(r"^## ", DOC.read_text(encoding="utf-8"), flags=re.M)[1:]:
        heading = chunk.partition("\n")[0]
        hit = re.match(r"`gherkai ([a-z][a-z-]*(?: [a-z][a-z-]*)*)", heading)
        assert hit, f"契约页的节标题应形如「`gherkai <命令> … --json`」，现为 {heading!r}：改标题，或改这里的切法"
        assert hit.group(1) not in sections, f"契约页有两节的命令名都是 {hit.group(1)!r}"
        sections[hit.group(1)] = chunk
    return sections


def _documented_keys(text: str) -> set[str]:
    """一段文档里以反引号写出的键名。合法书写形态：`key`、`a` / `b`（一格两个键）、`engines.<engine>.family`（取路径末段）、
    `jobs[]`（数组键，比对时去掉 `[]`）。"""
    keys = set()
    for token in re.findall(r"`([A-Za-z_][A-Za-z0-9_.<>/ \[\]]*?)`", text):
        for part in re.split(r"\s*/\s*", token):
            keys.add(part.split(".")[-1].rstrip("[]"))
    return keys


def _sample_keys(o, where: frozenset[str], *, refs: "dict[str, str]", opaque: "set[str]",
                 out: "set[tuple[str, frozenset[str]]] | None" = None) -> set[tuple[str, frozenset[str]]]:
    """递归收全部 dict 键名，每个键带上「可以在哪些节里找到它」（只取键名本身，不含路径——文档按键名解释）。

    where 起初只有本节；下钻经过 refs 里登记的键时，其下各键另可在被引用的节里找到。
    opaque 是「到这个键就停止下钻」的键名集（该键本身仍要文档化，它的子键不属本契约）：用于引擎原样透传的
    对象（explain 的 `args` / `result`，内部键随 SDK 漂移，ADR 0042 决策四）。**与 ignore 不同**：ignore 是
    「这个键名不用写进文档」，会连同名的真契约键一起放过；opaque 只切断该节点以下的递归。
    """
    out = set() if out is None else out
    if isinstance(o, dict):
        for k, v in o.items():
            out.add((k, where))
            if k not in opaque:
                _sample_keys(v, where | {refs[k]} if k in refs else where, refs=refs, opaque=opaque, out=out)
    elif isinstance(o, list):
        for v in o:
            _sample_keys(v, where, refs=refs, opaque=opaque, out=out)
    return out


def _assert_documented(sample, *, section: str, ignore: set[str] = frozenset(),
                       opaque: "set[str]" = frozenset()) -> None:
    """section 是契约页的节名（`_sections` 的键）；样例里的每个键只在本节与 `SECTION_REFS` 登记的被引用节里找。"""
    sections = _sections()
    refs = SECTION_REFS.get(section, {})
    documented = {name: _documented_keys(sections[name]) for name in {section, *refs.values()}}
    missing = sorted({k for k, where in _sample_keys(sample, frozenset({section}), refs=refs, opaque=opaque)
                      if k not in ignore and not any(k in documented[w] for w in where)})
    assert not missing, (f"[{section}] 这些键出现在真实输出里、契约页「{section}」一节没写：{missing}——改 "
                         "docs/internals/cli-json-contract.md 的对应节（与别节形状相同、只写引用句的结构登记进 SECTION_REFS）")


def _mk(cls, **kw):
    names = {f.name for f in dataclasses.fields(cls)}
    return cls(**{k: v for k, v in kw.items() if k in names})


_DF_ARN = "arn:aws:devicefarm:us-west-2:123456789012:session:p/s/00000"  # 真形状的会话 ARN：explain 才会给 console_url
_DF_PROJECT = "arn:aws:devicefarm:us-west-2:123456789012:project:p"
_DF_DEVICE = "arn:aws:devicefarm:us-west-2::device:ABCDEF0123456789"
_CONFIG = ProjectConfig(path=Path("/p/gherkai.toml"),
                        devices=DevicesConfig(platforms={"ios": DevicePlatformConfig(os_version="17")}))


def _device_selections() -> dict:
    """两个平台的设备选择，经真解析函数得出：Android 由选项指定一台（`arn`），iOS 由配置文件按系统版本挑选（`os_version`）——
    plan 的 `devices` 两种形态与设备请求的 `device_arn` / `os_version` 两个二选一键都进差集。"""
    return {"android": resolve_device_selection("android", flag_arn=_DF_DEVICE, env={}, config=_CONFIG),
            "ios": resolve_device_selection("ios", flag_arn=None, env={}, config=_CONFIG)}


_FAIL_FAST = RUN_ENDINGS["fail-fast"]  # 样例 run 因 fail-fast 结束：余下没有启动的那个 job 由结束写记 skipped、带说明


def _sample_run_result() -> M.RunResult:
    """把所有可选字段都填上（votes/cost/report_refs/argument 两种/extra headers/worker_variant/设备目标…），键才收得全。

    四个 job：桌面网页、Android 应用（应用条目五项齐全、设备请求指定一台）、iOS 网页（设备请求按系统版本挑选）各有判定明细，
    第四个桌面 job 没有启动、由结束写记 skipped（没有判定明细）；设备请求由 `build_device_request` 从设备选择合成，与 run / submit
    的组合根同一条路。结果经真组装函数从运行态与判定明细得出，与前台 `run` 输出 `--json` 时同一条路。"""
    steps = (M.Step(0, "Given", '打开 "https://x"'),
             M.Step(1, "When", "搜索", argument=M.StepArgument(kind="docString", content="c")),
             M.Step(2, "Then", "对吗", argument=M.StepArgument(kind="dataTable", rows=(("a", "b"),))))
    job = _mk(M.Job, scope_id="f.feature:3", scope_name="登录", engine="novaact",
              scenarios=(M.Scenario(id="f.feature:3", name="登录", steps=steps),), assertion_votes=3, timeout_s=300.0)
    sr = _mk(M.ScenarioResult, scenario_id="f.feature:3", status=M.Status.FAILED, duration_ms=12.0,
             report_refs=(M.ReportRef(kind="report", ref="file:///r.html", label="r"),), steps=[
                 _mk(M.StepResult, index=0, status=M.Status.PASSED, duration_ms=1.0),
                 _mk(M.StepResult, index=1, status=M.Status.FAILED, duration_ms=2.0, votes=M.Votes(yes=1, total=3),
                     error_type="assertion_failed", report_refs=(M.ReportRef(kind="trajectory", ref="file:///a.html", label="t"),)),
                 _mk(M.StepResult, index=2, status=M.Status.SKIPPED, shortcircuited=True)])
    jr = _mk(M.JobResult, job=job, status=M.Status.FAILED, scenarios=[sr], session_id="s", duration_ms=20.0,
             total_time_worked_s=3.5, total_tokens=120, error_type="timeout", message="m",
             report_refs=(M.ReportRef(kind="summary", ref="file:///s.json", label="summary"),))
    sel = _device_selections()
    # 设备 job（ADR 0051 决策 4、7）：三种 origin 的会话各一项、两个计量键、scope 级 error 后合成的 skipped（shortcircuited=False）
    dev_steps = (M.Step(0, "When", "点击登录"), M.Step(1, "Then", "对吗"))
    dev_job = _mk(M.Job, scope_id="d.feature:3", scope_name="设备", engine="midscene",
                  scenarios=(M.Scenario(id="d.feature:3", name="设备", steps=dev_steps),), timeout_s=1500.0,
                  target=M.Target(device="android", ui_kind="app",
                                  app=M.AppRef(alias="shop", app_id="com.example.shop", bucket="b",
                                               key="apps/shop.apk", sha256="0" * 64)),
                  device_request=build_device_request(sel["android"], project_arn=_DF_PROJECT, billing_method="METERED",
                                                      acquire_timeout_s=600.0))
    dev_sr = _mk(M.ScenarioResult, scenario_id="d.feature:3", status=M.Status.SKIPPED, steps=[
        _mk(M.StepResult, index=0, status=M.Status.SKIPPED, shortcircuited=False),
        _mk(M.StepResult, index=1, status=M.Status.SKIPPED, shortcircuited=False)])
    sessions = [_mk(M.SessionRecord, session_id=_DF_ARN, name="n-a", origin="created", release="confirmed", observed_s=10.0,
                    provider_minutes={"total": 1, "metered": 1, "unmetered": 0},
                    device={"platform": "android", "model": "Pixel 8", "osVersion": "14", "unit": "u"}),
                _mk(M.SessionRecord, session_id="arn:b", name="n-b", origin="discovered", release="unconfirmed", observed_s=None),
                _mk(M.SessionRecord, session_id=None, name="n-c", origin="attempted", release="unconfirmed")]
    dev_jr = _mk(M.JobResult, job=dev_job, status=M.Status.ERROR, scenarios=[dev_sr], session_id=_DF_ARN,
                 error_type="release_failed", message="m", sessions=sessions, device_observed_s=10.0, device_observed_missing=1)
    ios_steps = (M.Step(0, "Given", '"https://x"'), M.Step(1, "Then", "对吗"))
    ios_job = _mk(M.Job, scope_id="i.feature:3", scope_name="iOS 网页", engine="midscene",
                  scenarios=(M.Scenario(id="i.feature:3", name="iOS 网页", steps=ios_steps),), timeout_s=1500.0,
                  target=M.Target(device="ios", ui_kind="web"),
                  device_request=build_device_request(sel["ios"], project_arn=_DF_PROJECT, billing_method="UNMETERED",
                                                      acquire_timeout_s=600.0))
    ios_sr = _mk(M.ScenarioResult, scenario_id="i.feature:3", status=M.Status.PASSED, duration_ms=8.0, steps=[
        _mk(M.StepResult, index=0, status=M.Status.PASSED, duration_ms=3.0),
        _mk(M.StepResult, index=1, status=M.Status.PASSED, duration_ms=5.0, votes=M.Votes(yes=1, total=1))])
    ios_jr = _mk(M.JobResult, job=ios_job, status=M.Status.PASSED, scenarios=[ios_sr], session_id="arn:i", duration_ms=9.0,
                 sessions=[_mk(M.SessionRecord, session_id="arn:i", name="n-i", origin="created", release="confirmed",
                               observed_s=5.0)], device_observed_s=5.0, device_observed_missing=0)
    unstarted = _mk(M.Job, scope_id="s.feature:3", scope_name="没有启动", engine="midscene",
                    scenarios=(M.Scenario(id="s.feature:3", name="没有启动", steps=(M.Step(0, "Then", "对吗"),)),),
                    timeout_s=300.0)
    meta = _mk(M.RunMeta, run_id="r", created_at="t", deadline_at="2026-01-01T01:00:00+00:00",
               worker_protocol_version=WORKER_PROTOCOL_VERSION,
               jobs=(job, dev_job, ios_job, unstarted), max_concurrency=2, steps_dir="/p/steps",
               worker_variant="base", worker_task_defs={"novaact": "arn"}, extra_http_headers=(("X-Test", "y"),))
    claimed = "2026-01-01T00:00:01+00:00"
    state = M.RunState(
        run_id="r", status=M.Status.ERROR, started_at="2026-01-01T00:00:00+00:00", ended_at="2026-01-01T00:00:30+00:00",
        message=_FAIL_FAST.run_message,
        jobs={"f.feature:3": M.JobState("f.feature:3", M.Status.FAILED, session_id="s", claimed_at=claimed),
              "d.feature:3": M.JobState("d.feature:3", M.Status.ERROR, session_id=_DF_ARN, claimed_at=claimed),
              "i.feature:3": M.JobState("i.feature:3", M.Status.PASSED, session_id="arn:i", claimed_at=claimed),
              "s.feature:3": M.JobState("s.feature:3", M.Status.SKIPPED, message=_FAIL_FAST.skipped_message)})
    return assemble_run_result(meta, state, [jr, dev_jr, ios_jr], duration_ms=30.0)


def test_run_json_keys_are_documented():
    result = _sample_run_result()
    for j in result.run_meta.jobs:
        validate_job_definition(j)  # 样例是合法的 definition 形态（应用条目五项齐全、设备 job 带设备请求与墙钟预算）
    doc = render.to_dict(result)
    doc["artifacts"] = {**compose.local_artifact_locations("/tmp/x", "r"), "worker_log": "file:///tmp/w.log"}
    # 正向断言：样例里确实有远程访问会话与计量键（_mk 会悄悄丢掉 model 里还没有的字段，没有这条护栏会在空集上直接变绿）
    dev = next(j for j in doc["jobs"] if j["scope_id"] == "d.feature:3")
    assert {"sessions", "device_observed_s", "device_observed_missing"} <= set(dev) and len(dev["sessions"]) == 3
    assert {"device_observed_s", "device_observed_missing"} <= set(doc)
    assert "sessions" not in next(j for j in doc["jobs"] if j["scope_id"] == "f.feature:3")  # 没有会话记录的桌面 job 省键
    # 正向断言：样例里确实有没有判定明细的 job（由结束写结束），它的那一项也进差集
    assert next(j for j in doc["jobs"] if j["scope_id"] == "s.feature:3")["status"] == "skipped"
    # 正向断言：definition 里有设备目标的完整形态——应用条目五项、设备请求的两种二选一形态
    defs = {j["scope_id"]: j for j in doc["run_meta"]["jobs"]}
    assert set(defs["d.feature:3"]["target"]["app"]) == {"alias", "app_id", "bucket", "key", "sha256"}
    assert {"device_arn", "provider", "billing_method", "project_arn", "acquire_timeout_s"} <= set(defs["d.feature:3"]["device_request"])
    assert "os_version" in defs["i.feature:3"]["device_request"]
    # extra_http_headers / worker_task_defs 的**值**是用户自定键（请求头名 / 引擎名），不是契约键；provider_minutes 是服务商原形快照、
    # 对 core 不透明（ADR 0051 决策 7），到它为止不下钻
    _assert_documented(doc, section="run", ignore={"X-Test", "novaact"}, opaque={"provider_minutes", "device"})


def _run_top_level_row(key: str) -> str:
    """契约页 run 一节顶层那张表里 `key` 的那一行。契约页按键名逐节对照，而 run 一节的 job 表也写了 `status`、`message`、`jobs[]` 这些
    同名键，只靠差集照不出顶层行漏写或写错，这里单取顶层表。"""
    top_level = _sections()["run"].partition("`jobs[]` 每项")[0]
    row = next((ln for ln in top_level.splitlines() if ln.startswith(f"| `{key}` |")), None)
    assert row is not None, f"契约页 run 一节的顶层表没有 `{key}` 一行"
    return row


def test_run_json_top_level_message_is_always_present_and_documented_as_run_level():
    """run 级 `message`：顶层键恒在，取自运行态，没有时为 null；因 fail-fast 结束、有 job 没有启动的 run 带那一行说明表里的
    run 级说明（ADR 0031 决定三「结束写」小节，ADR 0041 决策三）。契约页顶层表另核：`message` 一行写明取自运行状态记录、键恒在。"""
    result = _sample_run_result()
    doc = render.to_dict(result)
    assert doc["message"] == _FAIL_FAST.run_message
    assert doc["status"] == result.state.status.value  # run 级状态同样取运行态
    finished = dataclasses.replace(result, state=dataclasses.replace(result.state, message=None))
    assert "message" in render.to_dict(finished) and render.to_dict(finished)["message"] is None
    row = _run_top_level_row("message")
    assert "取自运行状态记录" in row and "键恒在" in row


def test_run_json_lists_every_job_in_definition_order_and_jobs_without_detail_carry_three_keys():
    """`jobs[]` 按运行定义的次序列出全部 job；没有判定明细的 job（由结束写结束）只有 `scope_id`、`status`、`message` 三个键，
    三者取自运行态。契约页顶层表的 `jobs[]` 一行写明次序，job 表之前的那段写明两种形态。"""
    doc = render.to_dict(_sample_run_result())
    assert [j["scope_id"] for j in doc["jobs"]] == [j["scope_id"] for j in doc["run_meta"]["jobs"]]
    unstarted = next(j for j in doc["jobs"] if j["scope_id"] == "s.feature:3")
    assert unstarted == {"scope_id": "s.feature:3", "status": "skipped", "message": _FAIL_FAST.skipped_message}
    assert "按 `run_meta.jobs` 的次序" in _run_top_level_row("jobs[]")
    shapes = _sections()["run"].partition("`jobs[]` 每项")[2].partition("| 键 |")[0]  # job 表之前讲两种形态的那段
    assert "只有 `scope_id`、`status` 与 `message` 三个键" in shapes


def _plan_form(job: M.Job) -> M.Job:
    """definition 形态 → plan 形态：plan 不解析设备请求（恒 null），应用条目只有别名与包名（安装包在 run / submit 时才上传）。"""
    app = job.target.app
    target = job.target if app is None else dataclasses.replace(job.target, app=M.AppRef(alias=app.alias, app_id=app.app_id))
    return dataclasses.replace(job, target=target, device_request=None)


def test_plan_json_keys_are_documented():
    jobs = [_plan_form(j) for j in _sample_run_result().run_meta.jobs]
    dispatch = {("f.feature:3", "f.feature:3", 0): {"pattern": "p", "description": "d"},
                ("f.feature:3", "f.feature:3", 1): {"conflict": ["a", "b"]},
                ("f.feature:3", "f.feature:3", 2): {"keyword_mismatch": "p", "keywords": ["Given", "When"]},
                # 命中条目在该 scope 目标上带运行期前提（ADR 0049 决策 6）：deterministic 另带 requires
                ("i.feature:3", "i.feature:3", 0): {"pattern": "p", "description": "d", "requires": ["web_context"]}}
    doc = render.plan_to_dict(jobs, "novaact", dispatch, _device_selections())
    by_scope = {j["scope_id"]: j for j in doc["jobs"]}
    assert by_scope["i.feature:3"]["scenarios"][0]["steps"][0]["deterministic"]["requires"] == ["web_context"]
    # 正向断言：两个平台的设备选择各是一种形态，应用条目是 plan 形态（少一项设备选择，`devices` 的子键就不进差集）
    assert set(doc["devices"]["android"]) == {"arn", "source"} and set(doc["devices"]["ios"]) == {"os_version", "source"}
    assert set(by_scope["d.feature:3"]["target"]["app"]) == {"alias", "app_id"}
    _assert_documented(doc, section="plan")


def test_status_json_keys_are_documented():
    """样例取 `status --json` 的真渲染器（`render.status_to_dict`）：RunState 的键、取自提交记录的 `deadline_at` 与 `artifacts`。"""
    from datetime import datetime, timezone

    st = M.RunState(run_id="r", status=M.Status.PASSED,
                    jobs={"a": M.JobState("a", M.Status.PASSED, session_id="s", claimed_at="t",
                                          result_id="0123456789abcdef")},
                    started_at="t0", ended_at="t9", high_water_mark=3, claim_count=1)
    artifacts = compose.cloud_artifact_locations(bucket="b", report_prefix="reports", table="t", run_id="r")
    doc = render.status_to_dict(st, artifacts=artifacts, deadline_at=datetime(2026, 1, 1, 1, tzinfo=timezone.utc))
    assert doc["claim_count"] == 1  # 诊断用的认领计数随运行态输出
    # 正向断言：由执行结果结束的 job 带点名的标识，键进差集（ADR 0041 决策三）；没有点名的 job 省键（见下两例）
    assert doc["jobs"][0]["result_id"] == "0123456789abcdef"
    # 正向断言：运行期限取自提交记录，UTC 的 ISO 时刻（与提交记录同一写法）；读不到时省键（ADR 0041 决策三）
    assert doc["deadline_at"] == "2026-01-01T01:00:00+00:00"
    assert "deadline_at" not in render.status_to_dict(st, artifacts=artifacts, deadline_at=None)
    assert {k: v for k, v in doc.items() if k not in ("deadline_at", "artifacts")} == run_state_to_dict(st)  # RunState 部分形状不变
    _assert_documented(doc, section="status")
    # 推进器读不到可用的运行定义、以结束写的 error 变体结束 run 时的形态：run 级 `message`，未结束的 job 记 error、带同一句 job 级
    # 说明 `jobs[].message`
    st_error = M.RunState(run_id="r", status=M.Status.ERROR, jobs={"a": M.JobState("a", M.Status.ERROR, message="m")},
                          started_at="t0", ended_at="t1", high_water_mark=0, message="m")
    doc_error = run_state_to_dict(st_error)
    assert "message" in doc_error and doc_error["jobs"][0]["message"] == "m"
    assert "result_id" not in doc_error["jobs"][0]  # 由结束写结束的 job 没有点名
    _assert_documented(doc_error, section="status")
    # 结束写结束的 run：没有启动的 job 带 job 级说明 `jobs[].message`（只由结束写写下）
    doc_ended = run_state_to_dict(_sample_run_result().state)
    assert {"scope_id": "s.feature:3", "status": "skipped", "session_id": None,
            "message": _FAIL_FAST.skipped_message} in doc_ended["jobs"]
    _assert_documented(doc_ended, section="status")


def _table_key_columns(text: str) -> list[set[str]]:
    """一段文档里各张键表首列写出的键名（书写形态同 `_documented_keys`），按表在文中的先后；表头与分隔行不计。"""
    tables: list[set[str]] = []
    in_table = False
    for line in text.splitlines():
        if not line.startswith("|"):
            in_table = False
            continue
        if not in_table:  # 表头行：新的一张表开始
            tables.append(set())
            in_table = True
            continue
        first = re.split(r"(?<!\\)\|", line)[1]
        if not re.fullmatch(r"\s*-+\s*", first):  # 分隔行
            tables[-1] |= _documented_keys(first)
    return tables


def _assert_list_runs_layers_documented(doc: dict) -> None:
    """list-runs 一节有两张键表，顶层一张、`runs[]` 每项一张，两层有同名的键（`cli_version`、`run_record_format_version`）。整节的差集
    只看键名在节里出现过没有，一层的那一行缺了会被另一层的同名行或正文里的提及补上，所以每层的键另与那一层的表的首列对照。"""
    top, item = _table_key_columns(_sections()["list-runs"])
    assert set(doc) <= top, f"list-runs 顶层的这些键不在契约页顶层那张表的首列：{sorted(set(doc) - top)}"
    item_keys = {k for r in doc["runs"] for k in r}
    assert item_keys <= item, f"list-runs 每项的这些键不在契约页 `runs[]` 那张表的首列：{sorted(item_keys - item)}"


def test_list_runs_json_keys_are_documented(tmp_path, monkeypatch):
    """list-runs 的样例取真实命令的 --json 输出，各行都经真实的本机运行存储列出。本机 fixture：一个终态（起止时刻、run 级 message
    齐全，写出版本与本机的发行版本不同）、一个未结束（写出版本与本机相同）、一个写出版本不是字符串的、一个别的记录格式写出的、一个没有
    提交记录而运行态读得出的，另加一个运行态损坏的目录，`unreadable` 进差集。云端变体经替身 store 让顶层落点的三个云端键进差集。

    两份输出各自整份与写出的文档相比（值连同类型），契约页「list-runs」一节写明的值类型与各项的三种形态因此逐项核到：顶层与每项的
    `cli_version` 是字符串或 null，`run_record_format_version` 顶层是整数、每项是整数或 null；记录格式与本机相同的可读项带布尔的
    `detached`，标出记录格式的项（记录格式与本机不同，或提交记录不存在或读不出）只带由运行态里各个记录格式共有的部分推出的几项与
    两个版本键。"""
    from gherkai_core.serialize import RUN_RECORD_FORMAT_VERSION
    from test_main import _cloud_list_runs_env, _listing, _rewrite_record_format, _seed_raw_run_state, _seed_run

    installed_as(monkeypatch, "1.5.0")
    root = tmp_path / "reports"
    _seed_run(root, "20261110T080000Z-a00001", M.Status.FAILED, [M.Status.PASSED, M.Status.FAILED], cli_version="1.5.1",
              ended_at="2026-11-10T08:05:00+00:00", message="m")
    _seed_run(root, "20261110T090000Z-b00001", M.Status.RUNNING, [M.Status.RUNNING], cli_version="1.5.0")
    _seed_run(root, "20261110T091000Z-b00002", M.Status.RUNNING, [M.Status.RUNNING])
    _rewrite_record_format(root, "20261110T091000Z-b00002", RUN_RECORD_FORMAT_VERSION, 17)
    _seed_run(root, "20261110T092000Z-o00001", M.Status.FAILED, [M.Status.FAILED], ended_at="2026-11-10T09:25:00+00:00",
              message="m")
    _rewrite_record_format(root, "20261110T092000Z-o00001", 1, "1.4.9")
    _seed_raw_run_state(root, "20261110T093000Z-u00001", json.dumps({
        "run_id": "20261110T093000Z-u00001", "status": "running", "started_at": "2026-11-10T09:30:00+00:00", "detached": True,
        "jobs": [{"scope_id": "s", "status": "running"}]}))
    _seed_raw_run_state(root, "20261110T100000Z-c00001", "{broken")
    got = cli_exit(["list-runs", "--report-dir", str(root), "--json"])
    started, deadline = "2026-11-10T08:00:00+00:00", "2026-01-01T01:00:00+00:00"
    # 条件出现的键都在其中：少一个 run，差集在缺键上直接变绿。记录格式 1 写出的 o00001 只带由运行态里各个记录格式共有的部分推出的
    # 键与两个版本键（各种头的整份项见 test_list_runs_record_formats）。出口与它整份相等之后，两道契约页的对照取这份期望
    local_listed = {
        "backend": "local", "report_dir": str(root.resolve()), "cli_version": "1.5.0", "run_record_format_version": 2, "runs": [
            {"run_id": "20261110T100000Z-c00001", "unreadable": True, "cli_version": None, "run_record_format_version": None},
            {"run_id": "20261110T093000Z-u00001", "status": "running", "started_at": "2026-11-10T09:30:00+00:00",
             "job_counts": {"running": 1}, "cli_version": None, "run_record_format_version": None},
            {"run_id": "20261110T092000Z-o00001", "status": "failed", "started_at": started,
             "ended_at": "2026-11-10T09:25:00+00:00", "message": "m", "job_counts": {"failed": 1}, "cli_version": "1.4.9",
             "run_record_format_version": 1},
            {"run_id": "20261110T091000Z-b00002", "status": "running", "started_at": started, "job_counts": {"running": 1},
             "deadline_at": deadline, "detached": False, "cli_version": None, "run_record_format_version": 2},
            {"run_id": "20261110T090000Z-b00001", "status": "running", "started_at": started, "job_counts": {"running": 1},
             "deadline_at": deadline, "detached": False, "cli_version": "1.5.0", "run_record_format_version": 2},
            {"run_id": "20261110T080000Z-a00001", "status": "failed", "started_at": started,
             "ended_at": "2026-11-10T08:05:00+00:00", "message": "m", "job_counts": {"passed": 1, "failed": 1},
             "deadline_at": deadline, "detached": False, "cli_version": "1.5.1", "run_record_format_version": 2}]}
    assert (got.code, json_doc(got.out), got.err) == (0, local_listed, "")
    _assert_documented(local_listed, section="list-runs")
    _assert_list_runs_layers_documented(local_listed)

    _cloud_list_runs_env(monkeypatch, tmp_path, parts={("pending", "running"): [
        _listing("20261110T090000Z-b00001", M.Status.RUNNING, jobs=[M.Status.RUNNING])]})
    got = cli_exit(["list-runs", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--json"])
    cloud_listed = {
        "backend": "cloud", "prefix": "vfy-", "region": "us-east-1", "ddb_table": "vfy-runs", "cli_version": "1.5.0",
        "run_record_format_version": 2, "runs": [
            {"run_id": "20261110T090000Z-b00001", "status": "running", "started_at": started, "job_counts": {"running": 1},
             "detached": True, "cli_version": "1.5.0", "run_record_format_version": 2}]}
    assert (got.code, json_doc(got.out), got.err) == (0, cloud_listed, "")
    _assert_documented(cloud_listed, section="list-runs")
    _assert_list_runs_layers_documented(cloud_listed)


def test_list_engines_and_deterministic_json_keys_are_documented(monkeypatch):
    def fake(name, *, version):
        if name == "novaact":
            return compose.WorkerCmd(cmd=["python", "-m", "gherkai_worker_novaact"], cwd=None, source="同 venv 模块 gherkai_worker_novaact")
        raise compose.WorkerNotFoundError(name, "未找到")
    monkeypatch.setattr(m.compose, "resolve_worker_cmd", fake)
    # 样例取真实命令的 --json 输出：一个引擎可用、一个没有定位到（键集与可用与否无关，各值为 null 或有值）
    got = cli_exit(["list-engines", "--json"])
    assert (got.code, json_doc(got.out), got.err) == (0, [
        {"engine": "midscene", "available": False, "cmd": None, "cwd": None, "source": None, "hint": "未找到", "reason": None},
        {"engine": "novaact", "available": True, "cmd": ["python", "-m", "gherkai_worker_novaact"], "cwd": None,
         "source": "同 venv 模块 gherkai_worker_novaact", "hint": None, "reason": None}], "")
    _assert_documented(json_doc(got.out).value, section="list-engines")
    # list-deterministic：样例取真实命令的 --json 输出（worker 原样条目加 CLI 追加的 available_targets，ADR 0049 决策 6），
    # 以后 CLI 再追加键也进对照
    monkeypatch.setattr(m.compose, "query_capabilities", lambda engine, *, cli_version, steps_dir=None, timeout_s=60.0: {
        "schema_version": 2, "engine": engine, "min_grace_s": 150.0, "model_id": "nova-act-v1.0",
        "targets": [{"device": "desktop", "ui_kinds": ["web"]}],
        "deterministic_steps": [{"pattern": "p", "description": "d", "example": "e", "keywords": ["Given", "When"],
                                 "targets": [{"device": "desktop", "ui_kinds": ["web"]},
                                             {"device": "android", "ui_kinds": ["web"], "requires": ["web_context"]}]}]})
    got = cli_exit(["list-deterministic", "--engine", "novaact", "--json"])
    assert (got.code, json_doc(got.out), got.err) == (0, {"engine": "novaact", "deterministic_steps": [
        {"pattern": "p", "description": "d", "example": "e", "keywords": ["Given", "When"],
         "targets": [{"device": "desktop", "ui_kinds": ["web"]},
                     {"device": "android", "ui_kinds": ["web"], "requires": ["web_context"]}],
         "available_targets": [{"device": "desktop", "ui_kinds": ["web"]}]}]}, "")
    _assert_documented(json_doc(got.out).value, section="list-deterministic")


def _stub_local_doctor(monkeypatch):
    """doctor 本机各段的替身：两个引擎都定位得到、自述带全部键，没有部署 provider。"""
    monkeypatch.setattr(m.compose, "resolve_worker_cmd",
                        lambda name, *, version: compose.WorkerCmd(cmd=["x"], cwd=None, source="s"))
    monkeypatch.setattr(m._deploy, "provider_entry_points", lambda: [])
    monkeypatch.setattr(m._deploy, "resolve_provider", lambda name, *, accepts_provider_option: (None, None, "没有可用的部署 provider"))
    monkeypatch.setattr(m.compose, "query_capabilities", lambda engine, *, cli_version, steps_dir=None, timeout_s=60.0: {
        "schema_version": 2, "engine": engine, "min_grace_s": 150.0, "deterministic_steps": [],
        "targets": [{"device": "desktop", "ui_kinds": ["web"]}, {"device": "android", "ui_kinds": ["web"], "max_session_s": 8880}],
        "model_id": "nova-act-v1.0"})  # 自述六键齐（doctor 的模型行取 model_id、目标行取 targets，ADR 0036「5.」、0049 决策 6）


def _check(section: str, name: str, detail: str, *, ok: bool = True, required: bool = False, skipped: bool = False,
           **extra) -> dict:
    """doctor --json 的一行。"""
    return {"section": section, "name": name, "ok": ok, "required": required, "skipped": skipped, "detail": detail, **extra}


_CONFIG_ROW = _check("config", "file", "未使用配置文件（按 --config、环境变量 GHERKAI_CONFIG、当前目录的 gherkai.toml 查找）")
_NO_PROVIDER_ROW = _check("provider", "deploy-aws", "未装 [deploy-aws] extra（只有部署方需要）", skipped=True)
_STEPS_DIR_WRONG = "未查：steps 目录有误（见 steps.dir 一行），没有问能力自述"
_GRACE = ("云端宽限尚未达到平台上限时，可让部署方运行一次 gherkai deploy --provider aws --prefix vfy- --region us-east-1 --stop-timeout "
          "<秒数> … 提高超时配置；已达平台上限时则无法再提高——这条差距来自平台限制，属已知并接受的代价，不必处理")
_SAME_VERSIONS = {"run_record_format": 2, "worker_protocol": 2, "backend_interface": 1}


def _doctor_samples(monkeypatch, request) -> "dict[str, list[dict]]":
    """doctor --json 的真实输出，查本机与查云端各取几种状态，合起来出现全部项名：查本机取两个引擎都可用与 steps 目录有误（引擎行记
    未查）；查云端取各行都通过（AWS 调用全部打桩：身份、数据版本参数与版本戳、资源、默认 variant 与解析、停止宽限、Device Farm 项目
    参数与会话列举，项目已部署、有一个未结束的会话，`backend.devices.sessions` 才会出现）、身份一行失败（`backend.reachability` 才会
    出现），以及部署 provider 报出工具链各项、provider 不提供自检两种（provider 名作项名）。每次执行的退出码、标准输出的整份文档与
    标准错误都与写出的相比。返回 {"local": [文档…], "cloud": [文档…]}。

    本机的发行版本定为 1.5.0，本机时区定为东八区（`TZ` 加 `time.tzset`，用例结束时复原），会话的创建时刻因此写成东八区的时刻；
    版本一行的 Python 版本取执行测试的解释器，期望照这一项事实拼出。"""
    from gherkai_runtime import devicefarm

    def run(argv: list[str], rc: int, checks: list[dict]) -> dict:
        got = cli_exit([*argv, "--json"])
        assert (got.code, json_doc(got.out), got.err) == (rc, {"ok": rc == 0, "checks": checks}, "")
        return json_doc(got.out).value

    installed_as(monkeypatch, "1.5.0")
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    time.tzset()
    request.addfinalizer(lambda: (monkeypatch.undo(), time.tzset()))
    version = _check("cli", "version", f"gherkai 1.5.0，Python {platform.python_version()}")
    _stub_local_doctor(monkeypatch)
    env_region = _check("aws", "region", "us-east-1（取自环境变量 AWS_REGION）", required=True)
    local = [
        run(["doctor"], 0, [
            version, _CONFIG_ROW,
            _check("engines", "midscene", "x（s）"), _check("engines", "novaact", "x（s）"),
            _check("engines", "any", "至少一个引擎可用", required=True),
            *(_check("engines", f"model.{e}", "模型 nova-act-v1.0（本机 worker 自报）") for e in ("midscene", "novaact")),
            *(_check("engines", f"targets.{e}", "支持的测试目标：桌面网页、Android 网页（会话上限 148 分钟）（本机 worker 自报）")
              for e in ("midscene", "novaact")),
            _check("steps", "dir", "无 steps/ 目录：只有内建确定性 step"),
            *(_check("steps", f"load.{e}", "0 条确定性 step（含内建）；无 steps/ 目录，仅内建") for e in ("midscene", "novaact")),
            env_region]),
        run(["doctor", "--steps-dir", "/nonexistent-steps"], 2, [
            version, _CONFIG_ROW,
            _check("engines", "midscene", f"x（s）；{_STEPS_DIR_WRONG}", skipped=True),
            _check("engines", "novaact", f"x（s）；{_STEPS_DIR_WRONG}", skipped=True),
            _check("engines", "any", _STEPS_DIR_WRONG, skipped=True),
            _check("steps", "dir", "--steps-dir='/nonexistent-steps' 不是目录：其中的确定性 step 一条都加载不了。静默跳过等于把这些 step"
                                   " 悄悄换成 AI 判定（可能假绿），故拒绝运行", ok=False, required=True),
            env_region])]
    cloud_argv = ["doctor", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1"]
    option_region = _check("aws", "region", "us-east-1（取自 --region）", required=True)
    # 凭证链为空：身份一行失败，其后只有占位行
    cloud = [run(cloud_argv, 2, [
        version, _CONFIG_ROW, option_region,
        _check("aws", "identity", "AWS 凭证不可用：Unable to locate credentials（凭证取自 --profile、环境变量 AWS_PROFILE 或配置文件 "
                                  "[common] profile 指定的 profile，都没有给时取 AWS SDK 缺省的凭证来源）。请在这一来源配置可用的凭证"
                                  "（已过期的先刷新），再重新运行 doctor", ok=False, required=True),
        _check("backend", "reachability", "未查：AWS 身份检查未通过", skipped=True), _NO_PROVIDER_ROW])]
    monkeypatch.setattr(m.compose, "probe_aws_identity", lambda *, region, profile: {
        "account": "123456789012", "arn": "arn:aws:sts::123456789012:assumed-role/r/s", "region": region})
    stub_backend_data_versions(monkeypatch)
    monkeypatch.setattr(m.compose, "preflight_cloud_resources", lambda **kw: None)
    monkeypatch.setattr(m.compose, "read_worker_default", lambda **kw: "base")
    monkeypatch.setattr(m.compose, "resolve_worker_variant", lambda **kw: {
        e: _resolution(e, kw["variant"])
        for e in kw["engines"]})
    monkeypatch.setattr(m.compose, "read_task_def_stop_timeout",
                        lambda revision_arn, *, engine, region=None, profile=None, ecs=None: 120)
    monkeypatch.setattr(m.compose, "read_device_farm_project", lambda **kw: _DF_PROJECT)
    created = datetime(2026, 10, 29, 8, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(devicefarm, "list_open_sessions", lambda project_arn, *, profile: [
        devicefarm.OpenSession(arn=_DF_ARN, name="gherkai-r-s", status="RUNNING", created=created)])
    passing = [
        version, _CONFIG_ROW, option_region,
        _check("aws", "identity", "身份 arn:aws:sts::123456789012:assumed-role/r/s", required=True),
        _check("backend", "data_versions", "本机与后端的数据版本都相同。run 记录格式版本 后端 2、本机 2；worker 协议版本 后端 2、本机 2；"
                                           "云端后端接口版本 后端 1、本机 1（后端记下的发行版本：1.5.0；本机 gherkai 1.5.0）",
               required=True, data_versions={"cli": _SAME_VERSIONS, "backend": _SAME_VERSIONS}),
        _check("backend", "resources", "运行状态表、events 表、cluster、两引擎 task-def、三个 Lambda 都在；报告前缀与 --report-dir 一致",
               required=True),
        _check("backend", "worker.default", "默认 variant base"),
        *(_check("backend", f"worker.{e}", f"variant base → arn:{e}:7（镜像的 worker 协议版本 2）") for e in ("midscene", "novaact")),
        _check("backend", "worker.any", "至少一个引擎的默认 variant 镜像可用", required=True),
        _check("backend", "worker.grace", "midscene: 收尾需 150s > 云端停止宽限 120s——收尾较慢时，worker 可能在释放会话或保存产物之前"
                                          f"被强制终止。{_GRACE}；novaact: 收尾需 150s > 云端停止宽限 120s——极端情形（停止信号正好落在"
                                          "一次耗满时长上限的 AI 操作刚开始时）收尾会被强制终止：浏览器会话改由云端会话超时回收、该 scope "
                                          f"最后一两张截图可能没有保存至 S3。{_GRACE}", ok=False),
        _check("backend", "devices.project", f"Device Farm 项目 {_DF_PROJECT}（us-west-2）"),
        _check("backend", "devices.sessions", (
            "1 个远程访问会话未结束（排队中的也计在内）。正在执行的 run 也有会话，停止前请确认没有 run 在使用它；没有 run 使用的会话"
            "会继续计费并占用设备，最长到 Device Farm 的 150 分钟上限。可在控制台查看，或用各条的停止命令停止（需要 "
            f"devicefarm:StopRemoteAccessSession 权限）：{_DF_ARN}（状态 RUNNING，名称 gherkai-r-s，创建于 "
            "2026-10-29 16:00:00），控制台 https://us-west-2.console.aws.amazon.com/devicefarm/home"
            f"?region=us-west-2#/mobile/projects/p/sessions/s，停止命令 aws devicefarm stop-remote-access-session --region us-west-2 "
            f"--arn {_DF_ARN}"), ok=False)]
    cloud.append(run(cloud_argv, 0, [*passing, _NO_PROVIDER_ROW]))

    class _Toolchain:
        name = "aws"

        def doctor(self, args):
            return [{"name": n, "ok": True, "detail": "可用"} for n in ("node", "cdk", "container-engine")]

    class _NoSelfCheck:
        name = "aws"

    monkeypatch.setattr(m._deploy, "provider_entry_points", lambda: [object()])
    for provider, rows in ((_Toolchain(), [_check("provider", n, "可用") for n in ("node", "cdk", "container-engine")]),
                           (_NoSelfCheck(), [_check("provider", "aws", "provider 未提供自检", skipped=True)])):
        monkeypatch.setattr(m._deploy, "resolve_provider", lambda name, *, accepts_provider_option, provider=provider: (provider, "aws", None))
        cloud.append(run(cloud_argv, 0, [*passing, *rows]))
    return {"local": local, "cloud": cloud}


def _check_name(c: dict) -> str:
    """项名归一成契约页的写法：按引擎后缀的写成 `<engine>`；provider 不提供自检时以它自己的 `name` 作项名，契约页写作 `name`。"""
    if c["section"] == "provider" and c["name"] == "aws":
        return "name"
    return re.sub(r"\.(novaact|midscene)$", ".<engine>", c["name"])


def _without_notes(text: str) -> str:
    """去掉全角括号里的说明（可嵌套），只留下项名与组名的骨架。"""
    while True:
        stripped = re.sub(r"（[^（）]*）", "", text)
        if stripped == text:
            return text
        text = stripped


def _doctor_page_cell(key: str) -> str:
    """契约页 doctor 一节表格里 `key` 那一行的说明格。"""
    [cell] = [line[len(f"| `{key}` | "):-len(" |")] for line in _sections()["doctor"].splitlines()
              if line.startswith(f"| `{key}` | ")]
    return cell


def _page_sections() -> "tuple[set[str], set[str], set[str]]":
    """`section` 一格写出的组：全部（第一句）、查本机出的、查云端出的。"""
    cell = _without_notes(_doctor_page_cell("section"))
    every, rest = cell.split("。", 1)
    local = re.search(r"查本机出(.*?)；", rest).group(1)
    cloud = re.search(r"查云端出(.*?)。", rest).group(1)
    return tuple(set(re.findall(r"`([a-z_]+)`", part)) for part in (every, local, cloud))


def _page_aws_rows() -> "tuple[set[str], set[str]]":
    """`section` 一格括注的 aws 组在查本机与查云端各有哪几行。"""
    cell = _doctor_page_cell("section")
    local = re.search(r"查本机出.*?`aws`（(.*?)）", cell).group(1)
    cloud = re.search(r"查云端出.*?`aws`（(.*?)）", cell).group(1)
    return tuple(set(re.findall(r"`([a-z_]+)`", part)) for part in (local, cloud))


def _page_check_names() -> "set[tuple[str, str]]":
    """`name` 一格写出的（组, 项名）：去掉括号里的说明之后按「；」分组，每组是「`组`：`项名` / `项名`…」。"""
    cell = _without_notes(_doctor_page_cell("name")).removeprefix("项名：")
    pairs = set()
    for part in cell.split("；"):
        section, names = re.fullmatch(r"`([a-z_]+)`：(.*)", part.strip()).groups()
        pairs |= {(section, name) for name in re.findall(r"`([^`]+)`", names)}
    return pairs


def test_doctor_json_keys_are_documented(monkeypatch, request):
    """查本机与查云端两边的真实输出：每个键都写进了契约页 doctor 一节。每一行都带 skipped，未查的与查过的两边都有（整份输出在
    `_doctor_samples` 里比过），这个键才确实进了差集。"""
    samples = _doctor_samples(monkeypatch, request)
    for side, docs in samples.items():
        for doc in docs:
            _assert_documented(doc, section="doctor")


def test_doctor_sections_and_check_names_match_the_contract_page_both_ways(monkeypatch, request):
    """项名是 `name` 的**值**，键名护栏照不出它：契约页 doctor 一节写出的组与（组, 项名）跟两边真实输出里出现的逐项相同，两个方向都核
    （漏写与多写都失败）；查本机与查云端各出哪几组与页上那一句相同。"""
    samples = _doctor_samples(monkeypatch, request)
    seen = {side: {(c["section"], _check_name(c)) for d in docs for c in d["checks"]} for side, docs in samples.items()}
    every, local, cloud = _page_sections()
    assert ({s for s, _ in seen["local"]}, {s for s, _ in seen["cloud"]}) == (local, cloud)
    assert local | cloud == every
    assert seen["local"] | seen["cloud"] == _page_check_names()
    assert tuple({n for s, n in seen[side] if s == "aws"} for side in ("local", "cloud")) == _page_aws_rows()


def _sample_evidence() -> dict:
    """手搭的 evidence 夹具（ADR 0042 决策一的 schema，固定键全填）——形状与两引擎映射测试用的真产物裁剪版一致。

    `frames[].actions[].args` 与 `acts[].result` 内塞了引擎侧的键（`box` / `matches_schema`…）：它们是引擎原样
    透传的对象、不属本契约，护栏须在这两个节点停止下钻——若 opaque 机制失效，这些键会漏进比对、本用例立刻变红。
    """
    return {
        "schema_version": 1, "engine": "novaact", "scope_id": "f.feature:3",
        "scenario_id": "f.feature:3", "step_index": 2,
        "step": {"keyword": "Then", "text": "对吗"},
        "status": "failed", "message": "AI 断言未过多数票（0/1）：对吗",
        # 设备目标的加键（ADR 0051 决策 8）：全部填上，键才进差集
        "step_kind": "ai", "url": None, "url_missing": "no_web_context",
        "controls": {"items": [{"type": "Button", "id": "login", "text": "登录", "a11y_id": "btn-login"}], "total": 1, "truncated": False},
        "controls_missing": None, "page_source": "file:///r/page-source.xml", "page_source_truncated": False,
        "acts": [{
            "index": 0, "prompt": "对吗", "vote": False, "url": "https://x/login",
            "frames": [{"url": "https://x/login", "thought": "Returning false.",
                        "actions": [{"name": "agentClick", "args": {"box": "1,2,3,4"}}],
                        "screenshot": "file:///r/act-0-frame-1.jpg"}],
            "result": {"matches_schema": True, "parsed_response": "false"},
            "error": "ActError: timed out", "time_worked_s": 9.8,
        }],
    }


def test_explain_json_keys_are_documented():
    """explain 的样例由**真渲染器**从手搭 JobResult + evidence 夹具生成（否则 evidence 那批键根本不进比对）；桌面与设备 job 各一个，
    设备 job 的 sessions[] 与两个计量键也进差集。"""
    details = _sample_run_result().details
    results, sources = m._explain_session_views(details, without_detail=frozenset(), claimed_without=frozenset(), recovered={}, truncations={})
    doc = render.explain_to_dict(run_id="r", status="failed", results=results, session_sources=sources,
                                 evidence_reader=lambda refs: (_sample_evidence(), None))
    dev = next(s for s in doc["scopes"] if s["scope_id"] == "d.feature:3")
    assert {"sessions", "device_observed_s", "device_observed_missing", "console_url"} <= set(dev) and len(dev["sessions"]) == 3  # 正向断言，防空集变绿
    assert dev["sessions_source"] == "verdict"  # 有判定明细的 job 的会话与计量取自明细
    assert "sessions" not in next(s for s in doc["scopes"] if s["scope_id"] == "f.feature:3")
    _assert_documented(doc, section="explain", opaque={"args", "result", "provider_minutes", "device"})


def test_explain_json_for_a_job_without_detail_is_documented():
    """已结束而没有判定明细的 job（由结束写结束）以 job 定义为骨架、状态与说明取自运行态，与有明细的 job 同一形状；契约页 explain 一节
    写明这一形态。"""
    from gherkai_cli.__main__ import _explain_skeleton

    result = _sample_run_result()
    js = result.state.jobs["s.feature:3"]
    job = next(o.job for o in result.jobs if o.scope_id == "s.feature:3")
    results, sources = m._explain_session_views([_explain_skeleton(job, js)], without_detail=frozenset({"s.feature:3"}),
                                                claimed_without=frozenset(), recovered={}, truncations={})
    doc = render.explain_to_dict(run_id="r", status="error", results=results, session_sources=sources,
                                 evidence_reader=lambda refs: (None, None))
    [scope] = doc["scopes"]
    assert (scope["scope_id"], scope["status"], scope["message"], scope["has_step_records"]) == (
        "s.feature:3", "skipped", _FAIL_FAST.skipped_message, False)
    _assert_documented(doc, section="explain")
    assert "已结束而没有判定明细的 job" in _sections()["explain"] and "取自运行状态记录" in _sections()["explain"]


def test_explain_json_for_jobs_ended_while_running_is_documented():
    """执行中被结束、没有判定明细的设备 job：会话与计量取自事件流补取的一个（来源 `events`、计量是数、带补到的 step），与事件流里没有
    它的记录、补取不到的一个（来源 null、两键为 null、带补取提示）。样例经 explain 的同一条装配（骨架、补取、会话视图）生成，事件流由
    读事件的那个参数给出，只在补取一路出现的键与取值因此也进差集。"""
    from gherkai_core.model import ScenarioStarted, SessionClosed, SessionOpened, StepDone
    from gherkai_core.project import EventRecord

    result = _sample_run_result()
    dev = next(o.job for o in result.jobs if o.scope_id == "d.feature:3")
    seen, lost = (dataclasses.replace(dev, scope_id=sid) for sid in ("d1.feature:3", "d2.feature:3"))
    claimed = "2026-01-01T00:00:01+00:00"
    states = {j.scope_id: M.JobState(j.scope_id, M.Status.ABORTED, session_id=_DF_ARN, claimed_at=claimed, message="m")
              for j in (seen, lost)}
    skeletons = [m._explain_skeleton(j, states[j.scope_id]) for j in (seen, lost)]
    first = seen.scenarios[0]
    lines = [SessionOpened(scope_id="d1.feature:3", name="n-a", origin="created", session_id=_DF_ARN,
                           device={"platform": "android", "model": "Pixel 8"}),
             ScenarioStarted(scenario_id=first.id),
             StepDone(scenario_id=first.id, step_index=first.steps[0].index, status=M.Status.PASSED),
             SessionClosed(scope_id="d1.feature:3", name="n-a", release="confirmed", session_id=_DF_ARN, observed_s=42.0)]
    events = [EventRecord(scope_id="d1.feature:3", kind="event", seq=i, emit_ts=float(i), event=e) for i, e in enumerate(lines, 1)]
    recovered, truncations, errors = m._explain_recover(skeletons, lambda scope_ids: (events, None), states=states,
                                                        unclaimed=frozenset(), claimed_without=frozenset(states), events_retention_s=None,
                                                        recorded_protocol=WORKER_PROTOCOL_VERSION)
    results, sources = m._explain_session_views(skeletons, without_detail=frozenset(states), claimed_without=frozenset(states),
                                                recovered=recovered, truncations=truncations)
    doc = render.explain_to_dict(run_id="r", status="aborted", results=results, session_sources=sources, recovered=recovered,
                                 recovery_errors=errors, evidence_reader=lambda refs: (None, None))
    by = {s["scope_id"]: s for s in doc["scopes"]}
    one, two = by["d1.feature:3"], by["d2.feature:3"]
    assert (one["sessions_source"], one["device_observed_s"], one["device_observed_missing"], len(one["sessions"])) == (
        "events", 42.0, 0, 1)  # 正向断言，防空集变绿
    assert one["recovered_steps"] == 1 and one["scenarios"][0]["steps"][0]["record_source"] == "events"
    assert one["scenarios"][0]["unfinished"] is True
    assert (two["sessions_source"], two["device_observed_s"], two["device_observed_missing"], two["sessions"]) == (None, None, None, [])
    assert two["aborted_hint"] is not None and one["aborted_hint"] is None
    _assert_documented(doc, section="explain", opaque={"provider_minutes", "device"})


def test_settle_runs_json_keys_are_documented(tmp_path):
    """settle-runs 的样例取真实命令的 --json 输出（本机）：一个被处置的 run（带 `report_written`）、一个跳过的 run、一个会删去的与一个
    被持有的暂存目录，所以 `runs[]` 与 `staging_dirs[]` 两种项的全部键都进差集。输出整份与写出的文档相比，值的类型与取值因此逐项核到：
    `report_written` 只在 settled 的项上、是布尔，跳过之外的暂存目录 `reason` 为 null。另核契约页写出了 `outcome`、`reason` 的各个取值。"""
    import os

    from test_settle_runs import _create, _hold_dir, _staging

    root = tmp_path / "reports"
    holders: list = []
    try:
        _create(root, "20300102T000000Z-aaaaaa", holders).release()
        _create(root, "20300101T000000Z-aaaaaa", holders)
        _staging(root, "0123456789abcdef")
        busy_fd = _hold_dir(_staging(root, "fedcba9876543210"))
        try:
            got = cli_exit(["settle-runs", "--report-dir", str(root), "--json"])
        finally:
            os.close(busy_fd)
    finally:
        for h in holders:
            h.release()
    assert (got.code, json_doc(got.out), got.err) == (0, {
        "backend": "local", "report_dir": str(root.resolve()), "dry_run": False,
        "runs": [{"run_id": "20300102T000000Z-aaaaaa", "outcome": "settled", "reason": "advancer_exited", "report_written": True},
                 {"run_id": "20300101T000000Z-aaaaaa", "outcome": "skipped", "reason": "lock_held"}],
        "staging_dirs": [{"name": ".gherkai-creating-0123456789abcdef", "outcome": "removed", "reason": None},
                         {"name": ".gherkai-creating-fedcba9876543210", "outcome": "skipped", "reason": "held"}]}, "")
    _assert_documented(json_doc(got.out).value, section="settle-runs")
    reasons = {"other_version", "unreadable", "already_finished", "unsupported_filesystem", "advancer_exited", "past_deadline",
               "lock_held", "undetermined"}
    section = _sections()["settle-runs"]
    for value in sorted(reasons | {"settled", "would_settle", "skipped", "removed", "would_remove", "held", "lock_unavailable",
                                   "unopenable", "remove_failed"}):
        assert f"`{value}`" in section, f"契约页 settle-runs 一节没有写出取值 {value}"


def test_cloud_settle_runs_json_keys_are_documented():
    """云端 settle-runs 的样例取真实的渲染器与落点函数：落点是 list-runs 的四键加 `s3://` 形态的 `report_dir`，没有 `staging_dirs`；
    云端才出现的 `within_deadline` 同样要在契约页写出。"""
    from datetime import datetime, timezone

    from gherkai_runtime import compose, settle

    location = compose.cloud_settle_location(prefix="p-", region="us-east-1", table="p-runs", bucket="p-artifacts",
                                             report_prefix="reports")
    readable = {"definition": settle.DefinitionRead.READABLE, "deadline": datetime(2030, 1, 1, tzinfo=timezone.utc)}
    runs = [settle.SettleResult("r2", settle.Outcome.SETTLED, settle.Reason.PAST_DEADLINE, report_written=True, **readable),
            settle.SettleResult("r1", settle.Outcome.SKIPPED, settle.Reason.WITHIN_DEADLINE, **readable)]
    doc = render.settle_runs_to_dict(location, dry_run=False, runs=runs, staging=None)
    assert set(doc) == {"backend", "prefix", "region", "ddb_table", "report_dir", "dry_run", "runs"}
    assert doc["report_dir"] == "s3://p-artifacts/reports/"
    _assert_documented(doc, section="settle-runs")
    assert "`within_deadline`" in _sections()["settle-runs"]
