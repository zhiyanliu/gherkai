"""render（表层渲染）单测：用组装好的 RunResult 与 Event，纯字符串/dict 断言，零费用。"""
from __future__ import annotations

from gherkai_core.model import (
    Cost,
    Job,
    JobResult,
    JobState,
    ReportRef,
    ResourceUri,
    RunMeta,
    RunResult,
    RunState,
    ScenarioResult,
    ScopeDone,
    Status,
    StepDone,
    StepResult,
    Target,
    Votes,
)
from gherkai_core.run_status import RUN_ENDINGS
from gherkai_core.wire import WORKER_PROTOCOL_VERSION

from gherkai_cli import render


def _result(jobs, details=(), *, ended=None, run_message=None, duration_ms=None, run_id="r") -> RunResult:
    """按运行态与判定明细组装 run 结果，经 `run` 与报告共用的那一处组装（`project.assemble_run_result`）。

    details 里的 job 在运行态里记明细的终态与会话；ended 给出由结束写结束的 job（scope_id → (状态, 说明)），它们没有明细；其余 job
    为 pending。run 状态按取法算出，run_message 是 run 级说明。"""
    from gherkai_core.project import assemble_run_result
    from gherkai_core.run_status import run_status_of

    ended = ended or {}
    by_scope = {jr.scope_id: jr for jr in details}
    states: dict[str, JobState] = {}
    for j in jobs:
        if j.scope_id in by_scope:
            jr = by_scope[j.scope_id]
            states[j.scope_id] = JobState(j.scope_id, jr.status, session_id=jr.session_id)
        elif j.scope_id in ended:
            status, message = ended[j.scope_id]
            states[j.scope_id] = JobState(j.scope_id, status, message=message)
        else:
            states[j.scope_id] = JobState(j.scope_id, Status.PENDING)
    meta = RunMeta(run_id=run_id, created_at="", jobs=tuple(jobs), deadline_at="2026-01-01T01:00:00+00:00",
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)
    state = RunState(run_id=run_id, status=run_status_of(js.status for js in states.values()), jobs=states, message=run_message)
    return assemble_run_result(meta, state, list(details), duration_ms=duration_ms)


def _explain_doc(results, **kw) -> dict:
    """explain 文档，results 里都是有判定明细的 job：会话与计量取自明细，来源按 `verdict` 逐个给出（`explain_to_dict` 要求每个 scope
    都有来源）。"""
    return render.explain_to_dict(results=results, session_sources={jr.scope_id: "verdict" for jr in results}, **kw)


def _sample_run() -> RunResult:
    job = Job(scope_id="features/demo.feature:6", scope_name="demo", engine="midscene", scenarios=(), timeout_s=300.0)
    return _result(
        [job],
        run_id="20260629-test01",
        duration_ms=12000.0,
        details=[
            JobResult(
                job=job,
                status=Status.PASSED,
                total_tokens=10573,
                duration_ms=11000.0,
                session_id="sess-abc",
                report_refs=(ReportRef(kind="report", ref=ResourceUri("file:///x/report.html"), label="Midscene report"),),
                scenarios=[
                    ScenarioResult(
                        scenario_id="features/demo.feature:6",
                        status=Status.PASSED,
                        duration_ms=10000.0,
                        steps=[
                            StepResult(index=0, status=Status.PASSED, duration_ms=3000.0),
                            StepResult(
                                index=1,
                                status=Status.PASSED,
                                duration_ms=7000.0,
                                votes=Votes(yes=3, total=3),
                            ),
                        ],
                    )
                ],
            )
        ],
    )


def test_render_text_nests_and_shows_cost_and_duration():
    txt = render.render_text(_sample_run())
    assert "总状态: passed" in txt
    assert "10573 tokens" in txt
    assert "总墙钟时长: 12.0s" in txt
    assert "scope 墙钟: 11.0s" in txt
    assert "step 1: passed (7.0s) 投票 3/3" in txt  # 多票 step 显 tally（与 format_event/index.html 一致）
    assert "step 0: passed (3.0s)" in txt and "投票" not in txt.split("step 0")[1].split("step 1")[0]  # step0 无 votes 不显
    assert "session id: sess-abc" in txt
    assert "report（Midscene report）: file:///x/report.html" in txt  # label 作锚文本、缺则回落 kind


def test_render_text_shows_step_level_report_refs():
    # 回归：Nova trajectory 挂 step 级 report_refs（下沉，ADR 0027）——文本汇总必须打 step 级，
    # 否则 Nova 报告静默漏掉（曾漏打过；一个 step 可多个 trajectory）。
    from gherkai_core.model import StepResult
    job = Job(scope_id="s", scope_name="s", engine="novaact", scenarios=(), timeout_s=300.0)
    run = _result(
        [job],
        details=[JobResult(job=job, status=Status.PASSED, scenarios=[
            ScenarioResult(scenario_id="s:0", status=Status.PASSED, steps=[
                StepResult(index=0, status=Status.PASSED, report_refs=(
                    ReportRef(kind="trajectory", ref=ResourceUri("file:///t/act_0.html"), label=None),
                    ReportRef(kind="trajectory", ref=ResourceUri("file:///t/act_1.html"), label="trajectory 2"),
                )),
            ]),
        ])],
    )
    txt = render.render_text(run)
    # step 级 ref 都被渲染：label 缺 → 回落 kind "trajectory"；有 label → 用 label
    assert "report（trajectory）: file:///t/act_0.html" in txt
    assert "report（trajectory 2）: file:///t/act_1.html" in txt


def test_render_text_annotates_shortcircuited_step():
    # 连锁失败旁注（ADR 0031 决定六）：被 scope 内短路的 step（shortcircuited=True，status=skipped）加旁注
    # "因前置 step error 被跳过"；上游 error 步本身不加。判据读 shortcircuited 布尔（不再按 status 顺序猜）。
    from gherkai_core.model import StepResult
    job = Job(scope_id="s", scope_name="s", engine="novaact", scenarios=(), timeout_s=300.0)
    run = _result(
        [job],
        details=[JobResult(job=job, status=Status.ERROR, scenarios=[
            ScenarioResult(scenario_id="s:0", status=Status.ERROR, steps=[
                StepResult(index=0, status=Status.ERROR, error_type="network_error"),   # 上游 error
                StepResult(index=1, status=Status.SKIPPED, shortcircuited=True),          # 被短路 → 加旁注
            ]),
        ])],
    )
    txt = render.render_text(run)
    lines = txt.splitlines()
    step1 = next(l for l in lines if "step 1:" in l)
    step0 = next(l for l in lines if "step 0:" in l)
    assert "被跳过" in step1          # 被短路的 step 加旁注
    assert render._SHORTCIRCUIT_NOTE in step1  # 与 explain 的 step 行同一句（措辞单点，别再各抄一份）
    assert "skipped" in step1         # 显 skipped 态
    assert "被跳过" not in step0      # 上游 error 步本身不加


def test_index_html_shortcircuit_note_matches_cli_wording():
    """跨包措辞护栏（ADR 0031 决定六）：报告入口页的短路旁注与本模块的旁注是同一句。

    core 不能 import cli（分层方向），那句在两包各有一份字面量；测试两边都能 import，故护栏放 cli 侧——
    改一处忘改另一处本条就红（此前两包各只被自己的字面量守住，措辞可静默分叉）。
    比对前 unescape：core 那份内嵌进 HTML，将来措辞若带 & / < 也照样对得上。
    """
    import html as html_mod

    from gherkai_core.adapters.report_store.local import render_index_html

    job = Job(scope_id="s", scope_name="s", engine="novaact", scenarios=(), timeout_s=300.0)
    run = _result(
        [job],
        details=[JobResult(job=job, status=Status.ERROR, scenarios=[
            ScenarioResult(scenario_id="s:0", status=Status.ERROR, steps=[
                StepResult(index=0, status=Status.ERROR, error_type="network_error"),   # 上游 error（不加旁注）
                StepResult(index=1, status=Status.SKIPPED, shortcircuited=True),          # 被短路 → 加旁注
            ]),
        ])],
    )
    manifest = {"run_id": run.run_id, "created_at": "", "report_index": []}
    txt = html_mod.unescape(render_index_html(manifest, run))
    assert txt.count(render._SHORTCIRCUIT_NOTE) == 1   # 只挂被短路那一步，且与文本渲染逐字相同


def test_index_html_scope_skipped_note_matches_cli_wording():
    """跨包措辞护栏（ADR 0051 决策 4 / 0031 决定六）：scope 级 error 后合成的 skipped（shortcircuited=False）在报告入口页与文本树是同一句，
    且不与被短路的旁注混用。"""
    import html as html_mod

    from gherkai_core.adapters.report_store.local import render_index_html

    job = Job(scope_id="s", scope_name="s", engine="midscene", scenarios=(), timeout_s=300.0)
    run = _result(
        [job],
        details=[JobResult(job=job, status=Status.ERROR, error_type="session_lost", message="设备没了", scenarios=[
            ScenarioResult(scenario_id="s:0", status=Status.SKIPPED, steps=[
                StepResult(index=0, status=Status.SKIPPED, shortcircuited=False),
                StepResult(index=1, status=Status.SKIPPED, shortcircuited=False)]),
        ])],
    )
    manifest = {"run_id": run.run_id, "created_at": "", "report_index": []}
    txt = html_mod.unescape(render_index_html(manifest, run))
    assert txt.count(render._SCOPE_SKIPPED_NOTE) == 2 and render._SHORTCIRCUIT_NOTE not in txt
    tree = render.render_text(run)
    assert tree.count(render._SCOPE_SKIPPED_NOTE) == 2 and render._SHORTCIRCUIT_NOTE not in tree


_DEADLINE = RUN_ENDINGS["deadline"]


def _ended_run() -> RunResult:
    """按运行期限结束的 run（ADR 0054 决策二第 2、3 条）：a 被期限截断（aborted，有判定明细），c 与 b 没有启动、由结束写记 skipped
    并带到期的说明（没有明细），run 为 aborted 并带 run 级说明（各自记什么见 ADR 0031 决定一与决定三「结束写」小节）。三个 job 按
    c、a、b 的次序写进运行定义，看没有明细的排在哪里。"""
    from gherkai_core.project import DEADLINE_TIMEOUT_MESSAGE

    a, b, c = (Job(scope_id=s, scope_name=s, engine="novaact", scenarios=(), timeout_s=300.0) for s in ("a", "b", "c"))
    ja = JobResult(job=a, status=Status.ABORTED, message=DEADLINE_TIMEOUT_MESSAGE)
    skipped = (Status.SKIPPED, _DEADLINE.skipped_message)
    return _result([c, a, b], [ja], ended={"c": skipped, "b": skipped}, run_message=_DEADLINE.run_message)


def test_run_tree_lists_jobs_ended_without_detail_after_the_others_with_status_and_message():
    """run 级说明紧跟总状态；由结束写结束的 job 排在有判定明细的之后、按运行定义的次序，每个一行给出运行态里的状态与说明，下面没有
    明细树。有明细的 job 照旧显示状态与明细里的原因。没有 run 级说明的 run 没有说明这一行。"""
    from gherkai_core.project import DEADLINE_TIMEOUT_MESSAGE

    root = render.run_tree(_ended_run())
    labels = [str(n.label) for n in root.children]
    assert labels[0] == f"说明: {_DEADLINE.run_message}"
    assert [lb.split(":")[0] for lb in labels if lb.startswith("job ")] == ["job 'a'", "job 'c'", "job 'b'"]
    assert f"job 'a': aborted  ({DEADLINE_TIMEOUT_MESSAGE})" in labels
    assert labels[-2:] == [f"job 'c': skipped  ({_DEADLINE.skipped_message})", f"job 'b': skipped  ({_DEADLINE.skipped_message})"]
    assert root.find("job 'c'").children == [] and root.find("job 'b'").children == []
    assert not any(str(n.label).startswith("说明") for n in render.run_tree(_sample_run()).children)


def test_index_html_lists_jobs_ended_without_detail_after_the_others_with_status_and_message():
    """报告入口页（两个 ReportStore 共用的渲染）与文本汇总同一规则：摘要里有 run 级说明；由结束写结束的 job 排在有判定明细的之后、
    按运行定义的次序，写出运行态里的状态与说明。"""
    import html as html_mod

    from gherkai_core.adapters.report_store.local import render_index_html

    page = html_mod.unescape(render_index_html({"run_id": "r", "created_at": "", "report_index": []}, _ended_run()))
    assert f"<div>说明: {_DEADLINE.run_message}</div>" in page
    at = {sid: page.index(f"<code>{sid}</code>") for sid in ("a", "b", "c")}
    assert at["a"] < at["c"] < at["b"]
    assert "<code>c</code> <b>skipped</b>" in page and "<code>b</code> <b>skipped</b>" in page
    assert page.count(_DEADLINE.skipped_message) == 2 and "没有执行" not in page
    plain = html_mod.unescape(render_index_html({"run_id": "r", "created_at": "", "report_index": []}, _sample_run()))
    assert "说明:" not in plain


def test_run_tree_takes_the_job_status_from_the_run_state():
    """job 行的状态取运行态（输出里的状态就是记录里的状态），不取判定明细里的那一份副本；明细只提供 scenario、step 与原因。"""
    from gherkai_core.project import assemble_run_result

    job = Job(scope_id="s", scope_name="s", engine="novaact", scenarios=(), timeout_s=300.0)
    jr = JobResult(job=job, status=Status.PASSED)
    meta = RunMeta(run_id="r", created_at="", jobs=(job,), deadline_at="2026-01-01T01:00:00+00:00",
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)
    state = RunState(run_id="r", status=Status.ERROR, jobs={"s": JobState("s", Status.ERROR)})
    root = render.run_tree(assemble_run_result(meta, state, [jr], duration_ms=None))
    assert str(root.label) == "运行结果  总状态: error"
    assert [str(n.label) for n in root.children if str(n.label).startswith("job ")] == ["job 's': error"]


def test_run_tree_shows_device_metering_and_unconfirmed_sessions():
    """设备 job（ADR 0051 决策 7；0034 机制二 U 集）：设备占用时长与缺计量会话数、未确认停止的会话名、结果未知的创建尝试单独标；桌面 job 不出这些行。"""
    from gherkai_core.model import SessionRecord

    # 设备目标的 job：run 级两项合计按运行定义里有没有设备 job 出现，由组装从明细求和
    job = Job(scope_id="d", scope_name="d", engine="midscene", scenarios=(), timeout_s=300.0,
              target=Target(device="android", ui_kind="web"))
    sessions = [SessionRecord(session_id="arn:a", name="n-a", origin="created", release="confirmed", observed_s=90.0),
                SessionRecord(session_id="arn:b", name="n-b", origin="created", release="unconfirmed", observed_s=None),
                SessionRecord(session_id=None, name="n-c", origin="attempted", release="unconfirmed")]
    jr = JobResult(job=job, status=Status.ERROR, error_type="release_failed", message="m", sessions=sessions,
                   device_observed_s=90.0, device_observed_missing=1)
    run = _result([job], [jr])
    txt = render.render_text(run)
    assert "设备占用时长合计: 90.0s（另有 1 个会话缺计量）" in txt
    assert "设备占用时长: 90.0s（另有 1 个会话缺计量）" in txt
    assert "未确认停止的会话: n-b" in txt and "结果未知的创建尝试: n-c" in txt and "n-a" not in txt.split("未确认停止的会话: ")[1].split("\n")[0]
    desktop = render.render_text(_sample_run())
    assert "设备占用" not in desktop and "未确认停止" not in desktop


def test_explain_carries_sessions_and_metering_and_skips_evidence_note_for_synthesized_skipped():
    from gherkai_core.model import Scenario, SessionRecord, Step

    sc = Scenario(id="d:0", name="n", steps=(Step(0, "Given", "a"), Step(1, "Then", "b")))
    job = Job(scope_id="d", scope_name="d", engine="midscene", scenarios=(sc,), timeout_s=300.0)
    jr = JobResult(job=job, status=Status.ERROR, error_type="precheck_failed", message="设备不支持", session_id=None,
                   sessions=[SessionRecord(session_id=None, name="n-t", origin="attempted", release="unconfirmed")],
                   device_observed_s=0.0, device_observed_missing=0,
                   scenarios=[ScenarioResult(scenario_id="d:0", status=Status.SKIPPED, steps=[
                       StepResult(index=0, status=Status.SKIPPED, shortcircuited=False),
                       StepResult(index=1, status=Status.SKIPPED, shortcircuited=False)])])
    doc = _explain_doc([jr], run_id="r", status="error", evidence_reader=lambda refs: (None, "no_ref"))
    scope = doc["scopes"][0]
    assert scope["sessions"][0]["origin"] == "attempted" and scope["device_observed_s"] == 0.0 and scope["device_observed_missing"] == 0
    assert scope["has_step_records"] is True  # 合成记录也是记录：判定块不按「零记录」渲染
    txt = render.render_explain_text(doc, expand_passed=True)
    assert txt.count(render._SCOPE_SKIPPED_NOTE) == 2 and "无 AI 证据" not in txt
    # explain 文本 key 用 JSON 字段名（ADR 0042 决策四）：会话逐项带 origin / release / observed_s，计量两键按名
    assert "sessions: n-t (origin=attempted, release=unconfirmed, observed_s=null)" in txt
    assert "device_observed_s: 0.0  device_observed_missing: 0" in txt and "结果未知的创建尝试" not in txt
    assert "判定：error  (precheck_failed: 设备不支持)" in txt and "诊断细节见 worker 日志" not in txt  # 全是合成记录也打判定行


def test_explain_prints_verdict_line_for_every_error_and_aborted_job_regardless_of_records():
    """ADR 0042 决策四：job 判 error 或 aborted 时总打判定行，与有无 step 记录、有无 error_type 无关（这两种 job 的说明里带着读者要
    处理的原因与提示，如事件流截断的原因与核对提示，有 step 记录时不打判定行就看不到）；「诊断细节见 worker 日志」只在零记录时打；
    passed / failed 有记录时不打判定行；message 为空时括号里只有 error_type，不留吊着的冒号。"""
    from gherkai_core.model import Scenario, Step
    from gherkai_core.project import TRUNCATION_CHECK_HINT

    sc = Scenario(id="d:0", name="n", steps=(Step(0, "Given", "a"),))
    job = Job(scope_id="d", scope_name="d", engine="midscene", scenarios=(sc,), timeout_s=300.0)

    def recorded(status):
        return [ScenarioResult(scenario_id="d:0", status=status, steps=[StepResult(index=0, status=status)])]

    def text(jr):
        return render.render_explain_text(_explain_doc([jr], run_id="r", status=jr.status.value,
                                                        evidence_reader=lambda refs: (None, "no_ref")), expand_passed=True)

    with_records = text(JobResult(job=job, status=Status.ERROR, error_type="release_failed", message="m",
                                  scenarios=recorded(Status.PASSED)))
    assert "判定：error  (release_failed: m)" in with_records and "诊断细节见 worker 日志" not in with_records
    zero = text(JobResult(job=job, status=Status.ERROR, error_type="timeout", message="job 超时"))
    assert "判定：error  (timeout: job 超时)" in zero and "诊断细节见 worker 日志" in zero
    for empty in (None, ""):  # worker 的 scope_done 可以只给 errorType、message 为 null（与 run 汇总树同一判法）
        bare = text(JobResult(job=job, status=Status.ERROR, error_type="engine_error", message=empty,
                              scenarios=recorded(Status.PASSED)))
        assert "判定：error  (engine_error)" in bare and "engine_error:" not in bare
    # 有 step 记录的 aborted（error_type 恒为空）：说明里的截断原因与核对提示经判定行显示
    cut = f"收到中断信号：本 job 被中止；事件流被截断：worker 异常：事件行不是 JSON；{TRUNCATION_CHECK_HINT}"
    aborted = text(JobResult(job=job, status=Status.ABORTED, message=cut, scenarios=recorded(Status.PASSED)))
    assert f"判定：aborted  ({cut})" in aborted and "诊断细节见 worker 日志" not in aborted
    # 有 step 记录、没有 error_type 的 error（由结束写记下、带说明）同样打
    no_type = text(JobResult(job=job, status=Status.ERROR, message="提交记录不完整", scenarios=recorded(Status.PASSED)))
    assert "判定：error  (提交记录不完整)" in no_type
    for status in (Status.PASSED, Status.FAILED):
        assert "判定：" not in text(JobResult(job=job, status=status, message="m", scenarios=recorded(status)))
    desktop = _explain_doc(_sample_run().details, run_id="r", status="passed", evidence_reader=lambda refs: (None, "no_ref"))
    assert "sessions" not in desktop["scopes"][0]  # 没有会话记录的桌面 job 省键


def test_explain_lists_job_report_refs_under_scope_line_even_with_step_records():
    """ADR 0042 决策四：job 级 report_refs 恒列在 scope 行下。有 step 记录、不打判定行的 job 也列，不只在零记录的判定块里出现；
    位置紧随 scope 行、在 scenario 之前。"""
    from gherkai_core.model import Scenario, Step

    sc = Scenario(id="d:0", name="n", steps=(Step(0, "Given", "a"),))
    job = Job(scope_id="d", scope_name="d", engine="midscene", scenarios=(sc,), timeout_s=300.0)
    ref = ReportRef(kind="report", ref=ResourceUri("file:///x/report.html"), label="Midscene report")
    for status in (Status.FAILED, Status.PASSED):
        jr = JobResult(job=job, status=status, report_refs=(ref,),
                       scenarios=[ScenarioResult(scenario_id="d:0", status=status, steps=[StepResult(index=0, status=status)])])
        doc = _explain_doc([jr], run_id="r", status=status.value, evidence_reader=lambda refs: (None, "no_ref"))
        scope = doc["scopes"][0]
        assert scope["has_step_records"] is True
        assert scope["report_refs"] == [{"kind": "report", "ref": "file:///x/report.html", "label": "Midscene report"}]
        lines = render.render_explain_text(doc, expand_passed=True).splitlines()
        at = next(i for i, line in enumerate(lines) if "scope d  engine=midscene" in line)
        assert "report（Midscene report）: file:///x/report.html" in lines[at + 1], lines
        assert "scenario d:0" in lines[at + 2] and not any("判定：" in line for line in lines), lines


def test_explain_text_points_at_worker_logs_only_for_a_job_that_started_a_worker():
    """一条 step 记录都没有、事件流也没补到的 job，文本形态给判定行并指去看 worker 日志；调用方给出的没有启动过 worker 的 job
    （`unclaimed`，运行态里没有认领时刻）只给判定行里的状态与说明（ADR 0042 决策四「记录缺口的两种情形」条）。JSON 文档两者相同。"""
    fail_fast = RUN_ENDINGS["fail-fast"]
    job = Job(scope_id="b", scope_name="b", engine="novaact", scenarios=(), timeout_s=300.0)
    doc = render.explain_to_dict(run_id="r", status="error", evidence_reader=lambda refs: (None, None), session_sources={"b": None},
                                 results=[JobResult(job=job, status=Status.SKIPPED, message=fail_fast.skipped_message)])
    verdict = f"判定：skipped  ({fail_fast.skipped_message})"
    started = render.render_explain_text(doc)
    assert verdict in started and "诊断细节见 worker 日志" in started
    never = render.render_explain_text(doc, unclaimed=frozenset({"b"}))
    assert verdict in never and "诊断细节见 worker 日志" not in never


def test_explain_to_dict_takes_the_session_source_of_every_scope_from_the_caller():
    """会话与计量的来源只有调用方知道（这个 job 有没有判定明细、读到了会话记录没有），渲染器不设缺省：漏给某个 scope 的来源即抛出，不把它
    标成取自判定明细。给了就原样进 `sessions_source`，补取提示的前半句按它与补取结果选：取自明细的只说 step；来源为 null 而这次补取有
    结果（读到了事件、step 已补上）的只说会话记录；来源为 null 而没有补取结果的连同 step 与会话一并说明。"""
    import pytest

    from gherkai_core.project import RecoveredScope

    job = Job(scope_id="d", scope_name="d", engine="midscene", scenarios=(), timeout_s=300.0, target=Target(device="android", ui_kind="web"))
    jr = JobResult(job=job, status=Status.ABORTED, message="m")
    with pytest.raises(KeyError):
        render.explain_to_dict(run_id="r", status="aborted", results=[jr], session_sources={}, evidence_reader=lambda refs: (None, None))
    read = {"d": RecoveredScope(scenarios=[], sessions=[], truncation=None)}
    for source, recovered, prefix in ((None, {}, render._ABORTED_NO_SESSIONS_HINT), ("verdict", {}, render._ABORTED_PARTIAL_HINT),
                                      (None, read, render._ABORTED_SESSIONS_HINT)):
        [scope] = render.explain_to_dict(run_id="r", status="aborted", results=[jr], session_sources={"d": source}, recovered=recovered,
                                         recovery_errors={"d": "原因"}, evidence_reader=lambda refs: (None, None))["scopes"]
        assert scope["sessions_source"] == source and scope["aborted_hint"] == f"{prefix}：原因"


def test_device_header_lines_show_device_and_console_link():
    """scope 表头（ADR 0051 决策 8）：代表会话的设备描述一行、会话 ARN 对应的 Device Farm 控制台链接一行，run 文本、explain 文本与报告页三处
    同一口径；桌面 job 没有这两行。"""
    import html as html_mod

    from gherkai_core.adapters.report_store.local import render_index_html
    from gherkai_core.model import SessionRecord

    arn = "arn:aws:devicefarm:us-west-2:123456789012:session:proj-1/sess-1/00000"
    job = Job(scope_id="d", scope_name="d", engine="midscene", scenarios=(), timeout_s=300.0)
    sessions = [SessionRecord(session_id="arn:aws:devicefarm:us-west-2:123456789012:session:proj-1/sess-0/00000", name="n0", origin="created",
                              release="confirmed", observed_s=1.0, device={"platform": "android", "model": "Pixel 8"}),
                SessionRecord(session_id=arn, name="n1", origin="created", release="confirmed", observed_s=2.0,
                              device={"platform": "ios", "model": "iPhone 15", "osVersion": "17.5", "unit": "u-1"})]
    jr = JobResult(job=job, status=Status.PASSED, session_id=arn, sessions=sessions, device_observed_s=3.0, device_observed_missing=0)
    run = _result([job], [jr])
    url = "https://us-west-2.console.aws.amazon.com/devicefarm/home?region=us-west-2#/mobile/projects/proj-1/sessions/sess-1"
    txt = render.render_text(run)
    assert "设备: ios iPhone 15 17.5 （u-1）" in txt and f"设备控制台: {url}" in txt  # 取代表会话（session_id）那条的 device，不取首条
    doc = _explain_doc([jr], run_id="r", status="passed", evidence_reader=lambda refs: (None, "no_ref"))
    etxt = render.render_explain_text(doc)
    # explain 的文本 key 用 JSON 字段名（ADR 0042 决策四）；控制台链接同时进 explain JSON 的 scopes[].console_url
    assert "device: platform=ios  model=iPhone 15  osVersion=17.5  unit=u-1" in etxt and f"console_url: {url}" in etxt
    assert doc["scopes"][0]["console_url"] == url
    assert doc["scopes"][0]["sessions"][1]["device"] == {"platform": "ios", "model": "iPhone 15", "osVersion": "17.5", "unit": "u-1"}
    assert "sessions: n0 (origin=created, release=confirmed, observed_s=1.0)、n1 (origin=created, release=confirmed, observed_s=2.0)" in etxt
    page = html_mod.unescape(render_index_html({"run_id": "r", "created_at": "", "report_index": []}, run))
    assert "设备 ios iPhone 15 17.5 （u-1）" in page and f'href="{url}"' in page
    desktop = render.render_text(_sample_run())
    assert "设备:" not in desktop and "设备控制台" not in desktop
    # 代表会话已定而它没有 device：不借别的会话的机型（否则旧机型配新会话的链接）
    bare = JobResult(job=job, status=Status.PASSED, session_id=arn, device_observed_s=3.0, device_observed_missing=0,
                     sessions=[sessions[0], SessionRecord(session_id=arn, name="n1", origin="created", release="confirmed", observed_s=2.0)])
    bare_run = _result([job], [bare])
    assert "设备:" not in render.render_text(bare_run) and f"设备控制台: {url}" in render.render_text(bare_run)
    bare_doc = _explain_doc([bare], run_id="r", status="passed", evidence_reader=lambda refs: (None, "no_ref"))
    assert "device:" not in render.render_explain_text(bare_doc) and "console_url" in bare_doc["scopes"][0]


def test_console_url_only_for_session_arns():
    from gherkai_core.device_session import console_url, device_label

    assert console_url(None) is None and console_url("01a0-agentcore-session") is None  # 桌面 AgentCore 会话 id 不是设备 ARN
    assert console_url("arn:aws:devicefarm:us-west-2:123456789012:session:p/s") == \
        "https://us-west-2.console.aws.amazon.com/devicefarm/home?region=us-west-2#/mobile/projects/p/sessions/s"
    assert device_label(None) is None and device_label({}) is None and device_label({"model": "m"}) == "m"


def test_explain_renders_device_evidence_fields_and_extraction_failure():
    """设备 evidence 的加键（ADR 0051 决策 8 / 0042 决策一、四）：step_kind 非 ai 时点明、url 取不到给 url_missing、controls 按预算列项并给
    total 与截断、controls_missing、page_source 地址与截断标记；设备上 failed 的 step 缺 ref 打抽取失败而非「无 AI 证据」；桌面 evidence
    不出现这些行。"""
    from gherkai_core.model import ReportRef, Scenario, SessionRecord, Step

    sc = Scenario(id="d:0", name="n", steps=(Step(0, "Given", "a"), Step(1, "Then", "b"), Step(2, "Then", "c")))
    job = Job(scope_id="d", scope_name="d", engine="midscene", scenarios=(sc,), timeout_s=300.0)
    jr = JobResult(job=job, status=Status.FAILED, device_observed_s=1.0, device_observed_missing=0,
                   sessions=[SessionRecord(session_id="arn:x", name="n", origin="created", release="confirmed", observed_s=1.0)],
                   scenarios=[ScenarioResult(scenario_id="d:0", status=Status.FAILED, steps=[
                       StepResult(index=0, status=Status.FAILED, report_refs=(ReportRef(kind="evidence", ref="file:///e0.json"),)),
                       StepResult(index=1, status=Status.FAILED, report_refs=(ReportRef(kind="evidence", ref="file:///e1.json"),)),
                       StepResult(index=2, status=Status.FAILED)])])  # 缺 ref
    ev0 = {"schema_version": 1, "step_kind": "navigation", "url": None, "url_missing": "no_web_context",
           "controls": {"items": [{"type": "Button", "id": "login", "text": "登录", "a11y_id": "btn-login"}]
                        + [{"type": "Text", "text": f"t{i}"} for i in range(25)], "total": 40, "truncated": True},
           "page_source": "file:///ps.xml", "page_source_truncated": True, "acts": []}
    ev1 = {"schema_version": 1, "step_kind": "ai", "url": "https://x/y", "controls": None, "controls_missing": "timeout", "acts": []}
    table = {"file:///e0.json": (ev0, None), "file:///e1.json": (ev1, None)}

    def reader(refs):
        return table.get(refs[0].ref, (None, "no_ref")) if refs else (None, "no_ref")

    doc = _explain_doc([jr], run_id="r", status="failed", evidence_reader=reader)
    txt = render.render_explain_text(doc)
    assert "step_kind: navigation" in txt and "url: null  (url_missing: no_web_context)" in txt
    assert "controls: items=26  total=40  truncated=true" in txt and "type=Button  id=login  text=登录  a11y_id=btn-login" in txt
    assert "其余 6 项已省略（--full 查看）" in txt and "page_source: file:///ps.xml  (page_source_truncated: true)" in txt
    assert "step_kind: ai" not in txt and "url: https://x/y" in txt and "controls: null  (controls_missing: timeout)" in txt
    assert render._DEVICE_EVIDENCE_LOST in txt and "无 AI 证据" not in txt
    full = render.render_explain_text(doc, full=True)
    assert "其余 6 项已省略" not in full and "text=t24" in full
    desktop_doc = _explain_doc(_sample_run().details, run_id="r", status="failed", evidence_reader=lambda refs: (None, "no_ref"))
    desktop = render.render_explain_text(desktop_doc)
    assert "step_kind" not in desktop and render._DEVICE_EVIDENCE_LOST not in desktop


def test_desktop_job_with_sessions_lists_sessions_without_device_hints():
    """桌面 worker 也发会话事件（ADR 0051 决策 4）：桌面 job 带会话记录时，未确认停止的会话与结果未知的创建尝试照常列出（run 文本、
    explain 文本与报告页三处），设备侧的内容一律不出现——没有设备占用时长与计量两键、没有设备与控制台两行，failed 的 step 缺证据指针时
    给桌面的「无 AI 证据」，不给设备的抽取失败提示。设备与否按目标判（决策 7），不按有没有会话记录判。"""
    import html as html_mod

    from gherkai_core.adapters.report_store.local import render_index_html
    from gherkai_core.model import Scenario, SessionRecord, Step

    sc = Scenario(id="w:0", name="n", steps=(Step(0, "Then", "a"),))
    job = Job(scope_id="w", scope_name="w", engine="novaact", scenarios=(sc,), timeout_s=300.0)
    sessions = [SessionRecord(session_id="bs-ok", name="bs-ok", origin="created", release="confirmed"),
                SessionRecord(session_id="bs-left", name="bs-left", origin="created", release="unconfirmed"),
                SessionRecord(session_id=None, name="gherkai:r:ab12:2:w", origin="attempted", release="unconfirmed")]
    jr = JobResult(job=job, status=Status.ERROR, error_type="release_failed", message="m", session_id="bs-left", sessions=sessions,
                   scenarios=[ScenarioResult(scenario_id="w:0", status=Status.FAILED,
                                             steps=[StepResult(index=0, status=Status.FAILED)])])  # 缺证据指针
    run = _result([job], [jr])
    txt = render.render_text(run)
    assert "未确认停止的会话: bs-left" in txt and f"{render._ATTEMPTED_LABEL}: gherkai:r:ab12:2:w" in txt
    assert "设备占用时长" not in txt and "设备:" not in txt and "设备控制台" not in txt
    doc = _explain_doc([jr], run_id="r", status="error", evidence_reader=lambda refs: (None, "no_ref"))
    scope = doc["scopes"][0]
    assert [s["name"] for s in scope["sessions"]] == ["bs-ok", "bs-left", "gherkai:r:ab12:2:w"]
    assert not {"device_observed_s", "device_observed_missing", "console_url"} & set(scope)
    etxt = render.render_explain_text(doc)
    assert "sessions: bs-ok (origin=created, release=confirmed, observed_s=null)" in etxt and "device_observed_s" not in etxt
    assert render._EVIDENCE_MISSING_TEXT["no_ref"] in etxt and render._DEVICE_EVIDENCE_LOST not in etxt
    page = html_mod.unescape(render_index_html({"run_id": "r", "created_at": "", "report_index": []}, run))
    assert "未确认停止的会话 <code>bs-left</code>" in page and "结果未知的创建尝试 <code>gherkai:r:ab12:2:w</code>" in page
    assert "设备占用" not in page and "设备控制台" not in page


def test_format_event_renders_session_events_without_endpoints():
    from gherkai_core.model import SessionClosed, SessionOpened

    opened = render.format_event(SessionOpened(scope_id="s", name="gherkai:r:ab:1:s", origin="created", session_id="arn:x",
                                                device={"platform": "android", "model": "m"}))
    assert opened == "session_opened origin=created name=gherkai:r:ab:1:s"
    closed = render.format_event(SessionClosed(scope_id="s", name="n", release="unconfirmed", observed_s=12.5))
    assert closed == "session_closed release=unconfirmed name=n observed_s=12.5"
    from gherkai_core.model import ScopeDone
    assert render.format_event(ScopeDone(scope_id="s", status=Status.ERROR, error_type="acquire_timeout", message="m")) == \
        "scope_done status=error error_type=acquire_timeout"


def test_render_text_no_annotation_on_plain_failed():
    # 反向护栏（ADR 0031 决定六）：普通 failed（shortcircuited=False，含"error 后的 failed"）不加旁注——
    # 判据迁到 shortcircuited 后，只有真被短路的 step 才加旁注，避免误伤正常业务失败。
    from gherkai_core.model import StepResult
    job = Job(scope_id="s", scope_name="s", engine="novaact", scenarios=(), timeout_s=300.0)
    run = _result(
        [job],
        details=[JobResult(job=job, status=Status.ERROR, scenarios=[
            ScenarioResult(scenario_id="s:0", status=Status.ERROR, steps=[
                StepResult(index=0, status=Status.ERROR, error_type="network_error"),
                StepResult(index=1, status=Status.FAILED, error_type="assertion_failed"),  # 普通 failed，非短路
            ]),
        ])],
    )
    txt = render.render_text(run)
    assert "被跳过" not in txt         # 无 shortcircuited step → 全程无旁注


def test_to_dict_shape_and_no_dollar():
    d = render.to_dict(_sample_run())
    assert d["status"] == "passed"
    assert d["total_tokens"] == 10573
    assert d["total_time_worked_s"] is None
    # 不折美元：dict 里只有原生量，无 cost_usd 等字段
    assert "cost_usd" not in d
    assert d["run_id"] == "20260629-test01"
    job = d["jobs"][0]
    # 聚合形态 normalize：jobs[] 只留 scope_id 作 join key；engine/scope_name 在 run_meta.jobs[]（不冗余）
    assert job["scope_id"] == "features/demo.feature:6"
    assert "engine" not in job and "scope_name" not in job
    assert d["run_meta"]["jobs"][0]["engine"] == "midscene"   # def 真值在 run_meta
    assert job["report_refs"] == [
        {"kind": "report", "ref": "file:///x/report.html", "label": "Midscene report"}
    ]
    step1 = job["scenarios"][0]["steps"][1]
    assert step1["votes"] == {"yes": 3, "total": 3}
    assert step1["duration_ms"] == 7000.0


def test_format_event_step_done_with_votes_and_cost():
    ev = StepDone(
        scenario_id="features/demo.feature:6",
        step_index=1,
        status=Status.PASSED,
        votes=Votes(yes=2, total=3),
        cost=Cost(tokens=1234),
    )
    s = render.format_event(ev)
    assert "step_done" in s
    assert "scenario_id=features/demo.feature:6" in s
    assert "step_index=1" in s
    assert "status=passed" in s
    assert "votes=2/3" in s
    assert "tokens=1234" in s


def test_format_event_single_vote_hides_tally():
    # assertion_votes=1 → Votes(1,1)：单次判定无抖动 tally 意义，渲染不显 "1/1"（避免噪声）
    ev = StepDone(scenario_id="x", step_index=0, status=Status.PASSED, votes=Votes(yes=1, total=1))
    s = render.format_event(ev)
    assert "votes=" not in s  # total==1 隐藏
    # 但多票仍显
    ev3 = StepDone(scenario_id="x", step_index=0, status=Status.PASSED, votes=Votes(yes=3, total=3))
    assert "votes=3/3" in render.format_event(ev3)


def test_format_event_omits_scope_id():
    # scope_id 不再进事件行——它归 progress_line 的 `[core <scope>:event]` 前缀，
    # 行内只留前缀没有的字段，避免 `[core login:event] scope_done scope_id=login` 这种重复。
    s = render.format_event(ScopeDone(scope_id="login", session_id="s1"))
    assert "scope_done" in s
    assert "scope_id=" not in s  # scope 归前缀，行内不再重复


def test_progress_line_prefix_is_the_job_handed_over_not_the_event_scope_id():
    """进度行的前缀取调度连同事件交来的 job（ADR 0030 决定一「回调的形态」小节）：事件体的 scopeId 写成别的 job、执行前被拒时兜底写的
    unknown，或事件根本不带 scopeId（scenario 与 step 事件，scenario 也可以不在计划里），前缀都是所属 job 的 scope_id。"""
    from gherkai_core.model import ScenarioStarted

    job = Job(scope_id="features/a.feature:3", scope_name="a", engine="midscene", scenarios=(), timeout_s=60.0)
    for ev in (ScopeDone(scope_id="features/b.feature:9"), ScopeDone(scope_id="unknown"), ScenarioStarted(scenario_id="不在计划里")):
        assert render.progress_line(job, ev) == f"[core features/a.feature:3:event] {render.format_event(ev)}"


# ---- render_run_state：status 的 RunState 人读渲染（前端的事，从 gherkai 归位到此，ADR 0016「归属清算」条）----

def test_render_run_state_lists_jobs_and_session_lineage():
    from gherkai_core.model import JobState, RunState

    state = RunState(run_id="r1", status=Status.RUNNING, high_water_mark=3, jobs={
        "a": JobState("a", Status.PASSED, session_id="sess-1"),
        "b": JobState("b", Status.RUNNING),
    })
    s = render.render_run_state(state)
    assert s.splitlines()[0] == "run r1: running"
    assert "sess-1" in s and "passed" in s          # 有会话血缘则显（表格渲染，只断言内容，ADR 0047）
    assert "running" in s and "None" not in s        # 无则显 -，不打裸 None
    assert "ended_at" not in s  # 未达终态、无 ended_at 时不打该行


def test_render_run_state_shows_ended_at_when_terminal():
    from gherkai_core.model import JobState, RunState

    state = RunState(run_id="r1", status=Status.PASSED, high_water_mark=9,
                     jobs={"a": JobState("a", Status.PASSED)}, ended_at="2026-01-01T00:00:00Z")
    assert "ended_at=2026-01-01T00:00:00Z" in render.render_run_state(state)


def test_render_text_shows_reason_for_fail_fast_states():
    """fail-fast 之后的两种 job 都没有归因（ADR 0031 决定一），人读文本照样给出原因，且不打裸 "None:" 前缀：被中止的 job（aborted）
    的原因在判定明细的 message 里；没有启动、由结束写记 skipped 的 job 没有明细，原因是运行态里的说明。"""
    fail_fast = RUN_ENDINGS["fail-fast"]
    jobs = [Job(scope_id=s, scope_name=s, engine="novaact", scenarios=[], timeout_s=300.0) for s in ("checkout", "login")]
    b = JobResult(job=jobs[1], status=Status.ABORTED)
    b.message = "fail-fast：其他 job 失败，本 job 被中止"
    out = render.render_text(_result(jobs, [b], ended={"checkout": (Status.SKIPPED, fail_fast.skipped_message)},
                                     run_message=fail_fast.run_message))
    assert f"job 'checkout': skipped  ({fail_fast.skipped_message})" in out and "本 job 被中止" in out
    assert "None:" not in out


def test_render_text_step_reason_line_is_single_line_and_only_when_present():
    """step 级原因行（ADR 0042 决策三）：failed/error step 下附「原因: …」，多行/多余空白折叠成一行；passed 步不显。"""
    job = Job(scope_id="s", scope_name="s", engine="novaact", scenarios=(), timeout_s=300.0)
    jr = JobResult(job=job, status=Status.ERROR, scenarios=[ScenarioResult(scenario_id="s:1", status=Status.ERROR, steps=[
        StepResult(index=0, status=Status.PASSED, duration_ms=10.0),
        StepResult(index=1, status=Status.ERROR, error_type="timeout", duration_ms=20.0,
                   message="ActTimeoutError: 超时\n  at foo\n\n  at bar"),
    ])])
    out = render.render_text(_result([job], [jr]))
    lines = out.splitlines()
    reason = [ln for ln in lines if "原因: " in ln]          # 树形渲染：只断言内容（ADR 0047）
    assert len(reason) == 1 and reason[0].endswith("原因: ActTimeoutError: 超时 at foo at bar")
    i0 = next(i for i, ln in enumerate(lines) if "step 0: passed (0.0s)" in ln)
    assert "原因" not in lines[i0 + 1]


def test_job_line_with_error_type_but_no_message_has_no_orphan_colon():
    """job 行有分类、message 为 None → 只显分类 `(worker_crashed)`，不打 `(worker_crashed: None)`——与报告页 index.html 判法一致。"""
    job = Job(scope_id="s", scope_name="s", engine="novaact", scenarios=[], timeout_s=300.0)
    jr = JobResult(job=job, status=Status.ERROR)
    jr.error_type = "worker_crashed"
    out = render.render_text(_result([job], [jr]))
    assert "(worker_crashed)" in out and "None" not in out



def test_run_tree_attaches_reason_and_refs_under_their_step():
    """层级归属（ADR 0047）：原因与产物地址挂在所属 step 下，不挂到 scenario 或 job。"""
    from gherkai_core.model import ReportRef
    job = Job(scope_id="s", scope_name="s", engine="novaact", scenarios=(), timeout_s=300.0)
    st1 = StepResult(index=1, status=Status.FAILED, duration_ms=5.0, message="断言未过",
                     report_refs=[ReportRef(kind="evidence", ref="file:///e.json")])
    jr = JobResult(job=job, status=Status.FAILED, scenarios=[ScenarioResult(scenario_id="s:1", status=Status.FAILED, steps=[
        StepResult(index=0, status=Status.PASSED, duration_ms=1.0), st1])])
    root = render.run_tree(_result([job], [jr]))
    step1 = root.find("step 1: ")
    assert step1 is not None
    labels = [str(c.label) for c in step1.children]
    assert any(l.startswith("原因: 断言未过") for l in labels) and any("file:///e.json" in l for l in labels)
    scenario = root.find("scenario 's:1'")
    assert not any("原因" in str(c.label) for c in scenario.children)   # 原因不挂在 scenario 层
