"""RunStore / ResultStore local adapter + serialize 单测（ADR 0016 三层切分）：definition、运行态与判定明细往返；run 的结果
（RunResult）只有写端，核对 to_dict 的输出形态。本机的提交记录与运行态经各写入口写下之后读回整份、与字面量比对，读的各入口忽略
不认识的键（ADR 0037 决策 7「读的一方」与「机械护栏（暂不做）」的前提）。"""
import copy
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import Raised, outcome  # noqa: E402

from gherkai_core.adapters.run_store.local import LocalRunStore
from gherkai_core.adapters.result_store.local import LocalResultStore
from gherkai_core.serialize import instant_from_iso, job_result_from_dict, job_result_to_dict, run_meta_from_dict, to_dict
from gherkai_core.model import (
    STEP_ARGUMENT_KINDS,
    Job,
    JobResult,
    JobState,
    ReportRef,
    ResourceUri,
    RunMeta,
    RunState,
    RunResult,
    Scenario,
    ScenarioResult,
    Status,
    Step,
    StepResult,
    Votes,
)
from gherkai_core.project import assemble_run_result
from gherkai_core.run_status import RUN_ENDINGS, CommitOutcome
from gherkai_core.wire import WORKER_PROTOCOL_VERSION

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import FileOpen, Raised, opened_files, outcome  # noqa: E402


def _job_def(scope_id: str, scope_name: str, engine: str) -> Job:
    # 非平凡 definition：含 scenarios/steps + 非默认 assertion_votes，护住 round-trip（Job 嵌套必须完整重建）
    return Job(
        scope_id=scope_id, scope_name=scope_name, engine=engine,
        scenarios=(
            Scenario(id=f"{scope_id}", name=scope_name, steps=(
                Step(0, "Given", '"https://x"'),
                Step(1, "When", "搜索 OpenAI"),
            )),
        ),
        assertion_votes=3, timeout_s=300.0,  # 非默认值：护住 serialize round-trip 不丢该字段
    )


def _sample_run(run_id: str = "20260629-abc") -> RunResult:
    """两个由执行结果结束的 job（各有判定明细）的 run，经唯一的组装处得到：状态取运行态，明细作附件。"""
    j0 = _job_def("features/wiki.feature:6", "wiki", "midscene")  # 含 /:，测不透明 id 编码
    j1 = _job_def("登录场景", "登录场景", "novaact")              # 中文 scope_id，测可逆编码
    meta = RunMeta(run_id=run_id, created_at="2026-06-29T00:00:00Z", jobs=(j0, j1), deadline_at="2026-06-29T02:15:00+00:00",
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)
    state = RunState(run_id=run_id, status=Status.FAILED, jobs={
        j0.scope_id: JobState(j0.scope_id, Status.PASSED, session_id="sess-1"),
        j1.scope_id: JobState(j1.scope_id, Status.FAILED),
    })
    return assemble_run_result(
        meta, state,
        [
            JobResult(
                job=j0,
                status=Status.PASSED,
                total_tokens=10573,
                duration_ms=11000.0,
                session_id="sess-1",
                report_refs=(ReportRef(kind="report", ref=ResourceUri("file:///x.html"), label="r"),),
                scenarios=[
                    ScenarioResult(
                        scenario_id="features/wiki.feature:6",
                        status=Status.PASSED,
                        duration_ms=10000.0,
                        steps=[
                            StepResult(index=0, status=Status.PASSED, duration_ms=3000.0,
                                       report_refs=(ReportRef(kind="trajectory", ref=ResourceUri("file:///a.html")),)),
                            StepResult(index=1, status=Status.PASSED, duration_ms=7000.0,
                                       votes=Votes(yes=3, total=3)),
                            # 被短路的 step（ADR 0031 决定六）：SKIPPED + shortcircuited=True，护 round-trip
                            # 不丢该字段（默认 False，若序列化漏了会假绿——故这里显式非默认值）。
                            StepResult(index=2, status=Status.SKIPPED, shortcircuited=True),
                        ],
                    )
                ],
            ),
            JobResult(
                job=j1,
                status=Status.FAILED,
                error_type="assertion_failed",
                message="没过",
            ),
        ],
        duration_ms=12000.0,
    )


# ---- serialize：RunResult → dict（只有写端，输出形态）----
def test_to_dict_carries_the_definition_the_record_state_and_the_details():
    """to_dict 的输出形态：definition 一份（经 run_meta 读回即原样），run 与 job 的状态取运行态，有判定明细的 job 带明细各键（会话、
    产物指针、scenario 与 step，含非默认的 votes 与 shortcircuited），原生量由明细合计；整份可原样进出 JSON。"""
    r = _sample_run()
    d = to_dict(r)
    assert d["run_id"] == r.run_id
    assert run_meta_from_dict(d["run_meta"]) == r.run_meta  # definition 完整（含 steps 与 assertion_votes）
    assert (d["status"], d["message"], d["duration_ms"]) == ("failed", None, 12000.0)
    assert (d["total_tokens"], d["total_time_worked_s"]) == (10573, None)  # 只合计报了这个量的明细
    j0, j1 = d["jobs"]
    assert (j0["scope_id"], j0["status"], j0["session_id"]) == ("features/wiki.feature:6", "passed", "sess-1")
    assert j0["report_refs"] == [{"kind": "report", "ref": "file:///x.html", "label": "r"}]
    sr = j0["scenarios"][0]
    assert sr["report_refs"] == []  # 不聚合到 scenario 级
    assert sr["steps"][0]["report_refs"][0]["kind"] == "trajectory" and sr["steps"][0]["duration_ms"] == 3000.0
    assert sr["steps"][1]["votes"] == {"yes": 3, "total": 3}
    # 被短路 step 的 shortcircuited=True 写出（ADR 0031 决定六）；正常步写 False
    assert (sr["steps"][2]["status"], sr["steps"][2]["shortcircuited"]) == ("skipped", True)
    assert sr["steps"][0]["shortcircuited"] is False
    assert (j1["scope_id"], j1["status"], j1["error_type"], j1["message"]) == ("登录场景", "failed", "assertion_failed", "没过")
    assert json.loads(json.dumps(d, ensure_ascii=False)) == d


def test_to_dict_lists_every_job_and_takes_statuses_and_messages_from_the_record():
    """run 级 `message` 键恒在，没有说明时为 null，有时取运行态里的原文；jobs[] 按运行定义的次序列出全部 job：由结束写结束的 job
    只有 scope_id、status 与运行态里的 job 级说明三个键，有判定明细的 job 的 status 也取运行态（ADR 0031 决定三「结束写」小节；
    ADR 0041 决策三）。"""
    r = _sample_run()
    assert "message" in to_dict(r) and to_dict(r)["message"] is None
    j0, j1 = r.run_meta.jobs
    state = RunState(run_id=r.run_id, status=Status.ABORTED, message="已超过允许运行的时间", jobs={
        j0.scope_id: JobState(j0.scope_id, Status.ABORTED, session_id="sess-1"),  # 与明细里的 passed 不同：以运行态为准
        j1.scope_id: JobState(j1.scope_id, Status.SKIPPED, message="这个 run 已超过允许运行的时间，job 没有启动"),
    })
    ended = assemble_run_result(r.run_meta, state, r.details[:1], duration_ms=None)
    d = to_dict(ended)
    assert (d["status"], d["message"]) == ("aborted", "已超过允许运行的时间")
    assert [j["scope_id"] for j in d["jobs"]] == [j0.scope_id, j1.scope_id]
    assert d["jobs"][0]["status"] == "aborted" and "scenarios" in d["jobs"][0]
    assert d["jobs"][1] == {"scope_id": j1.scope_id, "status": "skipped",
                            "message": "这个 run 已超过允许运行的时间，job 没有启动"}
    assert len(d["run_meta"]["jobs"]) == 2


def test_aggregate_to_dict_normalized_no_def_duplication():
    # 聚合视图 normalize（ADR 0016）：definition 只在 run_meta.jobs[] 出现一份；
    # jobs[] 只背判定、不嵌 job def（防同一批 Job 在一个 dict 里序列化两份的冗余回归）。
    d = to_dict(_sample_run())
    assert "scenarios" in d["run_meta"]["jobs"][0]      # def 唯一真值在 run_meta
    for jr_d in d["jobs"]:
        assert "job" not in jr_d                         # 判定项不嵌完整 def
        assert "scope_id" in jr_d                         # 唯一保留的顶层 def 字段就是 join key
        assert "scope_name" not in jr_d and "engine" not in jr_d  # 其余 def 冗余已去（def 在 run_meta）
    # 消费端按 scope_id 对到 run_meta 里的定义
    defs = {j.scope_id: j for j in run_meta_from_dict(d["run_meta"]).jobs}
    assert defs[d["jobs"][0]["scope_id"]].scenarios[0].steps[1].text == "搜索 OpenAI"
    assert defs[d["jobs"][0]["scope_id"]].engine == "midscene"


def test_result_store_single_job_file_is_self_contained():
    # 一份判定明细是自包含形态（include_job=True 默认）：嵌完整 def，读者按运行态里的标识取回一份之后
    # 不读 run_meta 即可重建（与聚合 normalize 形态相对）。
    jr = _sample_run().details[0]
    d = job_result_to_dict(jr)                            # 默认 include_job=True
    assert "job" in d and "scenarios" in d["job"]         # 自包含：嵌完整 def
    jr2 = job_result_from_dict(d)                          # 不传 job=，从嵌套重建
    assert jr2.job.scenarios[0].steps[1].text == "搜索 OpenAI"
    assert jr2.scope_name == "wiki" and jr2.engine == "midscene"


def _device_job_result() -> JobResult:
    """一个设备 job 的判定明细，带样例 run 里没有的各项：会话记录与两个设备计量键、agent 工作时长、scenario 级产物、step 级失败原因
    与错误类型、job 级错误类型与说明。"""
    from gherkai_core.model import DeviceFarmRequest, SessionRecord, Target

    base = _job_def("android-web", "android-web", "midscene")
    job = Job(scope_id=base.scope_id, scope_name=base.scope_name, engine=base.engine, scenarios=base.scenarios,
              timeout_s=1500.0, target=Target(device="android", ui_kind="web"),
              device_request=DeviceFarmRequest(project_arn="arn:p", os_version="15", billing_method="METERED"))
    return JobResult(
        job=job, status=Status.ERROR, session_id="arn:session-1", total_time_worked_s=42.5, duration_ms=61000.0,
        error_type="worker_exited", message="worker 退出",
        report_refs=(ReportRef(kind="report", ref=ResourceUri("s3://b/k/index.html")),),
        scenarios=[
            ScenarioResult(
                scenario_id="android-web", status=Status.ERROR, duration_ms=60000.0,
                report_refs=(ReportRef(kind="video", ref=ResourceUri("s3://b/k/video.mp4"), label="录像"),),
                steps=[
                    StepResult(index=0, status=Status.ERROR, duration_ms=60000.0, votes=Votes(yes=1, total=3),
                               error_type="element_not_found", message="找不到搜索框",
                               report_refs=(ReportRef(kind="evidence", ref=ResourceUri("s3://b/k/e0.png")),)),
                    StepResult(index=1, status=Status.SKIPPED, shortcircuited=True),
                ],
            )
        ],
        sessions=[SessionRecord(session_id="arn:session-1", name="pixel-8", origin="created", release="confirmed",
                                observed_s=58.0, provider_minutes={"metered": 1.0},
                                device={"platform": "android", "model": "Pixel 8"})],
        device_observed_s=58.0, device_observed_missing=0,
    )


def test_job_result_round_trips_through_both_dict_forms():
    """判定明细经两种形态往返恒等：自包含形态从嵌入的 definition 重建；不嵌 definition 的形态由调用方给出 definition。样例 run 的每份
    明细都覆盖（step 的 shortcircuited、votes、step 级产物、各级时长、会话），另一份设备 job 的明细覆盖会话记录、设备计量与各级的
    错误类型与说明。"""
    details = [*_sample_run().details, _device_job_result()]
    steps = [st for jr in details for sr in jr.scenarios for st in sr.steps]
    # 样本确实带着要核对的各项：缺了哪一项，往返恒等就测不到它
    assert any(st.shortcircuited for st in steps) and any(st.votes for st in steps) and any(st.report_refs for st in steps)
    assert any(st.duration_ms is not None for st in steps) and any(jr.session_id for jr in details)
    assert any(jr.sessions for jr in details) and any(jr.device_observed_s is not None for jr in details)
    for jr in details:
        assert job_result_from_dict(job_result_to_dict(jr)) == jr
        assert job_result_from_dict(job_result_to_dict(jr, include_job=False), job=jr.job) == jr


# ---- LocalRunStore：create_run(meta,state) → load_run_meta/load_run_state 往返 ----
def test_run_store_create_load(tmp_path: Path, lock_holder):
    store = LocalRunStore(tmp_path / "runs", lock_holder=lock_holder)
    r = _sample_run("run-1")
    store.create_run(r.run_meta, r.state)
    run_dir = tmp_path / "runs" / "run-1"
    assert (run_dir / "run_meta.json").exists()
    assert (run_dir / "run_state.json").exists()
    # definition 读回
    meta = store.load_run_meta("run-1")
    assert meta is not None and meta.run_id == "run-1" and meta.created_at == "2026-06-29T00:00:00Z"
    assert len(meta.jobs) == 2 and meta.jobs[0].scope_id == "features/wiki.feature:6"
    # 运行态读回（status/血缘，不含判定明细）。jobs 是 Map（scope_id → JobState，ADR 0030），按 key 取。
    state = store.load_run_state("run-1")
    assert state is not None and state.status == Status.FAILED
    j0 = state.jobs["features/wiki.feature:6"]
    j1 = state.jobs["登录场景"]
    assert j0.scope_id == "features/wiki.feature:6" and j0.session_id == "sess-1"
    assert j0.status == Status.PASSED and j1.status == Status.FAILED


def test_run_store_load_missing_returns_none(tmp_path: Path):
    store = LocalRunStore(tmp_path / "runs")
    assert store.load_run_meta("nope") is None
    assert store.load_run_state("nope") is None


def test_run_state_timestamps_round_trip(tmp_path: Path, lock_holder):
    # started_at/ended_at 非 None 时也须经 create/load 完整保留（不止测 None 态）：直接造带时间戳的 RunState 测落盘往返。
    store = LocalRunStore(tmp_path / "runs", lock_holder=lock_holder)
    meta = _sample_run("run-ts").run_meta
    state = RunState(
        run_id="run-ts", status=Status.PASSED,
        jobs={"features/wiki.feature:6": JobState(scope_id="features/wiki.feature:6", status=Status.PASSED, session_id="sess-1")},
        started_at="2026-06-29T00:00:00Z", ended_at="2026-06-29T00:05:00Z",
    )
    store.create_run(meta, state)
    got = store.load_run_state("run-ts")
    assert got is not None
    assert got.started_at == "2026-06-29T00:00:00Z"
    assert got.ended_at == "2026-06-29T00:05:00Z"
    assert got == state  # 全字段等价


def test_run_state_omits_null_timestamps(tmp_path: Path, lock_holder):
    # omit-when-None：起止为 None（未取时钟的零落盘运行路径；正常 run 由 RunPersistence.begin/finalize 落起止，
    # ADR 0030）时，落盘 JSON **不写**这两个键（不是写 null）——避免"永远 null 的字段被当 bug"的体验
    # 噪音。round-trip 仍还原回 None。
    store = LocalRunStore(tmp_path / "runs", lock_holder=lock_holder)
    r = _sample_run("run-null")  # 样例的运行态不带起止 → None
    store.create_run(r.run_meta, r.state)
    raw = json.loads((tmp_path / "runs" / "run-null" / "run_state.json").read_text("utf-8"))
    assert "started_at" not in raw and "ended_at" not in raw  # 键缺席，非 null
    got = store.load_run_state("run-null")
    assert got is not None and got.started_at is None and got.ended_at is None  # 读回仍 None


# ---- LocalResultStore：每次保存一个文件，文件名只由标识构成（ADR 0030 决定三「点名」条）；两个 adapter 共有的性质在
# test_s3_result_store.py 对拍，这里只看本机的物理落点 ----
def test_result_store_save_load_job(tmp_path: Path):
    """每份明细存成 jobs/<标识>.json，按标识读回与存下的相等（判定明细与内嵌的 definition 都完整）；文件名里不带 scope_id，含 /、:
    与中文的 scope_id 不影响落点。"""
    store = LocalResultStore(tmp_path / "runs")
    r = _sample_run("run-2")
    ids = {jr.scope_id: f"{n:016x}" for n, jr in enumerate(r.details)}
    for jr in r.details:
        store.save_job_result("run-2", ids[jr.scope_id], jr)
    jobs_dir = tmp_path / "runs" / "run-2" / "jobs"
    assert sorted(p.name for p in jobs_dir.iterdir()) == sorted(f"{rid}.json" for rid in ids.values())
    for jr in r.details:
        got = store.load_job_result("run-2", ids[jr.scope_id])
        assert got == jr and got.job.scenarios[0].steps[1].text == "搜索 OpenAI"


def test_result_store_id_stays_one_file_under_jobs(tmp_path: Path):
    """标识按不透明标识符编码成文件名里的一段：含 / 与 .. 的值（只可能出自被手改过的运行态）也只落成 jobs/ 之下的一个文件，不造子目录、
    不逃出 jobs/，按同一个值读得回；scope_id 含 / 同样不进路径。"""
    from urllib.parse import quote

    store = LocalResultStore(tmp_path / "runs")
    jr = JobResult(job=_job_def("a/b/c:9", "anchor", "midscene"), status=Status.PASSED)
    store.save_job_result("run-3", "../x/y", jr)
    written = [p.relative_to(tmp_path) for p in tmp_path.rglob("*") if p.is_file()]
    assert written == [Path("runs", "run-3", "jobs", quote("../x/y", safe="") + ".json")]
    assert store.load_job_result("run-3", "../x/y") == jr


def test_result_store_reads_none_when_the_file_is_gone_after_a_probe(tmp_path: Path, monkeypatch):
    """读的是文件本身、接住 FileNotFoundError，不先探测存在再读：这里让存在性探测一律答「在」，固定出「探测时还在、读时已被删」的
    先后，读回照样是 None，不冒出未归类的异常。"""
    store = LocalResultStore(tmp_path / "runs")
    store.save_job_result("run-g", "0000000000000001", JobResult(job=_job_def("s", "s", "midscene"), status=Status.PASSED))
    monkeypatch.setattr(Path, "exists", lambda self, *a, **k: True)
    monkeypatch.setattr(Path, "is_file", lambda self, *a, **k: True)
    assert store.load_job_result("run-g", "0000000000000002") is None
    assert store.load_job_result("run-missing", "0000000000000001") is None


def test_result_store_load_lets_other_read_failures_through(tmp_path: Path):
    """只有「这个标识下没有文件」读作 None；别的读取失败照常抛出（这里落点被一个目录占住，读它抛 IsADirectoryError）。"""
    store = LocalResultStore(tmp_path / "runs")
    (tmp_path / "runs" / "run-d" / "jobs" / "0000000000000001.json").mkdir(parents=True)
    with pytest.raises(IsADirectoryError):
        store.load_job_result("run-d", "0000000000000001")


# ---- RunStore 生命周期写：create_run → update_job_state（执行中）→ commit_job_states（终态，最后一个使 run 成为终态；ADR 0030 决定四）----
def _initial_state(run_id: str, scope_ids: list[str]) -> RunState:
    """run 开始时的初始态：各 job 摆 pending、总 pending、起止未填。"""
    return RunState(
        run_id=run_id, status=Status.PENDING,
        jobs={sid: JobState(scope_id=sid, status=Status.PENDING) for sid in scope_ids},
        started_at="2026-07-01T00:00:00Z",
    )


def test_realtime_write_lifecycle(tmp_path: Path, lock_holder):
    store = LocalRunStore(tmp_path / "runs", lock_holder=lock_holder)
    meta = _sample_run("rt-run").run_meta
    scope_ids = ["features/wiki.feature:6", "登录场景"]

    # 1) 开始：写 definition + 全 pending 初始态
    store.create_run(meta, _initial_state("rt-run", scope_ids))
    s0 = store.load_run_state("rt-run")
    assert s0 is not None and s0.status == Status.PENDING
    assert all(js.status == Status.PENDING for js in s0.jobs.values())
    assert store.load_run_meta("rt-run") is not None  # definition 也落了

    # 2) 第一个 job 开始运行 → running（带血缘）；中途读得到「部分完成态」（pending/running 混存）
    store.update_job_state("rt-run", JobState("features/wiki.feature:6", Status.RUNNING, session_id="sess-1"))
    mid = store.load_run_state("rt-run")
    assert mid is not None
    assert mid.jobs["features/wiki.feature:6"].status == Status.RUNNING
    assert mid.jobs["features/wiki.feature:6"].session_id == "sess-1"
    assert mid.jobs["登录场景"].status == Status.PENDING  # 另一个还没动——Map 单元素更新不互相污染
    assert mid.status == Status.RUNNING  # job 离开 pending 时 run 级已是 running（ADR 0034 机制三），终态待 finalize

    # 3) 第一个 job 完成：终态写记下它，另一个还没结束，run 仍 running、没有结束时刻
    assert store.commit_job_states("rt-run", [JobState("features/wiki.feature:6", Status.PASSED, session_id="sess-1")],
                                   ended_at="2026-07-01T00:04:00Z") is CommitOutcome.OPEN
    s2 = store.load_run_state("rt-run")
    assert s2 is not None
    assert s2.jobs["features/wiki.feature:6"].status == Status.PASSED
    assert (s2.status, s2.ended_at) == (Status.RUNNING, None)

    # 4) 最后一个 job 完成：这次终态写使 run 成为终态，run 状态按取法写下，同一次写下结束时刻；各 job 态保留
    assert store.commit_job_states("rt-run", [JobState("登录场景", Status.FAILED)],
                                   ended_at="2026-07-01T00:05:00Z") is CommitOutcome.ENDED_RUN
    final = store.load_run_state("rt-run")
    assert final is not None
    assert final.status == Status.FAILED
    assert final.ended_at == "2026-07-01T00:05:00Z"
    assert final.started_at == "2026-07-01T00:00:00Z"  # create_run 填的起点保留
    assert final.jobs["features/wiki.feature:6"] == JobState("features/wiki.feature:6", Status.PASSED, session_id="sess-1")
    assert final.jobs["登录场景"].status == Status.FAILED


def test_update_job_state_before_create_raises(tmp_path: Path):
    # 未 create_run 就写 → 执行中的写与终态写报错（须先建初始态，不静默吞）；结束写写不成；都不臆造运行态
    from gherkai_core.run_status import RUN_ENDINGS

    store = LocalRunStore(tmp_path / "runs")
    with pytest.raises(FileNotFoundError):
        store.update_job_state("nope", JobState("s", Status.RUNNING))
    with pytest.raises(FileNotFoundError):
        store.commit_job_states("nope", [JobState("s", Status.PASSED)], ended_at="t")
    assert store.end_run("nope", RUN_ENDINGS["deadline"], ended_at="t") is False
    assert not (tmp_path / "runs" / "nope").exists()


def test_job_timeout_s_round_trip():
    # Job.timeout_s（ADR 0034「job timeout」节）：键恒在（键集固定，ADR 0037 决策 7），值恒为有限正数、往返不丢；
    # 落盘的 null 是定义违约，桌面 job 也一样（ADR 0054 决策十：不再有「不超时」）
    from gherkai_core.errors import DefinitionContractError
    from gherkai_core.serialize import job_from_dict, job_to_dict
    j = _job_def("s", "s", "midscene")
    jt = Job(scope_id="t", scope_name="t", engine="midscene", scenarios=j.scenarios, timeout_s=90.0)
    assert job_to_dict(jt)["timeout_s"] == 90.0
    assert job_from_dict(job_to_dict(jt)).timeout_s == 90.0
    d = job_to_dict(jt)
    d["timeout_s"] = None
    with pytest.raises(DefinitionContractError, match="墙钟预算须为有限正数"):
        job_from_dict(d)


def test_job_target_and_device_request_round_trip_and_fixed_keys():
    """Job.target / device_request（ADR 0048 决策 3）：桌面 job 两键恒在——target 写 desktop/web、device_request 写 null（键集固定，
    ADR 0037 决策 7）；android/web 与 ios/app（带 device_request）往返恒等；plan 形态的应用条目只写 alias 与 app_id。"""
    from gherkai_core.model import AppRef, DeviceFarmRequest, Target
    from gherkai_core.serialize import job_from_dict, job_to_dict

    j = _job_def("s", "s", "midscene")
    d = job_to_dict(j)
    assert d["target"] == {"device": "desktop", "ui_kind": "web"} and d["device_request"] is None
    assert job_from_dict(d).target == Target() and job_from_dict(d).device_request is None
    dr = DeviceFarmRequest(project_arn="arn:p", os_version="15", billing_method="METERED")
    aw = Job(scope_id="aw", scope_name="aw", engine="midscene", scenarios=j.scenarios, timeout_s=1500.0,
             target=Target(device="android", ui_kind="web"), device_request=dr)
    assert job_from_dict(job_to_dict(aw)) == aw
    assert set(job_to_dict(aw)["device_request"]) == {"provider", "billing_method", "project_arn", "acquire_timeout_s", "os_version"}
    ia = Job(scope_id="ia", scope_name="ia", engine="midscene", scenarios=j.scenarios, timeout_s=900.0,
             target=Target(device="ios", ui_kind="app", app=AppRef(alias="shop", app_id="com.example.Shop", bucket="b", key="k", sha256="h")),
             device_request=DeviceFarmRequest(project_arn="arn:p", device_arn="arn:d", billing_method="UNMETERED"))
    assert job_from_dict(job_to_dict(ia)) == ia
    plan_form = Job(scope_id="p", scope_name="p", engine="midscene", scenarios=j.scenarios, timeout_s=900.0,
                    target=Target(device="ios", ui_kind="app", app=AppRef(alias="shop", app_id="com.example.Shop")))
    assert job_to_dict(plan_form)["target"]["app"] == {"alias": "shop", "app_id": "com.example.Shop"}  # 位置三项省略


@pytest.mark.parametrize("patch, match", [
    (lambda d: d.update(device_request=None), "非桌面目标当且仅当带设备请求"),
    (lambda d: d.pop("device_request"), "缺键 device_request"),   # 键集固定：缺键是定义违约、不是「无设备请求」
    (lambda d: d["device_request"].update(device_arn="arn:d"), "恰给一个"),
    (lambda d: d["device_request"].pop("os_version"), "恰给一个"),
    (lambda d: d["device_request"].update(project_arn=""), "缺 project_arn"),
    (lambda d: d["device_request"].update(acquire_timeout_s=0), "有限正数"),
    (lambda d: d["target"].update(ui_kind="app"), "必须带应用条目"),
    (lambda d: d.update(timeout_s=None), "墙钟预算须为有限正数"),
    (lambda d: d.pop("timeout_s"), "缺键 timeout_s"),
])
def test_job_from_dict_rejects_malformed_device_definitions(patch, match):
    """推进器读 definition 时的结构校验（ADR 0048 决策 3）：非桌面却缺设备请求、ARN 与版本同给或同缺、project_arn 为空、
    预算非有限正数、应用目标缺应用条目、没有墙钟预算，都拒绝。"""
    from gherkai_core.errors import DefinitionContractError
    from gherkai_core.model import DeviceFarmRequest, Target
    from gherkai_core.serialize import job_from_dict, job_to_dict

    j = _job_def("s", "s", "midscene")
    aw = Job(scope_id="aw", scope_name="aw", engine="midscene", scenarios=j.scenarios, timeout_s=1500.0,
             target=Target(device="android", ui_kind="web"), device_request=DeviceFarmRequest(project_arn="arn:p", os_version="15", billing_method="METERED"))
    d = job_to_dict(aw)
    patch(d)
    with pytest.raises(DefinitionContractError, match=match):
        job_from_dict(d)


def _ios_app_job(scenarios, **over):
    from gherkai_core.model import AppRef, DeviceFarmRequest, Target

    base = dict(scope_id="ia", scope_name="ia", engine="midscene", scenarios=scenarios, timeout_s=900.0,
                target=Target(device="ios", ui_kind="app", app=AppRef(alias="shop", app_id="com.example.Shop", bucket="b", key="k", sha256="h")),
                device_request=DeviceFarmRequest(project_arn="arn:p", device_arn="arn:d", billing_method="UNMETERED"))
    base.update(over)
    return Job(**base)


@pytest.mark.parametrize("field", ["alias", "app_id", "bucket", "key", "sha256"])
@pytest.mark.parametrize("bad", [None, "", 7], ids=["missing", "empty", "wrong-type"])
def test_validate_definition_rejects_each_incomplete_app_field(field, bad):
    """写前校验（ADR 0048 决策 3）：应用条目五项逐项缺失、空值、错类型都拒绝——直接调校验函数，不只经读端。"""
    import dataclasses

    from gherkai_core.errors import DefinitionContractError
    from gherkai_core.target import validate_job_definition

    j = _job_def("s", "s", "midscene")
    good = _ios_app_job(j.scenarios)
    validate_job_definition(good)  # 完整形态通过
    app = dataclasses.replace(good.target.app, **{field: bad})
    bad_job = dataclasses.replace(good, target=dataclasses.replace(good.target, app=app))
    with pytest.raises(DefinitionContractError, match=f"应用条目缺 {field}"):
        validate_job_definition(bad_job)


@pytest.mark.parametrize("over, match", [
    (dict(device_request=None), "非桌面目标当且仅当带设备请求"),
    (dict(timeout_s=None), "墙钟预算须为有限正数"),
    (dict(timeout_s=0), "墙钟预算须为有限正数"),
    (dict(timeout_s=float("inf")), "有限正数"),
    (dict(timeout_s=10 ** 400), "有限正数"),  # 超出 float 范围的整数：不是 OverflowError 漏出去
])
def test_validate_definition_rejects_device_job_variants(over, match):
    from gherkai_core.errors import DefinitionContractError
    from gherkai_core.target import validate_job_definition

    j = _job_def("s", "s", "midscene")
    with pytest.raises(DefinitionContractError, match=match):
        validate_job_definition(_ios_app_job(j.scenarios, **over))


@pytest.mark.parametrize("patch, match", [
    (dict(device_arn=123), "device_arn 须为非空文本或不设"),  # 错类型不当作「未提供」
    (dict(device_arn=[]), "device_arn 须为非空文本或不设"),
    (dict(device_arn=None, os_version=None), "恰给一个"),
    (dict(os_version="15"), "恰给一个"),  # 与已有的 device_arn 两个都给
    (dict(project_arn=None), "缺 project_arn"),
    (dict(billing_method=None), "缺 billing_method"),
    (dict(acquire_timeout_s=10 ** 400), "有限正数"),
    (dict(acquire_timeout_s=True), "有限正数"),
    (dict(provider="other"), "服务商未知"),
])
def test_validate_definition_rejects_device_request_variants(patch, match):
    import dataclasses

    from gherkai_core.errors import DefinitionContractError
    from gherkai_core.target import validate_job_definition

    j = _job_def("s", "s", "midscene")
    good = _ios_app_job(j.scenarios)
    bad = dataclasses.replace(good, device_request=dataclasses.replace(good.device_request, **patch))
    with pytest.raises(DefinitionContractError, match=match):
        validate_job_definition(bad)


def test_validate_definition_rejects_desktop_with_device_request_or_app_and_web_with_app():
    """「当且仅当」的反向分支：桌面 job 带设备请求、桌面带应用条目、网页界面带应用条目、应用界面无应用条目，都拒绝；错类型的 device 也拒绝。"""
    import dataclasses

    from gherkai_core.errors import DefinitionContractError
    from gherkai_core.model import AppRef, DeviceFarmRequest, Target
    from gherkai_core.target import validate_job_definition

    j = _job_def("s", "s", "midscene")
    app = AppRef(alias="a", app_id="b", bucket="c", key="d", sha256="e")
    cases = [
        (Job(scope_id="d", scope_name="d", engine="midscene", scenarios=j.scenarios, device_request=DeviceFarmRequest(project_arn="p", os_version="15", billing_method="METERED"), timeout_s=300.0), "非桌面目标当且仅当带设备请求"),
        (Job(scope_id="d", scope_name="d", engine="midscene", scenarios=j.scenarios, target=Target(device="desktop", ui_kind="app", app=app), timeout_s=300.0), "不是合法组合"),
        (Job(scope_id="d", scope_name="d", engine="midscene", scenarios=j.scenarios, timeout_s=900.0, target=Target(device="android", ui_kind="web", app=app),
             device_request=DeviceFarmRequest(project_arn="p", os_version="15", billing_method="METERED")), "为网页时不得带"),
        (Job(scope_id="d", scope_name="d", engine="midscene", scenarios=j.scenarios, timeout_s=900.0, target=Target(device="android", ui_kind="app", app=None),
             device_request=DeviceFarmRequest(project_arn="p", os_version="15", billing_method="METERED")), "必须带应用条目"),
        (dataclasses.replace(_ios_app_job(j.scenarios), target=Target(device=[], ui_kind="web")), "不是合法组合"),  # 错类型不抛 TypeError
    ]
    for job, match in cases:
        with pytest.raises(DefinitionContractError, match=match):
            validate_job_definition(job)


@pytest.mark.parametrize("mutate, match", [
    (lambda d: d.update(target="android/web"), "形态不对"),                      # target 不是对象
    (lambda d: d["target"].pop("device"), "不是合法组合"),                        # 缺 device
    (lambda d: d["target"].pop("ui_kind"), "不是合法组合"),
    (lambda d: d["target"].update(app="shop"), "形态不对"),                       # app 不是对象
    (lambda d: d["target"]["app"].pop("alias"), "应用条目缺 alias"),
    (lambda d: d["target"]["app"].pop("app_id"), "应用条目缺 app_id"),
    (lambda d: d.update(device_request="x"), "形态不对"),
    (lambda d: d["device_request"].pop("project_arn"), "缺 project_arn"),
    (lambda d: d["device_request"].pop("billing_method"), "缺 billing_method"),   # 读端不补缺省值
    (lambda d: d["device_request"].pop("acquire_timeout_s"), "有限正数"),
    (lambda d: d["device_request"].pop("provider"), "服务商未知"),
])
def test_job_from_dict_maps_missing_keys_and_wrong_shapes_to_definition_error(mutate, match):
    """读时校验（ADR 0048 决策 3）：键缺失与形态不对也归 DefinitionContractError（不漏 KeyError / TypeError），读端不替缺键补缺省值。"""
    from gherkai_core.errors import DefinitionContractError
    from gherkai_core.serialize import job_from_dict, job_to_dict

    j = _job_def("s", "s", "midscene")
    d = job_to_dict(_ios_app_job(j.scenarios))
    mutate(d)
    with pytest.raises(DefinitionContractError, match=match):
        job_from_dict(d)


def test_job_to_dict_keeps_target_for_illegal_desktop_app_so_read_side_can_reject():
    """写端总是写出 target 键（桌面也写 desktop/web，键集固定，ADR 0037 决策 7）：非法的桌面应用目标原样写出、由读端拒绝，不会在往返后变成合法的 desktop/web。"""
    from gherkai_core.errors import DefinitionContractError
    from gherkai_core.model import AppRef, Target
    from gherkai_core.serialize import job_from_dict, job_to_dict

    j = _job_def("s", "s", "midscene")
    bad = Job(scope_id="d", scope_name="d", engine="midscene", scenarios=j.scenarios,
              target=Target(device="desktop", ui_kind="app", app=AppRef(alias="a", app_id="b", bucket="c", key="d", sha256="e")), timeout_s=300.0)
    d = job_to_dict(bad)
    assert "target" in d
    with pytest.raises(DefinitionContractError, match="不是合法组合"):
        job_from_dict(d)


def test_job_from_dict_rejects_incomplete_app_entry_and_desktop_with_app():
    from gherkai_core.errors import DefinitionContractError
    from gherkai_core.model import AppRef, DeviceFarmRequest, Target
    from gherkai_core.serialize import job_from_dict, job_to_dict

    j = _job_def("s", "s", "midscene")
    dr = DeviceFarmRequest(project_arn="arn:p", device_arn="arn:d", billing_method="METERED")
    for app in (AppRef(alias="shop", app_id="x"), AppRef(alias="shop", app_id="x", bucket="b", key="k", sha256=""),
                AppRef(alias="", app_id="x", bucket="b", key="k", sha256="h")):
        bad = Job(scope_id="ia", scope_name="ia", engine="midscene", scenarios=j.scenarios, timeout_s=900.0,
                  target=Target(device="ios", ui_kind="app", app=app), device_request=dr)
        with pytest.raises(DefinitionContractError, match="应用条目"):
            job_from_dict(job_to_dict(bad))
    d = job_to_dict(j)
    d["target"] = {"device": "desktop", "ui_kind": "app", "app": {"alias": "a", "app_id": "b", "bucket": "c", "key": "d", "sha256": "e"}}
    with pytest.raises(DefinitionContractError, match="不是合法组合"):
        job_from_dict(d)


def test_run_meta_extra_http_headers_round_trip():
    # RunMeta.extra_http_headers（ADR 0035 决策 4）：非空往返不丢；None 与空表都写 null、读回 None（键集固定，ADR 0037 决策 7；空表与 None 同义，都是不注入额外头）
    import dataclasses

    from gherkai_core.serialize import run_meta_from_dict, run_meta_to_dict
    meta = _sample_run("h-run").run_meta
    assert run_meta_to_dict(meta)["extra_http_headers"] is None  # 默认 None → null（键集固定，ADR 0037 决策 7）
    assert run_meta_from_dict(run_meta_to_dict(meta)).extra_http_headers is None
    # 空 tuple 与 None 语义合一（都是「不注入额外头」）：同样写 null、读回 None，不落 {} 也不变形出 ()
    empty = dataclasses.replace(meta, extra_http_headers=())
    assert run_meta_to_dict(empty)["extra_http_headers"] is None
    assert run_meta_from_dict(run_meta_to_dict(empty)).extra_http_headers is None
    meta2 = dataclasses.replace(meta, extra_http_headers=(("ngrok-skip-browser-warning", "1"),))
    got = run_meta_from_dict(run_meta_to_dict(meta2))
    assert got.extra_http_headers == (("ngrok-skip-browser-warning", "1"),)


def test_run_meta_max_concurrency_round_trip():
    # RunMeta.max_concurrency（ADR 0034 机制四）：带值往返不丢；None 写 null（键集固定，ADR 0037 决策 7），表示提交侧没有给，推进器按各自口径回落
    import dataclasses

    from gherkai_core.serialize import run_meta_from_dict, run_meta_to_dict
    meta = _sample_run("mc-run").run_meta
    assert run_meta_to_dict(meta)["max_concurrency"] is None  # 默认 None → null
    assert run_meta_from_dict(run_meta_to_dict(meta)).max_concurrency is None
    meta3 = dataclasses.replace(meta, max_concurrency=3)
    assert run_meta_to_dict(meta3)["max_concurrency"] == 3
    assert run_meta_from_dict(run_meta_to_dict(meta3)).max_concurrency == 3
    # 1 也必须落键（判真会把它当 None 省掉是另一码事，但 0 才是判真的真陷阱）：
    # `is not None` 判，于是 0 忠实往返、不被悄悄变形成 None（语义校验归组合根，序列化层不改值）
    zero = dataclasses.replace(meta, max_concurrency=0)
    assert run_meta_to_dict(zero)["max_concurrency"] == 0
    assert run_meta_from_dict(run_meta_to_dict(zero)).max_concurrency == 0


def test_run_meta_steps_dir_round_trip():
    """RunMeta.steps_dir：带值往返不丢；None 写 null（键集固定，ADR 0037 决策 7；没有使用方 step 时为 None，云端后端恒为 None）。

    载体在 definition 的理由：起 worker 的两个 local 宿主（同步 run / 后台推进进程）
    CWD 各不相同，只有随 definition 走才对两者一致（core 只搬运、不消费语义）。
    """
    import dataclasses

    from gherkai_core.serialize import run_meta_from_dict, run_meta_to_dict
    meta = _sample_run("sd-run").run_meta
    assert run_meta_to_dict(meta)["steps_dir"] is None  # 默认 None → null
    assert run_meta_from_dict(run_meta_to_dict(meta)).steps_dir is None
    meta2 = dataclasses.replace(meta, steps_dir="/abs/project/steps")
    assert run_meta_to_dict(meta2)["steps_dir"] == "/abs/project/steps"
    assert run_meta_from_dict(run_meta_to_dict(meta2)).steps_dir == "/abs/project/steps"
    # `is not None` 判（同 max_concurrency）：空串这类无意义值也忠实往返、不在序列化层悄悄变形成「缺失」
    blank = dataclasses.replace(meta, steps_dir="")
    assert run_meta_to_dict(blank)["steps_dir"] == ""
    assert run_meta_from_dict(run_meta_to_dict(blank)).steps_dir == ""


def test_run_meta_worker_fields_round_trip():
    """RunMeta.worker_variant / worker_task_defs（ADR 0038）：带值往返不丢；None 写 null（键集固定，ADR 0037 决策 7；本机后端两者都为 None）。

    载体在 definition 的理由与 max_concurrency 同源（ADR 0034 机制四「`max_concurrency` 随 definition 走 + 推进器侧 cap」段，
    另见 ADR 0038「运行时与 preflight」节「选择进 definition」条）：起 task 的宿主（两个推进器 Lambda：kicker / reconciler）
    与提交进程分离，只有随 META 持久化才到得了推进器；且「用的是哪套确定性 step 集」影响判定可复现性、本就属 run 定义。
    """
    import dataclasses

    from gherkai_core.serialize import run_meta_from_dict, run_meta_to_dict
    meta = _sample_run("wk-run").run_meta
    d0 = run_meta_to_dict(meta)
    assert d0["worker_variant"] is None and d0["worker_task_defs"] is None  # 默认 None → 双双 null
    got0 = run_meta_from_dict(d0)
    assert got0.worker_variant is None and got0.worker_task_defs is None

    arns = {"novaact": "arn:aws:ecs:us-east-1:1:task-definition/gherkai-novaact-worker:7",
            "midscene": "arn:aws:ecs:us-east-1:1:task-definition/gherkai-midscene-worker:3"}
    meta2 = dataclasses.replace(meta, worker_variant="login", worker_task_defs=arns)
    d2 = run_meta_to_dict(meta2)
    assert d2["worker_variant"] == "login" and d2["worker_task_defs"] == arns
    got2 = run_meta_from_dict(d2)
    assert got2.worker_variant == "login" and got2.worker_task_defs == arns
    assert got2 == meta2  # 逐字段恒等（往返忠实）

    # 各自独立（序列化层不替语义层做「有 A 必有 B」的把关）
    only_variant = dataclasses.replace(meta, worker_variant="base")
    assert run_meta_to_dict(only_variant)["worker_variant"] == "base"
    assert run_meta_to_dict(only_variant)["worker_task_defs"] is None
    # `is not None` 判（同 steps_dir）：空 dict 也忠实往返、不被悄悄变形成「缺失」
    empty = dataclasses.replace(meta, worker_task_defs={})
    assert run_meta_to_dict(empty)["worker_task_defs"] == {}
    assert run_meta_from_dict(run_meta_to_dict(empty)).worker_task_defs == {}


def test_run_meta_extra_http_headers_multiple_normalize_at_write_side():
    """≥2 个 header：写端按键排序规范化、读端原样保序 → 键值不丢、落盘键序确定，再往返逐字恒等。

    单 header 遮不住的两处：读端若 sorted 则「落盘顺序不等于读回顺序」（from_dict 不是 to_dict 的逆）；
    写端若原样则落盘内容随内存键序漂（同一份 header 表两种落盘形态）。
    """
    import dataclasses

    from gherkai_core.serialize import run_meta_from_dict, run_meta_to_dict
    meta = _sample_run("h2-run").run_meta
    hdrs = (("x-tunnel", "b"), ("ngrok-skip-browser-warning", "1"))  # 非字典序（x- 在前）
    meta2 = dataclasses.replace(meta, extra_http_headers=hdrs)
    d = run_meta_to_dict(meta2)
    assert list(d["extra_http_headers"]) == ["ngrok-skip-browser-warning", "x-tunnel"]  # 写端规范化
    got = run_meta_from_dict(d)
    assert dict(got.extra_http_headers) == dict(hdrs)  # 键值不丢
    assert got.extra_http_headers == (("ngrok-skip-browser-warning", "1"), ("x-tunnel", "b"))  # 读端保落盘序
    # 规范形上往返逐字恒等（写端规范化，故幂等）
    assert run_meta_from_dict(run_meta_to_dict(got)).extra_http_headers == got.extra_http_headers
    # 读端忠实还原落盘键序（手改落盘、键序非字典序）——若读端也 sorted，这条即挂
    unsorted = {**run_meta_to_dict(meta), "extra_http_headers": {"x-tunnel": "b", "ngrok-skip-browser-warning": "1"}}
    assert run_meta_from_dict(unsorted).extra_http_headers == (("x-tunnel", "b"), ("ngrok-skip-browser-warning", "1"))


# ---- definition 的 run 记录格式版本与必有键（ADR 0037 决策 7）----

def test_definition_schema_version_is_written_and_read_end_accepts_only_its_own():
    """写端恒写整数 schema_version；读端只认当前这一个：缺键读作 0 拒绝、高于拒绝（带原样的写出版本）、不是整数即定义违约；
    版本核在最前，版本不符时不再看别的键。"""
    from gherkai_core.errors import DefinitionContractError, UnsupportedDefinitionSchema
    from gherkai_core.serialize import RUN_RECORD_FORMAT_VERSION, run_meta_from_dict, run_meta_to_dict

    d = run_meta_to_dict(_sample_run("v").run_meta)
    assert d["schema_version"] == RUN_RECORD_FORMAT_VERSION == 2 and d["cli_version"] is None
    assert run_meta_from_dict(d).run_id == "v"
    with pytest.raises(UnsupportedDefinitionSchema) as ei:
        run_meta_from_dict({k: v for k, v in d.items() if k != "schema_version"})
    assert (ei.value.found, ei.value.supported, ei.value.cli_version) == (0, 2, None)
    with pytest.raises(UnsupportedDefinitionSchema) as ei:
        run_meta_from_dict({**d, "schema_version": 3, "cli_version": "9.9.0"})
    assert ei.value.found == 3 and ei.value.cli_version == "9.9.0"
    # 异常的文字只进日志，同样只陈述两边的记录格式版本：不分哪一边更新、不给出路（ADR 0037 决策 7 总则 4）；写出版本由说明按字段拼出
    assert str(ei.value) == "提交记录的 run 记录格式版本是 3，本读端读写的是 2"
    with pytest.raises(UnsupportedDefinitionSchema) as ei:
        run_meta_from_dict({**d, "schema_version": 3, "cli_version": 17})
    assert ei.value.cli_version == 17  # 写出版本原样带出、不核类型：说明里怎样写由拼句的一处定
    # 1 不是本格式，同样拒读：读端只认本格式的 run 记录格式版本、不分方向（ADR 0037 决策 7 总则 1）
    with pytest.raises(UnsupportedDefinitionSchema) as ei:
        run_meta_from_dict({**d, "schema_version": 1})
    assert (ei.value.found, ei.value.supported) == (1, 2)
    with pytest.raises(UnsupportedDefinitionSchema) as ei:
        run_meta_from_dict({**d, "schema_version": 0})  # 显式的 0 与缺键同样是不认的版本，不是定义违约
    assert ei.value.found == 0
    # 与本格式的号数值相等的 "2" 与 2.0（Python 里 2.0 == 2）也是定义违约：先核类型、再比版本，比相等在前就会把它当作本格式读出
    for bad in (str(RUN_RECORD_FORMAT_VERSION), float(RUN_RECORD_FORMAT_VERSION), "1", 1.0, True, None):
        with pytest.raises(DefinitionContractError, match="schema_version 须为整数"):
            run_meta_from_dict({**d, "schema_version": bad})
    with pytest.raises(UnsupportedDefinitionSchema):
        run_meta_from_dict({"schema_version": 3})  # 版本不符先于缺键


@pytest.mark.parametrize("key", ["cli_version", "run_id", "created_at", "deadline_at", "jobs",
                                 "extra_http_headers", "max_concurrency", "steps_dir", "worker_variant", "worker_task_defs",
                                 "session_warmup_url"])
def test_definition_run_level_keys_are_all_required(key):
    """run 级各键都是必有键：任一键缺失都是定义违约（不用缺省值兜），不适用的值写 null。worker_protocol_version 缺键的整句见
    `test_a_worker_protocol_version_that_is_absent_or_not_an_integer_is_a_definition_contract_error`。"""
    from gherkai_core.errors import DefinitionContractError
    from gherkai_core.serialize import run_meta_from_dict, run_meta_to_dict

    d = run_meta_to_dict(_sample_run("k").run_meta)
    d.pop(key)
    with pytest.raises(DefinitionContractError) as ei:
        run_meta_from_dict(d)
    # 异常的文字只进日志：说清缺了哪个键与必有键的规则
    assert str(ei.value).startswith(f"definition 里的 run_meta 缺键 {key}（必有键恒写，不适用的值写 null）；已有键 ")


@pytest.mark.parametrize("key", ["scope_id", "scope_name", "engine", "scenarios", "assertion_votes", "timeout_s", "target", "device_request"])
def test_definition_job_level_keys_are_all_required(key):
    from gherkai_core.errors import DefinitionContractError
    from gherkai_core.serialize import run_meta_from_dict, run_meta_to_dict

    d = run_meta_to_dict(_sample_run("jk").run_meta)
    d["jobs"][0].pop(key)
    with pytest.raises(DefinitionContractError, match=f"缺键 {key}"):
        run_meta_from_dict(d)


@pytest.mark.parametrize("engine", ["selenium", "", None, "NovaAct"])
def test_definition_job_engine_outside_the_closed_set_is_a_contract_error(engine):
    """job 的 engine 是封闭集合（`model.ENGINES`）：集合外的值（selenium，以及空串、null、大小写不同）读运行定义时按定义违约拒绝（ADR
    0037 决策 7「读的一方」封闭集合的新值拒绝）：抛的类型恰为 DefinitionContractError，说明点名现值与可取的两个引擎名。集合里的每个值
    照常读出。"""
    from gherkai_core.errors import DefinitionContractError
    from gherkai_core.model import ENGINES
    from gherkai_core.serialize import run_meta_from_dict, run_meta_to_dict

    d = run_meta_to_dict(_sample_run("eng").run_meta)
    for known in ENGINES:
        d["jobs"][0]["engine"] = known
        assert run_meta_from_dict(d).jobs[0].engine == known
    d["jobs"][0]["engine"] = engine
    assert outcome(run_meta_from_dict, d) == Raised(
        DefinitionContractError, f"definition 里 job 的 engine 不是认得的引擎名（现为 {engine!r}，可取 ['novaact', 'midscene']）")


def test_definition_target_must_be_an_object_even_for_desktop():
    from gherkai_core.errors import DefinitionContractError
    from gherkai_core.serialize import run_meta_from_dict, run_meta_to_dict

    d = run_meta_to_dict(_sample_run("t").run_meta)
    d["jobs"][0]["target"] = None
    with pytest.raises(DefinitionContractError, match="target"):
        run_meta_from_dict(d)


def test_run_meta_cli_version_and_session_warmup_url_round_trip():
    import dataclasses

    from gherkai_core.serialize import run_meta_from_dict, run_meta_to_dict
    meta = _sample_run("cv").run_meta
    d = run_meta_to_dict(meta)
    assert d["cli_version"] is None and d["session_warmup_url"] is None
    meta2 = dataclasses.replace(meta, cli_version="1.5.0",
                                session_warmup_url="https://h.example/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=T")
    d2 = run_meta_to_dict(meta2)
    assert d2["cli_version"] == "1.5.0" and d2["session_warmup_url"].endswith("=T")
    assert run_meta_from_dict(d2) == meta2


def test_a_run_meta_built_without_a_worker_protocol_version_is_a_type_error():
    """运行定义记下的 worker 协议版本是必有字段、没有缺省值（ADR 0037 决策 7「运行定义记下 worker_protocol_version」）：漏给即构造失败，
    抛 TypeError，整句是解释器对缺一个位置参数的原话，不会静默写出一个别的值。"""
    assert outcome(RunMeta, run_id="r", created_at="t", jobs=(), deadline_at="2026-06-29T02:15:00+00:00") == Raised(
        TypeError, "RunMeta.__init__() missing 1 required positional argument: 'worker_protocol_version'")


def _protocol_meta(version: int) -> RunMeta:
    """没有 job、run 级可选项都不给的运行定义，记下的 worker 协议版本为 version。"""
    return RunMeta(run_id="r", created_at="t", jobs=(), deadline_at="2026-06-29T02:15:00+00:00", worker_protocol_version=version)


def _typed(value):
    """值连同每一个标量的类型：映射逐键展开，列表、元组与数据类（按字段）逐层展开并带上自己的类型，标量写成 (类型, 值)。按它比，2 与
    2.0、1 与 True 都不相等。"""
    if hasattr(value, "__dataclass_fields__") and not isinstance(value, type):
        return type(value), {name: _typed(getattr(value, name)) for name in value.__dataclass_fields__}
    if isinstance(value, dict):
        return {key: _typed(v) for key, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value), [_typed(v) for v in value]
    return type(value), value


@pytest.mark.parametrize("version", [2, 7])
def test_a_worker_protocol_version_is_written_and_read_back_as_it_is(version):
    """`worker_protocol_version` 原样写出、原样读回：run_meta_to_dict 写出的 dict 整份带着这个键；读端只核它是整数、不与本方比，本方的 2
    与别的整数 7 一样读出（比值的是后端的闸与 explain，ADR 0037 决策 7「运行定义记下 worker_protocol_version」）。run_meta_from_dict
    读回与原对象相等，先写成 JSON 文本、再经 definition_from_json 读回也相等。dict 与读回的对象都按值连同类型比（`_typed`：记下的号是
    整数，不是 2.0 或 True）。"""
    from gherkai_core.serialize import definition_from_json, run_meta_to_dict

    meta = _protocol_meta(version)
    d = run_meta_to_dict(meta)
    assert _typed(d) == _typed({
        "schema_version": 2, "cli_version": None, "worker_protocol_version": version, "run_id": "r", "created_at": "t",
        "deadline_at": "2026-06-29T02:15:00+00:00", "jobs": [], "extra_http_headers": None, "max_concurrency": None,
        "steps_dir": None, "worker_variant": None, "worker_task_defs": None, "session_warmup_url": None})
    assert _typed(outcome(run_meta_from_dict, d)) == _typed(meta)
    assert _typed(outcome(run_meta_from_dict, definition_from_json(json.dumps(d)))) == _typed(meta)


def _without_protocol(d: dict) -> dict:
    return {k: v for k, v in d.items() if k != "worker_protocol_version"}


_NOT_AN_INTEGER = "definition 里 run_meta 的 worker_protocol_version 须为整数（现为 {}）"


@pytest.mark.parametrize("damage, message", [
    ("absent", "definition 里的 run_meta 缺键 worker_protocol_version（必有键恒写，不适用的值写 null）；已有键 "
               "['cli_version', 'created_at', 'deadline_at', 'extra_http_headers', 'jobs', 'max_concurrency', 'run_id', "
               "'schema_version', 'session_warmup_url', 'steps_dir', 'worker_task_defs', 'worker_variant']"),
    (None, _NOT_AN_INTEGER.format("None")),
    (True, _NOT_AN_INTEGER.format("True")),
    (False, _NOT_AN_INTEGER.format("False")),
    ("2", _NOT_AN_INTEGER.format("'2'")),
    ("json 2.0", _NOT_AN_INTEGER.format("2.0")),
    ("json 2e0", _NOT_AN_INTEGER.format("2.0")),
], ids=["absent", "null", "true", "false", "a-string", "json-2.0", "json-2e0"])
def test_a_worker_protocol_version_that_is_absent_or_not_an_integer_is_a_definition_contract_error(damage, message):
    """以 `_protocol_meta(2)` 写出的 dict 为底：worker_protocol_version 缺键、为 null、true、false、字符串 "2"，或 JSON 原文写成 2.0 与 2e0
    （经 definition_from_json 读入，两者读回都是小数）：run_meta_from_dict 抛 DefinitionContractError，不读作 0（ADR 0037 决策 7 总则 1）。
    异常的整句只进日志：缺键时说清缺了哪个键与已有的键，不是整数时带上现值。"""
    from gherkai_core.errors import DefinitionContractError
    from gherkai_core.serialize import definition_from_json, run_meta_to_dict

    d = run_meta_to_dict(_protocol_meta(2))
    if damage == "absent":
        read = _without_protocol(d)
    elif isinstance(damage, str) and damage.startswith("json "):
        text = json.dumps(_without_protocol(d))[:-1] + f', "worker_protocol_version": {damage.removeprefix("json ")}}}'
        read = definition_from_json(text)
    else:
        read = {**d, "worker_protocol_version": damage}
    assert outcome(run_meta_from_dict, read) == Raised(DefinitionContractError, message)


def test_run_meta_worker_protocol_version_round_trips_and_must_be_an_integer(tmp_path: Path, lock_holder):
    """本机落盘的 run_meta.json 里同样带着 `worker_protocol_version`、经 LocalRunStore 原样读回；它是一个列表时同样是定义违约。"""
    from gherkai_core.errors import DefinitionContractError
    from gherkai_core.serialize import run_meta_to_dict

    r = _sample_run("pv")
    store = LocalRunStore(tmp_path, lock_holder=lock_holder)
    store.create_run(r.run_meta, r.state)
    on_disk = json.loads((tmp_path / "pv" / "run_meta.json").read_text(encoding="utf-8"))
    assert on_disk["worker_protocol_version"] == WORKER_PROTOCOL_VERSION
    assert store.load_run_meta("pv").worker_protocol_version == WORKER_PROTOCOL_VERSION
    assert outcome(run_meta_from_dict, {**run_meta_to_dict(r.run_meta), "worker_protocol_version": [2]}) == Raised(
        DefinitionContractError, _NOT_AN_INTEGER.format("[2]"))


def test_run_meta_deadline_at_round_trip_through_dict_and_local_store(tmp_path: Path, lock_holder):
    """运行期限（ADR 0054 决策二）是 definition 的固定键：原样写出、原样读回，本机落盘的 run_meta.json 里同样带着它。"""
    from gherkai_core.serialize import run_meta_from_dict, run_meta_to_dict
    r = _sample_run("dl")
    d = run_meta_to_dict(r.run_meta)
    assert d["deadline_at"] == "2026-06-29T02:15:00+00:00"
    assert run_meta_from_dict(d) == r.run_meta
    assert run_meta_from_dict({**d, "deadline_at": "2026-06-29T10:15:00+08:00"}).deadline_at == "2026-06-29T10:15:00+08:00"  # 原样读回、不改写
    store = LocalRunStore(tmp_path, lock_holder=lock_holder)
    store.create_run(r.run_meta, r.state)
    assert json.loads((tmp_path / "dl" / "run_meta.json").read_text(encoding="utf-8"))["deadline_at"] == r.run_meta.deadline_at
    assert store.load_run_meta("dl").deadline_at == r.run_meta.deadline_at


# ---- 提交记录读回整份（ADR 0037 决策 7「机械护栏（暂不做）」的前提：记录由手写映射写出，读回的整份与字面量比对）----

_ARN_MIDSCENE_TD = "arn:aws:ecs:us-east-1:111122223333:task-definition/gherkai-midscene-worker:3"
_PROJECT_ARN = "arn:aws:devicefarm:us-west-2:123456789012:project:p"
_DEVICE_ARN = "arn:aws:devicefarm:us-west-2::device:D1"
_WARMUP_URL = "https://h.example/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=T"


def _full_meta(run_id: str) -> RunMeta:
    """run 级可省的各项都有值、两种 step 参数与设备应用目标都在的运行定义：读回整份比对用它，哪一个键漏写、改名或改了写法都照得出。
    额外请求头已按写端规范化的次序给出（规范化另有用例），读回的运行定义因而与它相等。"""
    from gherkai_core.model import AppRef, DeviceFarmRequest, StepArgument, Target

    desktop = Job(scope_id="features/wiki.feature:6", scope_name="wiki", engine="midscene", assertion_votes=3, timeout_s=300.0,
                  scenarios=(Scenario(id="features/wiki.feature:6", name="搜索", steps=(
                      Step(0, "Given", '"https://x"'),
                      Step(1, "When", "填表", StepArgument(kind="dataTable", rows=(("k", "v"), ("", "空")))),
                      Step(2, "Then", "看到", StepArgument(kind="docString", content="第一行\n第二行")),
                  )),))
    device = Job(scope_id="登录场景", scope_name="登录", engine="midscene", timeout_s=1500.0,
                 scenarios=(Scenario(id="features/login.feature:3", name="登录", steps=(Step(0, "Given", "打开应用"),)),),
                 target=Target(device="ios", ui_kind="app", app=AppRef(alias="shop", app_id="com.example.Shop", bucket="b",
                                                                      key="apps/ab/shop.ipa", sha256="ab" * 32)),
                 device_request=DeviceFarmRequest(project_arn=_PROJECT_ARN, device_arn=_DEVICE_ARN, billing_method="UNMETERED",
                                                  acquire_timeout_s=900.0))
    return RunMeta(run_id=run_id, created_at="2026-06-29T00:00:00Z", jobs=(desktop, device), deadline_at="2026-06-29T02:15:00+00:00",
                   worker_protocol_version=2, extra_http_headers=(("ngrok-skip-browser-warning", "1"), ("x-tunnel", "b")),
                   max_concurrency=2, steps_dir="/abs/project/steps", worker_variant="login",
                   worker_task_defs={"midscene": _ARN_MIDSCENE_TD}, cli_version="1.5.0", session_warmup_url=_WARMUP_URL)


def _full_meta_record(run_id: str) -> dict:
    """`_full_meta(run_id)` 写出的提交记录（本机 run_meta.json 的内容），逐键写出。"""
    return {
        "schema_version": 2, "cli_version": "1.5.0", "worker_protocol_version": 2, "run_id": run_id,
        "created_at": "2026-06-29T00:00:00Z", "deadline_at": "2026-06-29T02:15:00+00:00",
        "jobs": [
            {"scope_id": "features/wiki.feature:6", "scope_name": "wiki", "engine": "midscene",
             "scenarios": [{"id": "features/wiki.feature:6", "name": "搜索", "steps": [
                 {"index": 0, "keyword": "Given", "text": '"https://x"'},
                 {"index": 1, "keyword": "When", "text": "填表", "argument": {"kind": "dataTable", "rows": [["k", "v"], ["", "空"]]}},
                 {"index": 2, "keyword": "Then", "text": "看到", "argument": {"kind": "docString", "content": "第一行\n第二行"}},
             ]}],
             "assertion_votes": 3, "timeout_s": 300.0, "target": {"device": "desktop", "ui_kind": "web"}, "device_request": None},
            {"scope_id": "登录场景", "scope_name": "登录", "engine": "midscene",
             "scenarios": [{"id": "features/login.feature:3", "name": "登录", "steps": [
                 {"index": 0, "keyword": "Given", "text": "打开应用"}]}],
             "assertion_votes": 1, "timeout_s": 1500.0,
             "target": {"device": "ios", "ui_kind": "app", "app": {"alias": "shop", "app_id": "com.example.Shop", "bucket": "b",
                                                                   "key": "apps/ab/shop.ipa", "sha256": "ab" * 32}},
             "device_request": {"provider": "aws-device-farm", "billing_method": "UNMETERED", "project_arn": _PROJECT_ARN,
                                "acquire_timeout_s": 900.0, "device_arn": _DEVICE_ARN}},
        ],
        "extra_http_headers": {"ngrok-skip-browser-warning": "1", "x-tunnel": "b"},
        "max_concurrency": 2, "steps_dir": "/abs/project/steps", "worker_variant": "login",
        "worker_task_defs": {"midscene": _ARN_MIDSCENE_TD}, "session_warmup_url": _WARMUP_URL,
    }


def _with_unknown_definition_keys(record: dict) -> dict:
    """提交记录的一份副本，顶层与嵌套的各层（job、scenario、step、step 参数、测试目标、应用条目、设备请求）各多一个本读端不认识的键。"""
    d = copy.deepcopy(record)
    d["written_by_a_later_release"] = {"x": [1, 2]}
    desktop, device = d["jobs"]
    desktop["future_job_key"] = 1
    desktop["scenarios"][0]["future_scenario_key"] = "y"
    desktop["scenarios"][0]["steps"][1]["future_step_key"] = None
    desktop["scenarios"][0]["steps"][1]["argument"]["future_argument_key"] = [True]
    device["target"]["future_target_key"] = {"nested": {"deeper": 1}}
    device["target"]["app"]["future_app_key"] = "z"
    device["device_request"]["future_request_key"] = 0.5
    return d


def test_a_local_commit_record_reads_back_whole_as_written(tmp_path: Path, lock_holder):
    """本机建 run 写下的 run_meta.json 读回整份，与逐键写出的字面量相等：每个必有键都在，不适用的写 null，额外请求头写成对象，设备
    请求在 deviceArn 与 osVersion 之间只写给出的那一个。"""
    LocalRunStore(tmp_path, lock_holder=lock_holder).create_run(
        _full_meta("run-w"), RunState(run_id="run-w", status=Status.PENDING, jobs={
            "features/wiki.feature:6": JobState("features/wiki.feature:6", Status.PENDING), "登录场景": JobState("登录场景", Status.PENDING)}))
    assert json.loads((tmp_path / "run-w" / "run_meta.json").read_bytes()) == _full_meta_record("run-w")


def test_reading_a_local_commit_record_ignores_keys_it_does_not_know(tmp_path: Path, lock_holder):
    """本机读提交记录的两个入口（读整份运行定义、读头）对顶层与嵌套各层多出的不认识的键都忽略（ADR 0037 决策 7「读的一方」）：读出的
    与同一份不带这些键的记录相同，也与写出它的运行定义相同。"""
    store = LocalRunStore(tmp_path, lock_holder=lock_holder)
    path = tmp_path / "run-w" / "run_meta.json"
    store.create_run(_full_meta("run-w"), RunState(run_id="run-w", status=Status.PENDING, jobs={
        "features/wiki.feature:6": JobState("features/wiki.feature:6", Status.PENDING), "登录场景": JobState("登录场景", Status.PENDING)}))
    reads = {}
    for name, record in (("plain", _full_meta_record("run-w")), ("with-unknown", _with_unknown_definition_keys(_full_meta_record("run-w")))):
        path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        reads[name] = (outcome(store.load_run_meta, "run-w"), outcome(store.peek_definition_header, "run-w"))
    assert reads["with-unknown"] == reads["plain"] == (
        _full_meta("run-w"), (2, "1.5.0", datetime(2026, 6, 29, 2, 15, tzinfo=timezone.utc)))



@pytest.mark.parametrize("bad", [None, "", "not-a-time", "2026-06-29T02:15:00", 1767229200, ["2026-06-29T02:15:00+00:00"]])
def test_run_meta_deadline_at_must_be_a_timezone_aware_iso_time(bad):
    """每个 run 都有期限（ADR 0054 决策二）：null、读不出时刻的值、不带时区的时刻都是定义违约，在读 definition 时拒绝，
    执行方拿到的期限恒可比较。"""
    from gherkai_core.errors import DefinitionContractError
    from gherkai_core.serialize import run_meta_from_dict, run_meta_to_dict
    d = run_meta_to_dict(_sample_run("dl").run_meta)
    with pytest.raises(DefinitionContractError, match="deadline_at 须为带时区的 ISO 时刻"):
        run_meta_from_dict({**d, "deadline_at": bad})

@pytest.mark.parametrize("bad", ["2", 2.5, True, [2]])
def test_run_meta_max_concurrency_must_be_an_integer_or_null(bad):
    """max_concurrency 只接受整数或 null：推进器拿它比较大小、决定一步认领几个 job，别的类型到那里才以 TypeError 出错，
    所以在读 definition 时按定义违约拒绝。整数（含 0）与 null 照常读回。"""
    from gherkai_core.errors import DefinitionContractError
    from gherkai_core.serialize import run_meta_from_dict, run_meta_to_dict
    d = run_meta_to_dict(_sample_run("mc").run_meta)
    with pytest.raises(DefinitionContractError, match="max_concurrency 须为整数或 null"):
        run_meta_from_dict({**d, "max_concurrency": bad})
    for good in (None, 0, 3):
        assert run_meta_from_dict({**d, "max_concurrency": good}).max_concurrency == good


def test_report_run_meta_is_gated_by_definition_schema():
    """RunReport / manifest 里的 definition 经 run_meta_from_dict 读，同受按 run 比记录格式版本的那一道检查（读端只认本格式，不分读的是哪种文件）。"""
    from gherkai_core.errors import UnsupportedDefinitionSchema

    doc = to_dict(_sample_run("rep"))
    doc["run_meta"]["schema_version"] = 3
    with pytest.raises(UnsupportedDefinitionSchema):
        run_meta_from_dict(doc["run_meta"])


def test_local_run_store_peeks_definition_header_without_full_read(tmp_path: Path, lock_holder):
    import dataclasses

    from gherkai_core.errors import DefinitionContractError, UnsupportedDefinitionSchema
    r = _sample_run("pk")
    store = LocalRunStore(tmp_path, lock_holder=lock_holder)
    store.create_run(dataclasses.replace(r.run_meta, cli_version="1.5.0"), r.state)
    assert store.peek_definition_header("pk") == (2, "1.5.0", instant_from_iso(r.run_meta.deadline_at))
    assert store.peek_definition_header("nope") is None
    path = tmp_path / "pk" / "run_meta.json"
    d = json.loads(path.read_text(encoding="utf-8"))
    d["schema_version"] = 3
    path.write_text(json.dumps(d), encoding="utf-8")
    assert store.peek_definition_header("pk") == (3, "1.5.0", None)  # 只读头、不按本版本解释正文；别的格式不读期限
    with pytest.raises(UnsupportedDefinitionSchema):
        store.load_run_meta("pk")
    # 内容不是合法的 UTF-8：读到了内容而解析不了，读头与读整份定义都按定义违约抛出，类型恰为 DefinitionContractError，不漏出解码错误。
    # 写进去的是一份完整的本格式定义，只有写出版本的值里是两个非法字节，所以抛出只能来自解码。说明是产品语言的一句，解码器的原话只在
    # 异常链上（ADR 0037 决策 7「读的一方」的「标准 JSON」条）
    d.update(schema_version=2, cli_version="@@")
    raw = json.dumps(d).encode("utf-8")
    path.write_bytes(raw)
    assert store.load_run_meta("pk").cli_version == "@@"  # 换进非法字节之前，这份定义照常读回
    bad = raw.replace(b'"@@"', b'"\xff\xfe"')
    path.write_bytes(bad)
    for read in (store.peek_definition_header, store.load_run_meta):
        assert outcome(read, "pk") == Raised(DefinitionContractError, "definition 不是 UTF-8 编码的文本"), read
        with pytest.raises(DefinitionContractError) as e:
            read("pk")
        assert type(e.value.__cause__) is UnicodeDecodeError, read
    # 文法不对：同一个读入口说不是合法的 JSON，解析器的原话同样只在异常链上
    path.write_bytes(b'{"schema_version": 2, "cli_version": "1.5.0"')
    assert outcome(store.load_run_meta, "pk") == Raised(DefinitionContractError, "definition 不是合法的 JSON")
    with pytest.raises(DefinitionContractError) as e:
        store.load_run_meta("pk")
    assert type(e.value.__cause__) is json.JSONDecodeError


def test_job_state_claimed_at_round_trip(tmp_path: Path, lock_holder):
    # JobState.claimed_at（timeout 起算点）：落盘/读回不丢；未 claim 的省键 → None
    store = LocalRunStore(tmp_path / "runs", lock_holder=lock_holder)
    meta = _sample_run("ca-run").run_meta
    sid0, sid1 = meta.jobs[0].scope_id, meta.jobs[1].scope_id
    state = RunState(run_id="ca-run", status=Status.RUNNING, jobs={
        sid0: JobState(sid0, Status.RUNNING, claimed_at="2026-08-13T00:00:00Z"),
        sid1: JobState(sid1, Status.PENDING),
    })
    store.create_run(meta, state)
    got = store.load_run_state("ca-run")
    assert got.jobs[sid0].claimed_at == "2026-08-13T00:00:00Z"
    assert got.jobs[sid1].claimed_at is None


def test_job_state_message_round_trips_and_is_omitted_when_none(tmp_path: Path, lock_holder):
    """job 级说明（ADR 0030 决定五）：有值时落进 job 条目、读回不丢；没有时 job 条目里不出现这个键、读回为 None。经 serialize 与本机
    run_state.json 两层核对。"""
    from gherkai_core.serialize import run_state_from_dict, run_state_to_dict
    meta = _sample_run("msg-run").run_meta
    sid0, sid1 = meta.jobs[0].scope_id, meta.jobs[1].scope_id
    state = RunState(run_id="msg-run", status=Status.ABORTED, ended_at="2026-11-19T02:00:00Z", message="run 级说明", jobs={
        sid0: JobState(sid0, Status.SKIPPED, message="这个 run 已超过允许运行的时间，job 没有启动"),
        sid1: JobState(sid1, Status.PASSED, session_id="s1", claimed_at="2026-11-19T00:00:00Z"),
    })
    entries = {e["scope_id"]: e for e in run_state_to_dict(state)["jobs"]}
    assert entries[sid0]["message"] == "这个 run 已超过允许运行的时间，job 没有启动"
    assert "message" not in entries[sid1]
    assert run_state_from_dict(run_state_to_dict(state)) == state

    store = LocalRunStore(tmp_path / "runs", lock_holder=lock_holder)
    store.create_run(meta, state)
    raw = json.loads((tmp_path / "runs" / "msg-run" / "run_state.json").read_text("utf-8"))
    assert {e["scope_id"]: "message" in e for e in raw["jobs"]} == {sid0: True, sid1: False}
    assert store.load_run_state("msg-run") == state


def test_run_state_from_dict_reads_a_missing_jobs_key_as_unreadable_and_an_empty_list_as_no_jobs():
    """运行态的 jobs 是判定轴上的键：缺键读不出（ValueError，说明与公共部分的同一句），不读成空（ADR 0037 决策 7「读的一方」）；jobs 为
    空列表照常读出、没有 job。两个 run store 的读法与结束写见下一条。"""
    from gherkai_core.serialize import run_state_from_dict, run_state_to_dict

    meta = _sample_run("nojobs").run_meta
    state = RunState(run_id="nojobs", status=Status.RUNNING, jobs={j.scope_id: JobState(j.scope_id, Status.PENDING) for j in meta.jobs})
    d = run_state_to_dict(state)
    del d["jobs"]
    with pytest.raises(ValueError) as raised:
        run_state_from_dict(d)
    assert str(raised.value) == "job 清单缺失或形态不对"
    assert run_state_from_dict({**d, "jobs": []}).jobs == {}


def _advance_local_run(store: LocalRunStore, run_id: str, status: str) -> None:
    """经写入口把 `_sample_run(run_id)` 的 run 推到 run 级状态 status：pending 是刚建好；running 是两个 job 都已认领、执行中；passed
    是两个 job 都以 passed 结束、run 随之结束。"""
    meta = _sample_run(run_id).run_meta
    scope_ids = [j.scope_id for j in meta.jobs]
    store.create_run(meta, _initial_state(run_id, scope_ids))
    if status == "pending":
        return
    for sid in scope_ids:
        assert store.try_claim_job(run_id, sid, claimed_at="2026-07-01T00:00:01Z") is True
    if status == "passed":
        assert store.commit_job_states(run_id, [JobState(sid, Status.PASSED) for sid in scope_ids],
                                       ended_at="2026-07-01T00:01:00Z") == CommitOutcome.ENDED_RUN


@pytest.mark.parametrize("call", ["load_run_state", "end_run"])
@pytest.mark.parametrize("status", ["pending", "running", "passed"])
def test_a_local_run_state_without_jobs_is_unreadable_until_finished_and_never_ended_as_passed(tmp_path: Path, lock_holder,
                                                                                               status, call):
    """本机 run_state.json 经写入口写成之后删去 jobs（其余不变），run 级状态为 pending 或 running：`load_run_state` 与结束写
    （settle-past-deadline）都抛 CommonPartUnreadable（ValueError 的子类），说明是「job 清单缺失或形态不对」，不读成空、不把这个 run
    记成 passed；run 级状态为 passed（已结束）：`load_run_state` 抛的类型恰为 ValueError、说明是同一句，结束写返回 False。各情形下
    run_state.json 的字节都不变（ADR 0037 决策 7「读的一方」里「缺席的键」）。结束写没有写在最低一层观察：run 目录之下的文件打开
    整份比对，`load_run_state` 只以读方式打开 run_state.json 一次，结束写只打开锁文件与以读方式打开 run_state.json 一次，都不以写方式
    打开 run_state.json，也不建临时文件。返回值与异常按值连同类型比（结束写返回的是 False，不是 0 或 None）。"""
    from gherkai_core.serialize import CommonPartUnreadable

    assert issubclass(CommonPartUnreadable, ValueError)
    store = LocalRunStore(tmp_path / "runs", lock_holder=lock_holder)
    _advance_local_run(store, "nojobs", status)
    path = tmp_path / "runs" / "nojobs" / "run_state.json"
    raw = json.loads(path.read_text("utf-8"))
    assert raw["status"] == status  # 构造的前提
    del raw["jobs"]
    path.write_text(json.dumps(raw), encoding="utf-8")
    before = path.read_bytes()
    calls = {"load_run_state": lambda: store.load_run_state("nojobs"),
             "end_run": lambda: store.end_run("nojobs", RUN_ENDINGS["settle-past-deadline"], ended_at="2026-11-20T02:00:00Z")}
    expected = {("pending", "load_run_state"): Raised(CommonPartUnreadable, "job 清单缺失或形态不对"),
                ("pending", "end_run"): Raised(CommonPartUnreadable, "job 清单缺失或形态不对"),
                ("running", "load_run_state"): Raised(CommonPartUnreadable, "job 清单缺失或形态不对"),
                ("running", "end_run"): Raised(CommonPartUnreadable, "job 清单缺失或形态不对"),
                ("passed", "load_run_state"): Raised(ValueError, "job 清单缺失或形态不对"),
                ("passed", "end_run"): False}
    opened = {"load_run_state": [FileOpen("nojobs/run_state.json", "r")],
              "end_run": [FileOpen("nojobs/.runstate.lock", "w"), FileOpen("nojobs/run_state.json", "r")]}
    with opened_files(tmp_path / "runs") as opens:
        got = outcome(calls[call])
    assert (_typed(got), opens) == (_typed(expected[(status, call)]), opened[call])
    assert path.read_bytes() == before


def test_a_verdict_detail_without_scenarios_is_unreadable():
    """判定明细缺 scenarios 是违约（ADR 0037 决策 7「读的一方」：判定轴上的键不拿空兜底），读不出（KeyError）；scenarios 为空列表照常
    读出：读回的判定明细与原明细除 scenarios 为空列表之外逐项相同（按值连同类型比）。两种形态（自包含与聚合）同一规则。"""
    import dataclasses

    jr = _sample_run("nosc").details[0]
    assert jr.scenarios  # 构造的前提：原明细里有 scenario
    for d in (job_result_to_dict(jr), job_result_to_dict(jr, include_job=False)):
        kw = {} if "job" in d else {"job": jr.job}
        del d["scenarios"]
        with pytest.raises(KeyError):
            job_result_from_dict(d, **kw)
        assert _typed(job_result_from_dict({**d, "scenarios": []}, **kw)) == _typed(dataclasses.replace(jr, scenarios=[]))


@pytest.mark.parametrize("level", ["scenario", "step"])
@pytest.mark.parametrize("value", ["aborted", "pending", "running", "teleported", None])
def test_a_verdict_detail_status_outside_the_closed_set_is_unreadable(level, value):
    """判定明细里 scenario 与 step 的状态是封闭集合（`model.DETAIL_STATUSES`：passed、failed、error、skipped）：集合外的值（含只在 job
    级与 run 级出现的 aborted、两个前置态、不认得的值）读不出（ValueError），不按 Status 的七个值宽容读入。集合里的每个值照常读出。"""
    from gherkai_core.model import DETAIL_STATUSES

    jr = _sample_run("dst").details[0]
    d = job_result_to_dict(jr)
    target = d["scenarios"][0] if level == "scenario" else d["scenarios"][0]["steps"][0]
    for known in DETAIL_STATUSES:
        target["status"] = known
        job_result_from_dict(d)
    target["status"] = value
    with pytest.raises(ValueError, match="状态不是认得的取值"):
        job_result_from_dict(d)


@pytest.mark.parametrize("key, value", [("origin", "borrowed"), ("origin", None), ("release", "maybe"), ("release", "")])
def test_a_verdict_detail_session_origin_or_release_outside_the_closed_set_is_unreadable(key, value):
    """判定明细里会话的 origin 与 release 是封闭集合（`model.SESSION_ORIGINS`、`SESSION_RELEASES`）：集合外的值读不出（ValueError）；
    release 为 null 读作没有收到会话关闭。"""
    from gherkai_core.model import SESSION_ORIGINS, SESSION_RELEASES, SessionRecord

    jr = _sample_run("ses").details[0]
    d = job_result_to_dict(jr)
    d["sessions"] = [{"session_id": "arn:a", "name": "n", "origin": "created", "release": "confirmed",
                      "observed_s": 1.0, "provider_minutes": None, "device": None}]
    for origin in SESSION_ORIGINS:
        for release in (*SESSION_RELEASES, None):
            d["sessions"][0].update(origin=origin, release=release)
            assert job_result_from_dict(d).sessions[0] == SessionRecord(
                session_id="arn:a", name="n", origin=origin, release=release, observed_s=1.0)
    d["sessions"][0].update(origin="created", release="confirmed")
    d["sessions"][0][key] = value
    with pytest.raises(ValueError, match=f"会话的 {key} 不是认得的取值"):
        job_result_from_dict(d)


def test_job_state_result_id_round_trips_and_is_omitted_when_none(tmp_path: Path, lock_holder):
    """点名的标识（ADR 0030 决定三「点名」条）：有值时落进 job 条目、读回不丢；没有时 job 条目里不出现这个键、读回为 None（`status
    --json` 输出的就是这份序列化，被点名的 job 才带这个键）。经 serialize 与本机 run_state.json 两层核对。"""
    from gherkai_core.serialize import run_state_from_dict, run_state_to_dict
    meta = _sample_run("rid-run").run_meta
    sid0, sid1 = meta.jobs[0].scope_id, meta.jobs[1].scope_id
    state = RunState(run_id="rid-run", status=Status.ABORTED, ended_at="2026-11-20T02:00:00Z", message="run 级说明", jobs={
        sid0: JobState(sid0, Status.PASSED, session_id="s0", claimed_at="2026-11-20T00:00:00Z", result_id="0123456789abcdef"),
        sid1: JobState(sid1, Status.SKIPPED, message="这个 run 已超过允许运行的时间，job 没有启动"),
    })
    entries = {e["scope_id"]: e for e in run_state_to_dict(state)["jobs"]}
    assert entries[sid0]["result_id"] == "0123456789abcdef"
    assert "result_id" not in entries[sid1]
    assert run_state_from_dict(run_state_to_dict(state)) == state

    store = LocalRunStore(tmp_path / "runs", lock_holder=lock_holder)
    store.create_run(meta, state)
    raw = json.loads((tmp_path / "runs" / "rid-run" / "run_state.json").read_text("utf-8"))
    assert {e["scope_id"]: e.get("result_id") for e in raw["jobs"]} == {sid0: "0123456789abcdef", sid1: None}
    assert {e["scope_id"]: "result_id" in e for e in raw["jobs"]} == {sid0: True, sid1: False}
    assert store.load_run_state("rid-run") == state


def test_run_state_jobs_map_round_trip(tmp_path: Path, lock_holder):
    # RunState.jobs 是 Map（ADR 0030）：内存 dict → 落盘 list JSON → 读回仍是等价 Map
    store = LocalRunStore(tmp_path / "runs", lock_holder=lock_holder)
    meta = _sample_run("map-run").run_meta
    state = RunState(
        run_id="map-run", status=Status.PASSED,
        jobs={
            "features/wiki.feature:6": JobState("features/wiki.feature:6", Status.PASSED, session_id="s1"),
            "登录场景": JobState("登录场景", Status.PASSED),
        },
    )
    store.create_run(meta, state)
    # 落盘 JSON 仍是 list（向后兼容）
    raw = json.loads((tmp_path / "runs" / "map-run" / "run_state.json").read_text("utf-8"))
    assert isinstance(raw["jobs"], list) and len(raw["jobs"]) == 2
    # 读回是等价 Map
    got = store.load_run_state("map-run")
    assert got is not None and got == state
    assert isinstance(got.jobs, dict)


# ---- 运行态读回整份（ADR 0037 决策 7「机械护栏（暂不做）」的前提）：经每个写入口写下之后，读回的整份记录与字面量比对 ----

_T0, _T1, _T2, _T3 = "2026-07-01T00:00:00Z", "2026-07-01T00:00:01Z", "2026-07-01T00:04:00Z", "2026-07-01T00:10:00Z"
_RID = "0123456789abcdef"
_ADVANCER_EXITED = "执行这个 run 的 gherkai 进程已退出"


def _abc_meta(run_id: str) -> RunMeta:
    """三个 job（a、b、c）的运行定义；记下的 worker 修订供云端运行态摊成顶层属性。"""
    return RunMeta(run_id=run_id, created_at=_T0, jobs=tuple(_job_def(s, s, "novaact") for s in ("a", "b", "c")),
                   deadline_at="2026-07-01T02:00:00+00:00", worker_protocol_version=2,
                   worker_task_defs={"novaact": "arn:aws:ecs:us-east-1:111122223333:task-definition/gherkai-novaact-worker:7"})


def _create_abc(store, run_id: str) -> None:
    store.create_run(_abc_meta(run_id), RunState(run_id=run_id, status=Status.PENDING, started_at=_T0,
                                                 jobs={s: JobState(s, Status.PENDING) for s in ("a", "b", "c")}))


# 运行态的各写入口依次写同一个 run：建 run，认领 a、b，执行中的写给 a 记下会话，投影推进水位、给 b 记下会话，终态写记下 a 的终态与
# 点名的标识，结束写结束 b 与 c。每一步给出（名字, 调用, 调用的返回值）；两个 run store 的用例都按这个次序写，各自比对读回的整份记录。
_STATE_WRITES = [
    ("create_run", lambda store: _create_abc(store, "run-s"), None),
    ("try_claim_job a", lambda store: store.try_claim_job("run-s", "a", claimed_at=_T1), True),
    ("try_claim_job b", lambda store: store.try_claim_job("run-s", "b", claimed_at=_T1), True),
    ("update_job_state", lambda store: store.update_job_state("run-s", JobState("a", Status.RUNNING, session_id="sess-a",
                                                                                claimed_at=_T1)), True),
    ("project_state", lambda store: store.project_state("run-s", RunState(
        run_id="run-s", status=Status.RUNNING, high_water_mark=3,
        jobs={"a": JobState("a", Status.RUNNING, session_id="sess-a"), "b": JobState("b", Status.RUNNING, session_id="sess-b"),
              "c": JobState("c", Status.PENDING)})), True),
    ("commit_job_states", lambda store: store.commit_job_states("run-s", [
        JobState("a", Status.PASSED, session_id="sess-a", claimed_at=_T1, result_id=_RID)], ended_at=_T2), CommitOutcome.OPEN),
    ("end_run", lambda store: store.end_run("run-s", RUN_ENDINGS["settle-advancer-exited"], ended_at=_T3), True),
]

# 本机 run_state.json 在上面每一步之后的整份内容（建 run 的实例带后台执行标记）。本机 job 条目的会话键恒在、没有会话时为 null（ADR
# 0030 决定四里 run_state.json 的落盘形态），云端条目没有会话时省去这个属性
_LOCAL_STATE_AFTER = {
    "create_run": {"detached": True, "run_id": "run-s", "status": "pending", "started_at": _T0, "claim_count": 0, "jobs": [
        {"scope_id": "a", "status": "pending", "session_id": None},
        {"scope_id": "b", "status": "pending", "session_id": None},
        {"scope_id": "c", "status": "pending", "session_id": None}]},
    "try_claim_job a": {"detached": True, "run_id": "run-s", "status": "running", "started_at": _T0, "claim_count": 1, "jobs": [
        {"scope_id": "a", "status": "running", "session_id": None, "claimed_at": _T1},
        {"scope_id": "b", "status": "pending", "session_id": None},
        {"scope_id": "c", "status": "pending", "session_id": None}]},
    "try_claim_job b": {"detached": True, "run_id": "run-s", "status": "running", "started_at": _T0, "claim_count": 2, "jobs": [
        {"scope_id": "a", "status": "running", "session_id": None, "claimed_at": _T1},
        {"scope_id": "b", "status": "running", "session_id": None, "claimed_at": _T1},
        {"scope_id": "c", "status": "pending", "session_id": None}]},
    "update_job_state": {"detached": True, "run_id": "run-s", "status": "running", "started_at": _T0, "claim_count": 2, "jobs": [
        {"scope_id": "a", "status": "running", "session_id": "sess-a", "claimed_at": _T1},
        {"scope_id": "b", "status": "running", "session_id": None, "claimed_at": _T1},
        {"scope_id": "c", "status": "pending", "session_id": None}]},
    "project_state": {"detached": True, "run_id": "run-s", "status": "running", "started_at": _T0, "high_water_mark": 3,
                      "claim_count": 2, "jobs": [
        {"scope_id": "a", "status": "running", "session_id": "sess-a", "claimed_at": _T1},
        {"scope_id": "b", "status": "running", "session_id": "sess-b", "claimed_at": _T1},
        {"scope_id": "c", "status": "pending", "session_id": None}]},
    "commit_job_states": {"detached": True, "run_id": "run-s", "status": "running", "started_at": _T0, "high_water_mark": 3,
                          "claim_count": 2, "jobs": [
        {"scope_id": "a", "status": "passed", "session_id": "sess-a", "claimed_at": _T1, "result_id": _RID},
        {"scope_id": "b", "status": "running", "session_id": "sess-b", "claimed_at": _T1},
        {"scope_id": "c", "status": "pending", "session_id": None}]},
    "end_run": {"detached": True, "run_id": "run-s", "status": "aborted", "started_at": _T0, "ended_at": _T3, "high_water_mark": 3,
                "message": f"{_ADVANCER_EXITED}（已记为已结束）", "claim_count": 2, "jobs": [
        {"scope_id": "a", "status": "passed", "session_id": "sess-a", "claimed_at": _T1, "result_id": _RID},
        {"scope_id": "b", "status": "aborted", "session_id": "sess-b", "claimed_at": _T1,
         "message": f"{_ADVANCER_EXITED}，job 没有结果（已记为已结束）"},
        {"scope_id": "c", "status": "skipped", "session_id": None, "message": f"{_ADVANCER_EXITED}，job 没有启动（已记为已结束）"}]},
}


def test_each_local_write_entry_leaves_the_whole_run_state_as_written(tmp_path: Path, lock_holder):
    """本机运行态的每个写入口写下之后，读回 run_state.json 的整份内容，与逐键写出的字面量相等：可省的键（起止时刻、水位、run 级与
    job 级说明、认领时刻、点名的标识）只在有值时出现；job 条目的会话键恒在，没有会话时为 null；认领计数恒在；后台执行标记由建 run
    写下、之后的写都带回。"""
    store = LocalRunStore(tmp_path, detached=True, lock_holder=lock_holder)
    path = tmp_path / "run-s" / "run_state.json"
    written = []
    for name, write, returned in _STATE_WRITES:
        written.append((name, write(store), json.loads(path.read_bytes())))
    assert written == [(name, returned, _LOCAL_STATE_AFTER[name]) for name, _write, returned in _STATE_WRITES]


# 别的写方写下、本版本不认识的键：运行态顶层一个，每个 job 条目各一个（键名或值各不相同，带回到别的条目或顶层时照得出）
_UNKNOWN_TOP_LEVEL = {"launcher": {"pid_namespace": "ns-1", "pid": 4242, "start_time": "123456", "host": "dev-box"}}
_UNKNOWN_IN_ENTRY = {"a": {"future_note": {"origin": "future-writer", "n": 1}}, "b": {"future_note": {"origin": "future-writer", "n": 2}},
                     "c": {"future_flag": True}}


def _with_unknown_local_keys(record: dict) -> dict:
    """本机运行态 record 的一份副本：顶层与按 scope_id 的各 job 条目里加上上面那些不认识的键。"""
    return {**record, **_UNKNOWN_TOP_LEVEL,
            "jobs": [{**entry, **_UNKNOWN_IN_ENTRY[entry["scope_id"]]} for entry in record["jobs"]]}


def test_each_local_write_entry_carries_back_keys_it_does_not_know(tmp_path: Path, lock_holder):
    """本机运行态的改写入口原样保留不认识的部分（ADR 0037 决策 7「写的一方」本机运行态一条）：建 run 之后把 run_state.json 换成同一份
    内容、顶层与每个 job 条目里各多一个不认识的键，之后按上一条的次序经每个改写入口写一次，读回的整份内容与上一条的字面量加上这些键
    相等：键在原位、值不变，不被并进别的条目或顶层，模型键取这次写算出的值。"""
    store = LocalRunStore(tmp_path, detached=True, lock_holder=lock_holder)
    path = tmp_path / "run-s" / "run_state.json"
    (_create, create, _created), *rewrites = _STATE_WRITES
    create(store)
    path.write_text(json.dumps(_with_unknown_local_keys(_LOCAL_STATE_AFTER["create_run"])), encoding="utf-8")
    written = []
    for name, write, _returned in rewrites:
        written.append((name, write(store), json.loads(path.read_bytes())))
    assert written == [(name, returned, _with_unknown_local_keys(_LOCAL_STATE_AFTER[name])) for name, _write, returned in rewrites]


def _running_state_record(run_id: str) -> dict:
    """一份执行中的本机运行态（run_state.json 的内容）：a 已认领、带会话，b 还没有启动。"""
    return {"run_id": run_id, "status": "running", "started_at": _T0, "high_water_mark": 3, "claim_count": 1, "jobs": [
        {"scope_id": "a", "status": "running", "session_id": "sess-a", "claimed_at": _T1}, {"scope_id": "b", "status": "pending"}]}


def test_reading_a_local_run_state_ignores_keys_it_does_not_know(tmp_path: Path, lock_holder):
    """本机读运行态的三个入口（读整份、先判断是否已结束的读、列举）对顶层与 job 条目里多出的不认识的键都忽略（ADR 0037 决策 7「读的
    一方」）：读出的与同一份不带这些键的记录相同。"""
    store = LocalRunStore(tmp_path, lock_holder=lock_holder)
    store.create_run(_abc_meta("run-u"), RunState(run_id="run-u", status=Status.PENDING,
                                                 jobs={s: JobState(s, Status.PENDING) for s in ("a", "b", "c")}))
    path = tmp_path / "run-u" / "run_state.json"
    plain = _running_state_record("run-u")
    unknown = copy.deepcopy(plain)
    unknown["written_by_a_later_release"] = {"x": [1]}
    unknown["jobs"][0]["future_note"] = {"origin": "future-writer", "n": 3}
    unknown["jobs"][1]["future_flag"] = True
    reads = {}
    for name, record in (("plain", plain), ("with-unknown", unknown)):
        path.write_text(json.dumps(record), encoding="utf-8")
        reads[name] = (outcome(store.load_run_state, "run-u"), outcome(store.load_run_state_unless_finished, "run-u"),
                       outcome(store.list_runs, [Status.RUNNING], limit=None))
    from gherkai_core.model import RunListing, RunStateRead

    state = RunState(run_id="run-u", status=Status.RUNNING, started_at=_T0, high_water_mark=3, claim_count=1, jobs={
        "a": JobState("a", Status.RUNNING, session_id="sess-a", claimed_at=_T1), "b": JobState("b", Status.PENDING)})
    assert reads["with-unknown"] == reads["plain"] == (state, RunStateRead(status=Status.RUNNING, state=state), [
        RunListing(run_id="run-u", status=Status.RUNNING, state=state, detached=False, header=(2, None),
                   deadline_at=datetime(2026, 7, 1, 2, 0, tzinfo=timezone.utc))])


def test_step_message_survives_round_trip_and_missing_key_is_none():
    """step 级 message 写读两端同批（ADR 0042 决策三）：样例必须带**非默认**的 message——全 None 时
    to_dict/from_dict 往返照不出漏读端（默认值恰好相等的假绿）。缺键取 None（ADR 0031 决定六「判定结果读端对三个明细键的缺省」条）。"""
    jr = _sample_run().details[0]
    jr.scenarios[0].steps[1] = StepResult(index=1, status=Status.FAILED, error_type="assertion_failed",
                                          message="AI 断言未过多数票（0/1）：搜索 OpenAI")
    d = job_result_to_dict(jr)
    assert d["scenarios"][0]["steps"][1]["message"] == "AI 断言未过多数票（0/1）：搜索 OpenAI"
    assert job_result_from_dict(d).scenarios[0].steps[1].message == "AI 断言未过多数票（0/1）：搜索 OpenAI"
    del d["scenarios"][0]["steps"][1]["message"]
    assert job_result_from_dict(d).scenarios[0].steps[1].message is None


@pytest.mark.parametrize("mutate, match", [
    (lambda d: d["jobs"][0]["scenarios"][0].pop("steps"), "缺键 steps"),
    (lambda d: d["jobs"][0]["scenarios"][0].pop("name"), "缺键 name"),
    (lambda d: d["jobs"][0]["scenarios"][0]["steps"][0].pop("text"), "缺键 text"),
    (lambda d: d["jobs"][0]["scenarios"][0]["steps"][0].update(argument={"kind": "docString"}), "缺键 content"),
    (lambda d: d["jobs"][0]["scenarios"][0]["steps"][0].update(argument={"kind": "dataTable"}), "缺键 rows"),
    (lambda d: d["jobs"][0]["scenarios"][0]["steps"][0].update(argument={"kind": "weird", "content": "x"}), "kind 未知"),
])
def test_definition_scenario_step_and_argument_keys_are_required(mutate, match):
    """键集固定下沿到 scenario / step / 多行参数：缺键是定义违约，读端不补空值（step 的 argument 本身可省：无参数的 step 不带它）。"""
    from gherkai_core.errors import DefinitionContractError
    from gherkai_core.serialize import run_meta_from_dict, run_meta_to_dict

    d = run_meta_to_dict(_sample_run("sc").run_meta)
    mutate(d)
    with pytest.raises(DefinitionContractError, match=match):
        run_meta_from_dict(d)


# STEP_ARGUMENT_KINDS 的每个取值各一份样本：给集合加值而读端没有跟上时，下面的往返先失败
# docString 的正文每行都有缩进、首行带行尾空白、末尾带换行：往返不改动正文（不去首尾空白、不去公共缩进、不去行尾空白）
_ARGUMENT_SAMPLES = {"docString": {"kind": "docString", "content": "  正文  \n  第二行\n"},
                     "dataTable": {"kind": "dataTable", "rows": [["a", "b"]]}}


@pytest.mark.parametrize("kind", STEP_ARGUMENT_KINDS)
def test_definition_reads_every_step_argument_kind_of_the_closed_set(kind):
    """运行定义里 step 参数的 kind 是封闭集合 STEP_ARGUMENT_KINDS（ADR 0037 决策 7「加号的纪律」第 6 问）：集合里的每个取值都读得出、
    写回的形态与读入的相同；集合之外的取值（含不是字符串的与 null）是定义违约。"""
    from gherkai_core.errors import DefinitionContractError
    from gherkai_core.serialize import run_meta_to_dict

    d = run_meta_to_dict(_sample_run("sc").run_meta)
    # 读入的是样本的独立副本：读端若就地改写读入的字典，与样本比对时照得出来
    d["jobs"][0]["scenarios"][0]["steps"][0]["argument"] = copy.deepcopy(_ARGUMENT_SAMPLES[kind])
    step = run_meta_from_dict(d).jobs[0].scenarios[0].steps[0]
    assert step.argument is not None and step.argument.kind == kind
    assert run_meta_to_dict(run_meta_from_dict(d))["jobs"][0]["scenarios"][0]["steps"][0]["argument"] == _ARGUMENT_SAMPLES[kind]
    # 首字母大写的写法（"DocString"、"DataTable"，与 Gherkin 自己的节点名写法相同）逐字送进去：只认它的放宽（当作别名收下、把首字母
    # 规整成小写）不会让全大写的写法变成集合里的值，只送全大写的照不出
    for bad in (kind[:1].upper() + kind[1:], kind.upper(), 1, [kind], None):
        d["jobs"][0]["scenarios"][0]["steps"][0]["argument"] = {**_ARGUMENT_SAMPLES[kind], "kind": bad}
        with pytest.raises(DefinitionContractError, match="kind 未知"):
            run_meta_from_dict(d)


def test_run_state_message_is_omitted_when_none_and_round_trips_when_set():
    """RunState.message（ADR 0037 决策 7）按运行态既有惯例 omit-when-None：无值不出键，有值原文往返。"""
    from gherkai_core.model import JobState, RunState, Status
    from gherkai_core.serialize import run_state_from_dict, run_state_to_dict

    plain = RunState(run_id="r", status=Status.PASSED, jobs={"a": JobState("a", Status.PASSED)})
    assert "message" not in run_state_to_dict(plain)
    assert run_state_from_dict(run_state_to_dict(plain)).message is None
    told = RunState(run_id="r", status=Status.ERROR, jobs={}, message="提交记录不能由本后端执行：缺 worker 镜像版本")
    d = run_state_to_dict(told)
    assert d["message"] == told.message
    assert run_state_from_dict(d).message == told.message


def test_run_state_claim_count_is_always_written_and_missing_reads_as_zero():
    """认领计数（ADR 0034 机制三「run 级状态只进不退」条①）写端恒写：为 0 时同样出键（不按 omit-when-None 省掉），非零值原样往返；读端缺键读作 0。"""
    from gherkai_core.serialize import run_state_from_dict, run_state_to_dict

    fresh = RunState(run_id="r", status=Status.PENDING, jobs={"a": JobState("a", Status.PENDING)})
    assert run_state_to_dict(fresh)["claim_count"] == 0
    claimed = RunState(run_id="r", status=Status.RUNNING, jobs={"a": JobState("a", Status.RUNNING)}, claim_count=3)
    assert run_state_from_dict(run_state_to_dict(claimed)).claim_count == 3
    d = run_state_to_dict(claimed)
    del d["claim_count"]
    assert run_state_from_dict(d).claim_count == 0


def test_run_state_keys_is_the_key_set_of_the_model_and_its_serialization():
    """`RUN_STATE_KEYS`（本机写入口据它分出附加键）与 RunState 的字段集、与每个字段都有值时 run_state_to_dict 的产物键集都相等；
    job 条目一级的 `JOB_STATE_KEYS` 同样与 JobState 的字段集、与写出的条目键集相等，云端 adapter 的已知键集是它去掉 scope_id（云端
    条目以 scope_id 为 Map 的键），也就是每个字段都有值时 `_job_state_to_item` 写出的键集。模型或序列化加了键而这些集合没跟上时，这里
    先失败。"""
    import dataclasses

    from gherkai_core.adapters.run_store.ddb import _JOB_ITEM_KEYS, _job_state_to_item
    from gherkai_core.serialize import JOB_STATE_KEYS, RUN_STATE_KEYS, run_state_to_dict

    job = JobState("a", Status.ERROR, session_id="s", claimed_at="t", result_id="0123456789abcdef", message="jm")
    full = RunState(run_id="r", status=Status.ERROR, jobs={"a": job},
                    started_at="t0", ended_at="t1", high_water_mark=4, message="m", claim_count=2)
    assert all(getattr(full, f.name) not in (None, 0) for f in dataclasses.fields(RunState)), "前提：每个字段都有非空值"
    assert all(getattr(job, f.name) is not None for f in dataclasses.fields(JobState)), "前提：每个字段都有值"
    assert set(run_state_to_dict(full)) == RUN_STATE_KEYS
    assert {f.name for f in dataclasses.fields(RunState)} == RUN_STATE_KEYS
    assert [set(entry) for entry in run_state_to_dict(full)["jobs"]] == [JOB_STATE_KEYS]
    assert {f.name for f in dataclasses.fields(JobState)} == JOB_STATE_KEYS
    assert set(_job_state_to_item(job)) == _JOB_ITEM_KEYS == JOB_STATE_KEYS - {"scope_id"}


# 运行态的键集按 run 记录格式版本列出（ADR 0037 决策 7「三个号各管什么」：它管这个 run 的整套记录）。键集变了：改这里的清单，按
# ADR 0037 决策 7「加号的纪律」判断要不要给 serialize.RUN_RECORD_FORMAT_VERSION 加号；加了号就为新的号另列一份。键集变了而清单没跟着改时，
# 下面的用例失败。
_RUN_STATE_KEYS_BY_SCHEMA = {
    2: {
        "run": {"run_id", "status", "started_at", "ended_at", "high_water_mark", "message", "claim_count", "jobs"},
        "job": {"scope_id", "status", "session_id", "claimed_at", "result_id", "message"},
        "local_file_extra": {"detached"},  # 本机 run_state.json 里建 run 时另写的顶层键（模型之外，ADR 0030 决定四）
    },
}


def _every_field_filled(cls, **given):
    """cls（运行态模型的一个 dataclass）的实例：given 之外的每个字段都按它的类型填上一个非空值（字符串、正整数、真值），可选字段同样
    填上，于是 omit-when-None 的键也都写出。遇到这里不会填的类型即失败：模型加了别的类型的字段，要在这里补上怎样填它。"""
    import dataclasses
    import types
    import typing

    hints = typing.get_type_hints(cls)
    values = dict(given)
    for f in dataclasses.fields(cls):
        if f.name in values:
            continue
        hint = hints[f.name]
        if isinstance(hint, types.UnionType) or typing.get_origin(hint) is typing.Union:
            hint = next(a for a in typing.get_args(hint) if a is not type(None))
        filled = {str: f"{f.name}-value", bool: True, int: 7}.get(hint)
        assert filled is not None, f"{cls.__name__}.{f.name} 的类型 {hint} 不在这里会填的几种之内：补上怎样填它"
        values[f.name] = filled
    return cls(**values)


def test_the_run_state_key_set_is_bound_to_the_schema_version(tmp_path: Path, lock_holder):
    """运行态的键集与上面为当前记录格式版本列出的清单相等：RunState 与 JobState 的
    字段名集合各自等于清单；每个字段都填上非空值时写出的 run 级的键与每个 job 条目的键也等于清单，含 omit-when-None、只在某些状态下才出现
    的那些（起止时刻、水位、run 级与 job 级说明、认领时刻、点名的标识）；以及本机 run_state.json 里建 run 时另写的顶层键。给 run 级或
    job 条目加一个字段（含可选字段）、改名或多写一个键而不改清单时，这里失败。"""
    import dataclasses

    from gherkai_core.serialize import RUN_RECORD_FORMAT_VERSION, run_state_to_dict

    assert RUN_RECORD_FORMAT_VERSION in _RUN_STATE_KEYS_BY_SCHEMA, "记录格式版本加了号：为新的号列出运行态的键集"
    expected = _RUN_STATE_KEYS_BY_SCHEMA[RUN_RECORD_FORMAT_VERSION]
    changed = "键集变了：改这里的清单，按 ADR 0037 决策 7「加号的纪律」判断要不要加号"
    assert {f.name for f in dataclasses.fields(RunState)} == expected["run"], changed
    assert {f.name for f in dataclasses.fields(JobState)} == expected["job"], changed
    job = _every_field_filled(JobState, scope_id="a", status=Status.ERROR)
    full = _every_field_filled(RunState, run_id="r", status=Status.ERROR, jobs={"a": job})
    written = run_state_to_dict(full)
    assert set(written) == expected["run"], changed
    assert [set(entry) for entry in written["jobs"]] == [expected["job"]], changed

    r = _sample_run("run-k")
    LocalRunStore(tmp_path / "runs", detached=True, lock_holder=lock_holder).create_run(
        r.run_meta, _initial_state("run-k", [j.scope_id for j in r.run_meta.jobs]))
    on_disk = json.loads((tmp_path / "runs" / "run-k" / "run_state.json").read_text("utf-8"))
    assert set(on_disk) - expected["run"] == expected["local_file_extra"]
    assert all(set(job) <= expected["job"] for job in on_disk["jobs"])


def test_local_run_store_detached_marker_is_written_only_by_create_run(tmp_path: Path, lock_holder):
    """detached 标记（ADR 0034，本机侧对位 DDB STATE 的顶层属性）只在 create_run 时写下：submit 的组合根传 detached=True，
    create_run 写出的 run_state.json 带顶层 `detached: true`；同步 run 的实例不写。list_runs 在同一次读里取出它（只作描述）。
    之后的写不逐个补回它（ADR 0030 决定四「改写运行态时原样保留不认识的部分」条）：带 detached 的实例写一个前台 run，文件里仍没有标记；不带
    detached 的实例（处置方一类）写后台 run，标记由附加键的通用保留规则留下（四个写入口各自的保留见 test_conditional_writes）。标记不进
    RunState 模型。"""
    r = _sample_run("run-d")
    LocalRunStore(tmp_path / "runs", detached=True, lock_holder=lock_holder).create_run(
        r.run_meta, _initial_state("run-d", [j.scope_id for j in r.run_meta.jobs]))
    path = tmp_path / "runs" / "run-d" / "run_state.json"
    assert json.loads(path.read_text("utf-8"))["detached"] is True
    other = LocalRunStore(tmp_path / "runs")  # 不带 detached 的实例
    other.update_job_state("run-d", JobState(scope_id="features/wiki.feature:6", status=Status.RUNNING))
    assert other.load_run_state("run-d").jobs["features/wiki.feature:6"].status == Status.RUNNING  # 前提：这次写写成了
    assert json.loads(path.read_text("utf-8"))["detached"] is True
    assert not hasattr(other.load_run_state("run-d"), "detached")

    meta = _sample_run("run-s").run_meta
    sync = LocalRunStore(tmp_path / "runs", lock_holder=lock_holder)
    sync.create_run(meta, _initial_state("run-s", [j.scope_id for j in meta.jobs]))
    sync_path = tmp_path / "runs" / "run-s" / "run_state.json"
    assert "detached" not in json.loads(sync_path.read_text("utf-8"))
    listed = {row.run_id: row.detached for row in sync.list_runs([Status.PENDING, Status.RUNNING], limit=None)}
    assert listed == {"run-d": True, "run-s": False}
    submit_instance = LocalRunStore(tmp_path / "runs", detached=True)
    submit_instance.update_job_state("run-s", JobState(scope_id=meta.jobs[0].scope_id, status=Status.RUNNING))
    assert submit_instance.try_claim_job("run-s", meta.jobs[1].scope_id) is True
    assert submit_instance.end_run("run-s", RUN_ENDINGS["settle-advancer-exited"], ended_at="2026-06-29T00:10:00Z") is True
    assert "detached" not in json.loads(sync_path.read_text("utf-8"))


def test_local_run_store_write_entries_refuse_a_corrupted_run_state(tmp_path: Path, lock_holder):
    """写路径读不出旧文件不吞错：run_state.json 损坏时建 run 之外的五个写入口都抛出、文件原样不动，不会把损坏的文件当成「没有附加键」
    覆盖掉（那样后台执行标记会被悄悄去掉，结束写还会在一份解析不了的运行态上写下终态）；列举把它列为读不出的一行。"""
    meta = _sample_run("run-p").run_meta
    sid = meta.jobs[0].scope_id
    LocalRunStore(tmp_path / "runs", detached=True, lock_holder=lock_holder).create_run(meta, _initial_state("run-p", [j.scope_id for j in meta.jobs]))
    path = tmp_path / "runs" / "run-p" / "run_state.json"
    path.write_text("{not json", encoding="utf-8")
    other = LocalRunStore(tmp_path / "runs")
    [row] = other.list_runs([Status.PENDING, Status.RUNNING], limit=None)
    assert (row.run_id, row.status, row.state, row.detached) == ("run-p", None, None, None)  # 没有状态可归，也不给后台执行标记
    running = RunState(run_id="run-p", status=Status.RUNNING, high_water_mark=1,
                       jobs={sid: JobState(scope_id=sid, status=Status.RUNNING, session_id="s1")})
    for write in (lambda: other.update_job_state("run-p", JobState(scope_id=sid, status=Status.RUNNING)),
                  lambda: other.try_claim_job("run-p", sid, claimed_at="2026-06-29T00:01:00Z"),
                  lambda: other.project_state("run-p", running),
                  lambda: other.commit_job_states("run-p", [JobState(scope_id=sid, status=Status.FAILED)],
                                                  ended_at="2026-06-29T00:10:00Z"),
                  lambda: other.end_run("run-p", RUN_ENDINGS["settle-advancer-exited"], ended_at="2026-06-29T00:10:00Z")):
        with pytest.raises(ValueError):
            write()
        assert path.read_text(encoding="utf-8") == "{not json"
