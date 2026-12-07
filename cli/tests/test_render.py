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

from _exits import outcome, parse_output, Raised, Table, Tree, typed


def _printed(text: str) -> list:
    """命令行用 `print` 输出这段渲染结果时标准输出的各段（按 parse_output：表格、树与其余各行）。

    `render_text`、`render_explain_text` 与 `render_run_state` 的返回值末尾没有换行，命令行打印时补上一个；这里同样只补这一个，返回值
    自己多出或缺少的空行都留在各段里。"""
    return parse_output(text + "\n")


def _sample_summary() -> list:
    """`_sample_run()` 的 run 汇总打印出来的各段：开头一个空行，接着是汇总树。"""
    return ["", Tree([
        (0, "运行结果  总状态: passed"),
        (1, "总墙钟时长: 12.0s"),
        (1, "成本原生量合计: 10573 tokens"),
        (1, "job 'features/demo.feature:6': passed  [10573 tokens]"),
        (2, "scope 墙钟: 11.0s"),
        (2, "scenario 'features/demo.feature:6': passed  (10.0s)"),
        (3, "step 0: passed (3.0s)"),             # 没有投票的 step 不显示投票
        (3, "step 1: passed (7.0s) 投票 3/3"),     # 多票 step 显示计票（与 format_event、index.html 一致）
        (2, "session id: sess-abc"),
        (2, "report（Midscene report）: file:///x/report.html"),  # label 作链接文字，缺 label 时用 kind
    ])]


def _index_page(run_id: str, color: str, body: str) -> str:
    """报告入口页的整页文字：头部（标题带 run 标识，摘要与总状态按 run 状态的颜色 `color` 着色）接 body（从 `<body>` 到页尾）。"""
    return (
        "<!doctype html>\n"
        '<html lang="zh"><head><meta charset="utf-8">\n'
        f"<title>运行报告 {run_id}</title>\n"
        "<style>\n"
        "  body { font: 14px/1.5 -apple-system, system-ui, sans-serif; margin: 2rem; color: #1f2328; }\n"
        "  h1 { font-size: 1.2rem; }\n"
        "  h2 { font-size: 1rem; margin: 1.4rem 0 .5rem; }\n"
        f"  .summary {{ padding: .6rem .9rem; border-left: 4px solid {color}; background: #f6f8fa; margin: 1rem 0; }}\n"
        f"  .status {{ font-weight: 700; color: {color}; text-transform: uppercase; }}\n"
        "  .job { margin: .8rem 0; padding: .5rem .8rem; border: 1px solid #e1e4e8; border-radius: 6px; }\n"
        "  .jobhd b { text-transform: uppercase; font-size: .85em; }\n"
        "  .jobmeta { color: #57606a; font-size: .85em; margin: .2rem 0 .3rem 1.1rem; }\n"
        "  ul.scns, ul.steps { list-style: none; padding-left: 1.1rem; margin: .2rem 0; }\n"
        "  ul.steps { padding-left: 1.6rem; }\n"
        "  ul.scns li, ul.steps li { padding: .15rem 0; }\n"
        "  .scn { color: #1f2328; }\n"
        "  .stp { color: #57606a; }\n"
        "  .t { color: #8c959f; font-size: .85em; }\n"
        "  .votes { color: #0969da; font-size: .85em; }\n"
        "  .err { color: #cf222e; font-size: .85em; }\n"
        "  .note { color: #57606a; font-size: .85em; }\n"
        "  .taint { color: #9a6700; font-size: .85em; }\n"
        "  ul.refs { list-style: none; padding: 0; }\n"
        "  ul.refs li { padding: .35rem 0; border-bottom: 1px solid #eee; }\n"
        "  .dot { display: inline-block; width: .6rem; height: .6rem; border-radius: 50%; margin-right: .5rem; vertical-align: middle; }\n"
        "  .eng { color: #57606a; }\n"
        "  .kind { color: #8250df; font-size: .85em; }\n"
        "  code { background: #eff1f3; padding: .1rem .3rem; border-radius: 4px; }\n"
        "  .empty { color: #57606a; }\n"
        "  /* 判定明细树 ↔ 产物列表的双向关联：📎（树→产物）、↑（产物→树），点击平滑滚动 + 高亮落点 */\n"
        "  .clip, .uplink { text-decoration: none; font-size: .85em; }\n"
        "  .clip { color: #8250df; }\n"
        "  .uplink { color: #57606a; }\n"
        "  html { scroll-behavior: smooth; }\n"
        "  :target { background: #fff8c5; border-radius: 4px; box-shadow: 0 0 0 4px #fff8c5; }\n"
        "</style></head>\n"
        + body)


# 没有报告产物的 run 的入口页的末尾
_NO_ARTIFACTS_TAIL = (
    "<h2>报告产物（0）——引擎原生产物 + 每个 AI 步骤的证据</h2>\n"
    "<p class=\"empty\">本次 run 无报告产物（纯确定性步骤既不产引擎报告、也不产 AI 步骤证据；判定明细见上）。</p>\n"
    "</body></html>\n")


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
    assert _printed(render.render_text(_sample_run())) == _sample_summary()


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
    assert _printed(render.render_text(run)) == ["", Tree([
        (0, "运行结果  总状态: passed"),
        (1, "job 's': passed"),
        (2, "scenario 's:0': passed"),
        (3, "step 0: passed (?)"),
        # step 级 ref 都列在 step 下：缺 label 时用 kind「trajectory」，有 label 时用 label
        (4, "report（trajectory）: file:///t/act_0.html"),
        (4, "report（trajectory 2）: file:///t/act_1.html"),
    ])]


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
    assert _printed(render.render_text(run)) == ["", Tree([
        (0, "运行结果  总状态: error"),
        (1, "job 's': error"),
        (2, "scenario 's:0': error"),
        (3, "step 0: error (?)"),                                         # 上游 error 步本身不加
        (3, "step 1: skipped (?)  ⚠ 因前置 step error 被跳过（未执行）"),  # 被短路的 step 显 skipped 态、加旁注
    ])]


def test_index_html_shortcircuit_note_matches_cli_wording():
    """跨包措辞护栏（ADR 0031 决定六）：报告入口页的短路旁注与本模块的旁注是同一句。

    core 不能 import cli（分层方向），那句在两包各有一份字面量；测试两边都能 import，故护栏放 cli 侧——
    改一处忘改另一处本条就红（此前两包各只被自己的字面量守住，措辞可静默分叉）。入口页与文本树各与写出的同一句整份相比。
    """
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
    # 旁注只挂被短路那一步，与文本树里的旁注逐字相同
    assert render_index_html(manifest, run) == _index_page("r", "#9a6700", (
        "<body>\n"
        "<h1>运行报告</h1>\n"
        "<div class=\"summary\">\n"
        "  <div>run_id: <code>r</code></div>\n"
        "  <div>总状态: <span class=\"status\">error</span> · 墙钟 ? · 成本 —</div>\n"
        "</div>\n"
        "<h2>判定明细（1 job）</h2>\n"
        "<div class=\"job\" id=\"node-j0\"><div class=\"jobhd\"><span class=\"dot\" style=\"background:#9a6700\"></span><code>s</code> "
        "<b>error</b><div class=\"jobmeta\">novaact · 墙钟 ?</div></div><ul class=\"scns\"><li id=\"node-j0-s0\"><span class=\"dot\" "
        "style=\"background:#9a6700\"></span><span class=\"scn\">s:0</span> error <span class=\"t\">?</span><ul class=\"steps\">"
        "<li id=\"node-j0-s0-t0\"><span class=\"dot\" style=\"background:#9a6700\"></span><span class=\"stp\">step[0]</span> error "
        "<span class=\"t\">?</span> <span class=\"err\">network_error</span></li><li id=\"node-j0-s0-t1\"><span class=\"dot\" "
        "style=\"background:#8c959f\"></span><span class=\"stp\">step[1]</span> skipped <span class=\"t\">?</span> "
        "<span class=\"taint\">⚠ 因前置 step error 被跳过（未执行）</span></li></ul></li></ul></div>\n"
        + _NO_ARTIFACTS_TAIL))
    assert _printed(render.render_text(run)) == ["", Tree([
        (0, "运行结果  总状态: error"), (1, "job 's': error"), (2, "scenario 's:0': error"), (3, "step 0: error (?)"),
        (3, "step 1: skipped (?)  ⚠ 因前置 step error 被跳过（未执行）")])]


def test_index_html_scope_skipped_note_matches_cli_wording():
    """跨包措辞护栏（ADR 0051 决策 4 / 0031 决定六）：scope 级 error 后合成的 skipped（shortcircuited=False）在报告入口页与文本树是同一句，
    且不与被短路的旁注混用。"""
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
    assert render_index_html(manifest, run) == _index_page("r", "#9a6700", (
        "<body>\n"
        "<h1>运行报告</h1>\n"
        "<div class=\"summary\">\n"
        "  <div>run_id: <code>r</code></div>\n"
        "  <div>总状态: <span class=\"status\">error</span> · 墙钟 ? · 成本 —</div>\n"
        "</div>\n"
        "<h2>判定明细（1 job）</h2>\n"
        "<div class=\"job\" id=\"node-j0\"><div class=\"jobhd\"><span class=\"dot\" style=\"background:#9a6700\"></span><code>s</code> "
        "<b>error</b> <span class=\"err\">session_lost: 设备没了</span><div class=\"jobmeta\">midscene · 墙钟 ?</div></div>"
        "<ul class=\"scns\"><li id=\"node-j0-s0\"><span class=\"dot\" style=\"background:#8c959f\"></span><span class=\"scn\">s:0</span> "
        "skipped <span class=\"t\">?</span><ul class=\"steps\"><li id=\"node-j0-s0-t0\"><span class=\"dot\" style=\"background:#8c959f\">"
        "</span><span class=\"stp\">step[0]</span> skipped <span class=\"t\">?</span> <span class=\"taint\">未执行（scope 级错误，原因见 job "
        "判定）</span></li><li id=\"node-j0-s0-t1\"><span class=\"dot\" style=\"background:#8c959f\"></span><span class=\"stp\">step[1]</span> "
        "skipped <span class=\"t\">?</span> <span class=\"taint\">未执行（scope 级错误，原因见 job 判定）</span></li></ul></li></ul></div>\n"
        + _NO_ARTIFACTS_TAIL))
    assert _printed(render.render_text(run)) == ["", Tree([
        (0, "运行结果  总状态: error"),
        (1, "job 's': error  (session_lost: 设备没了)"),
        (2, "scenario 's:0': skipped"),
        (3, "step 0: skipped (?)  未执行（scope 级错误，原因见 job 判定）"),
        (3, "step 1: skipped (?)  未执行（scope 级错误，原因见 job 判定）"),
    ])]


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
    assert _printed(render.render_text(_ended_run())) == ["", Tree([
        (0, "运行结果  总状态: aborted"),
        (1, "说明: 已超过允许运行的时间"),
        (1, "job 'a': aborted  (这个 run 已超过允许运行的时间，job 被中止)"),
        (1, "job 'c': skipped  (这个 run 已超过允许运行的时间，job 没有启动)"),
        (1, "job 'b': skipped  (这个 run 已超过允许运行的时间，job 没有启动)"),
    ])]
    assert _printed(render.render_text(_sample_run())) == _sample_summary()


def test_index_html_lists_jobs_ended_without_detail_after_the_others_with_status_and_message():
    """报告入口页（两个 ReportStore 共用的渲染）与文本汇总同一规则：摘要里有 run 级说明；由结束写结束的 job 排在有判定明细的之后、
    按运行定义的次序，写出运行态里的状态与说明。"""
    from gherkai_core.adapters.report_store.local import render_index_html

    assert render_index_html({"run_id": "r", "created_at": "", "report_index": []}, _ended_run()) == _index_page("r", "#8250df", (
        "<body>\n"
        "<h1>运行报告</h1>\n"
        "<div class=\"summary\">\n"
        "  <div>run_id: <code>r</code></div>\n"
        "  <div>总状态: <span class=\"status\">aborted</span> · 墙钟 ? · 成本 —</div>\n"
        "  <div>说明: 已超过允许运行的时间</div>\n"
        "</div>\n"
        "<h2>判定明细（1 job，另有 2 job 没有判定明细）</h2>\n"
        "<div class=\"job\" id=\"node-j0\"><div class=\"jobhd\"><span class=\"dot\" style=\"background:#8250df\"></span><code>a</code> "
        "<b>aborted</b> <span class=\"note\">这个 run 已超过允许运行的时间，job 被中止</span><div class=\"jobmeta\">novaact · 墙钟 ?</div>"
        "</div></div>\n"
        "<div class=\"job\"><div class=\"jobhd\"><span class=\"dot\" style=\"background:#8c959f\"></span><code>c</code> <b>skipped</b> "
        "<span class=\"note\">这个 run 已超过允许运行的时间，job 没有启动</span></div></div>\n"
        "<div class=\"job\"><div class=\"jobhd\"><span class=\"dot\" style=\"background:#8c959f\"></span><code>b</code> <b>skipped</b> "
        "<span class=\"note\">这个 run 已超过允许运行的时间，job 没有启动</span></div></div>\n"
        + _NO_ARTIFACTS_TAIL))
    # 没有 run 级说明的 run，摘要里没有说明这一行
    assert render_index_html({"run_id": "r", "created_at": "", "report_index": []}, _sample_run()) == _index_page("r", "#1a7f37", (
        "<body>\n"
        "<h1>运行报告</h1>\n"
        "<div class=\"summary\">\n"
        "  <div>run_id: <code>r</code></div>\n"
        "  <div>总状态: <span class=\"status\">passed</span> · 墙钟 12.0s · 成本 10573 tokens</div>\n"
        "</div>\n"
        "<h2>判定明细（1 job）</h2>\n"
        "<div class=\"job\" id=\"node-j0\"><div class=\"jobhd\"><span class=\"dot\" style=\"background:#1a7f37\"></span>"
        "<code>features/demo.feature:6</code> <b>passed</b><div class=\"jobmeta\">midscene · 墙钟 11.0s · 10573 tokens · 会话 "
        "<code>sess-abc</code></div></div><ul class=\"scns\"><li id=\"node-j0-s0\"><span class=\"dot\" style=\"background:#1a7f37\"></span>"
        "<span class=\"scn\">features/demo.feature:6</span> passed <span class=\"t\">10.0s</span><ul class=\"steps\">"
        "<li id=\"node-j0-s0-t0\"><span class=\"dot\" style=\"background:#1a7f37\"></span><span class=\"stp\">step[0]</span> passed "
        "<span class=\"t\">3.0s</span></li><li id=\"node-j0-s0-t1\"><span class=\"dot\" style=\"background:#1a7f37\"></span>"
        "<span class=\"stp\">step[1]</span> passed <span class=\"t\">7.0s</span> <span class=\"votes\">3/3 票</span></li></ul></li></ul>"
        "</div>\n"
        + _NO_ARTIFACTS_TAIL))


def test_run_tree_takes_the_job_status_from_the_run_state():
    """job 行的状态取运行态（输出里的状态就是记录里的状态），不取判定明细里的那一份副本；明细只提供 scenario、step 与原因。"""
    from gherkai_core.project import assemble_run_result

    job = Job(scope_id="s", scope_name="s", engine="novaact", scenarios=(), timeout_s=300.0)
    jr = JobResult(job=job, status=Status.PASSED)
    meta = RunMeta(run_id="r", created_at="", jobs=(job,), deadline_at="2026-01-01T01:00:00+00:00",
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)
    state = RunState(run_id="r", status=Status.ERROR, jobs={"s": JobState("s", Status.ERROR)})
    assert _printed(render.render_text(assemble_run_result(meta, state, [jr], duration_ms=None))) == ["", Tree([
        (0, "运行结果  总状态: error"),
        (1, "job 's': error"),
    ])]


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
    assert _printed(render.render_text(run)) == ["", Tree([
        (0, "运行结果  总状态: error"),
        (1, "设备占用时长合计: 90.0s（另有 1 个会话缺计量）"),
        (1, "job 'd': error  (release_failed: m)"),
        (2, "设备占用时长: 90.0s（另有 1 个会话缺计量）"),
        (2, "未确认停止的会话: n-b"),               # 已确认停止的 n-a 不在其中
        (2, "结果未知的创建尝试: n-c"),
    ])]
    assert _printed(render.render_text(_sample_run())) == _sample_summary()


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

    def skipped_step(index: int, keyword: str, text: str) -> dict:
        return {"index": index, "keyword": keyword, "text": text, "status": "skipped", "votes": None, "error_type": None, "message": None,
                "shortcircuited": False, "duration_ms": None, "report_refs": [], "record_missing": False, "record_source": "verdict",
                "evidence": None, "evidence_missing": "no_ref"}

    assert typed(doc) == {"run_id": "r", "status": "error", "scopes": [{
        "scope_id": "d", "engine": "midscene", "status": "error", "error_type": "precheck_failed", "message": "设备不支持",
        "session_id": None, "report_refs": [], "aborted_hint": None,
        "has_step_records": True,  # 合成记录也是记录：判定块不按「零记录」渲染
        "scenarios": [{"scenario_id": "d:0", "name": "n", "status": "skipped", "unfinished": False,
                       "steps": [skipped_step(0, "Given", "a"), skipped_step(1, "Then", "b")]}],
        "recovered_steps": 0,
        "sessions": [{"session_id": None, "name": "n-t", "origin": "attempted", "release": "unconfirmed", "observed_s": None,
                      "provider_minutes": None, "device": None}],
        "device_observed_s": 0.0, "device_observed_missing": 0, "sessions_source": "verdict"}]}
    # explain 文本 key 用 JSON 字段名（ADR 0042 决策四）：会话逐项带 origin / release / observed_s，计量两键按名；全是合成记录也打判定行，
    # 不指去看 worker 日志；合成的 skipped 给「原因见 job 判定」的旁注，不给「无 AI 证据」
    assert _printed(render.render_explain_text(doc, expand_passed=True)) == [Tree([
        (0, "run r  status=error"),
        (1, "scope d  engine=midscene  status=error"),
        (2, "device_observed_s: 0.0  device_observed_missing: 0"),
        (2, "sessions: n-t (origin=attempted, release=unconfirmed, observed_s=null)"),
        (2, "判定：error  (precheck_failed: 设备不支持)"),
        (2, "scenario d:0  n  skipped"),
        (3, "step 0  Given a  skipped  未执行（scope 级错误，原因见 job 判定）"),
        (3, "step 1  Then b  skipped  未执行（scope 级错误，原因见 job 判定）"),
    ])]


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
        return _printed(render.render_explain_text(_explain_doc([jr], run_id="r", status=jr.status.value,
                                                                evidence_reader=lambda refs: (None, "no_ref")), expand_passed=True))

    def shown(status: str, verdict: list[str], step: str) -> list:
        """这个 job 的 explain 文本：run 与 scope 两行给出 status，scope 下依次是 verdict 各行与那一条 scenario；step 是它唯一的 step
        的状态（有记录时 step 下另有一行「无 AI 证据」）。"""
        evidence = [] if step == "无记录（未执行或未上报）" else [(4, "无 AI 证据")]
        return [Tree([(0, f"run r  status={status}"), (1, f"scope d  engine=midscene  status={status}"),
                      *[(2, line) for line in verdict], (2, f"scenario d:0  n  {step}"), (3, f"step 0  Given a  {step}"),
                      *evidence])]

    assert text(JobResult(job=job, status=Status.ERROR, error_type="release_failed", message="m",
                          scenarios=recorded(Status.PASSED))) == shown("error", ["判定：error  (release_failed: m)"], "passed")
    assert text(JobResult(job=job, status=Status.ERROR, error_type="timeout", message="job 超时")) == shown(
        "error", ["判定：error  (timeout: job 超时)", "诊断细节见 worker 日志"], "无记录（未执行或未上报）")
    for empty in (None, ""):  # worker 的 scope_done 可以只给 errorType、message 为 null（与 run 汇总树同一判法）
        assert text(JobResult(job=job, status=Status.ERROR, error_type="engine_error", message=empty,
                              scenarios=recorded(Status.PASSED))) == shown("error", ["判定：error  (engine_error)"], "passed"), empty
    # 有 step 记录的 aborted（error_type 恒为空）：说明里的截断原因与核对提示经判定行显示
    cut = f"收到中断信号：本 job 被中止；事件流被截断：worker 异常：事件行不是 JSON；{TRUNCATION_CHECK_HINT}"
    assert text(JobResult(job=job, status=Status.ABORTED, message=cut, scenarios=recorded(Status.PASSED))) == shown(
        "aborted", [f"判定：aborted  ({cut})"], "passed")
    # 有 step 记录、没有 error_type 的 error（由结束写记下、带说明）同样打
    assert text(JobResult(job=job, status=Status.ERROR, message="提交记录不完整", scenarios=recorded(Status.PASSED))) == shown(
        "error", ["判定：error  (提交记录不完整)"], "passed")
    for status in (Status.PASSED, Status.FAILED):
        assert text(JobResult(job=job, status=status, message="m", scenarios=recorded(status))) == shown(
            status.value, [], status.value), status
    # 没有会话记录的桌面 job 省去会话与计量的各键
    assert typed(_explain_doc(_sample_run().details, run_id="r", status="passed", evidence_reader=lambda refs: (None, "no_ref"))) == {
        "run_id": "r", "status": "passed", "scopes": [{
            "scope_id": "features/demo.feature:6", "engine": "midscene", "status": "passed", "error_type": None, "message": None,
            "session_id": "sess-abc", "report_refs": [{"kind": "report", "ref": "file:///x/report.html", "label": "Midscene report"}],
            "aborted_hint": None, "has_step_records": True, "scenarios": [], "recovered_steps": 0}]}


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
        assert typed(doc) == {"run_id": "r", "status": status.value, "scopes": [{
            "scope_id": "d", "engine": "midscene", "status": status.value, "error_type": None, "message": None, "session_id": None,
            "report_refs": [{"kind": "report", "ref": "file:///x/report.html", "label": "Midscene report"}],
            "aborted_hint": None, "has_step_records": True,
            "scenarios": [{"scenario_id": "d:0", "name": "n", "status": status.value, "unfinished": False, "steps": [{
                "index": 0, "keyword": "Given", "text": "a", "status": status.value, "votes": None, "error_type": None, "message": None,
                "shortcircuited": False, "duration_ms": None, "report_refs": [], "record_missing": False, "record_source": "verdict",
                "evidence": None, "evidence_missing": "no_ref"}]}],
            "recovered_steps": 0}]}, status
        # 产物地址紧随 scope 行、在 scenario 之前；没有判定行
        assert _printed(render.render_explain_text(doc, expand_passed=True)) == [Tree([
            (0, f"run r  status={status.value}"),
            (1, f"scope d  engine=midscene  status={status.value}"),
            (2, "report（Midscene report）: file:///x/report.html"),
            (2, f"scenario d:0  n  {status.value}"),
            (3, f"step 0  Given a  {status.value}"),
            (4, "无 AI 证据"),
        ])], status


def test_explain_text_points_at_worker_logs_only_for_a_job_that_started_a_worker():
    """一条 step 记录都没有、事件流也没补到的 job，文本形态给判定行并指去看 worker 日志；调用方给出的没有启动过 worker 的 job
    （`unclaimed`，运行态里没有认领时刻）只给判定行里的状态与说明（ADR 0042 决策四「记录缺口的两种情形」条）。JSON 文档两者相同。"""
    fail_fast = RUN_ENDINGS["fail-fast"]
    job = Job(scope_id="b", scope_name="b", engine="novaact", scenarios=(), timeout_s=300.0)
    doc = render.explain_to_dict(run_id="r", status="error", evidence_reader=lambda refs: (None, None), session_sources={"b": None},
                                 results=[JobResult(job=job, status=Status.SKIPPED, message=fail_fast.skipped_message)])
    head = [(0, "run r  status=error"), (1, "scope b  engine=novaact  status=skipped"),
            (2, "判定：skipped  (fail-fast：其他 job 出错，本 job 没有启动)")]
    assert _printed(render.render_explain_text(doc)) == [Tree([*head, (2, "诊断细节见 worker 日志")])]
    assert _printed(render.render_explain_text(doc, unclaimed=frozenset({"b"}))) == [Tree(head)]


def test_explain_to_dict_takes_the_session_source_of_every_scope_from_the_caller():
    """会话与计量的来源只有调用方知道（这个 job 有没有判定明细、读到了会话记录没有），渲染器不设缺省：漏给某个 scope 的来源即抛出，不把它
    标成取自判定明细。给了就原样进 `sessions_source`，补取提示的前半句按它与补取结果选：取自明细的只说 step；来源为 null 而这次补取有
    结果（读到了事件、step 已补上）的只说会话记录；来源为 null 而没有补取结果的连同 step 与会话一并说明。"""
    from gherkai_core.project import RecoveredScope

    job = Job(scope_id="d", scope_name="d", engine="midscene", scenarios=(), timeout_s=300.0, target=Target(device="android", ui_kind="web"))
    jr = JobResult(job=job, status=Status.ABORTED, message="m")
    assert outcome(render.explain_to_dict, run_id="r", status="aborted", results=[jr], session_sources={},
                   evidence_reader=lambda refs: (None, None)) == Raised(KeyError, "'d'")
    read = {"d": RecoveredScope(scenarios=[], sessions=[], truncation=None)}
    for source, recovered, prefix in ((None, {}, "无法从事件流补取本 job 已执行 step 的记录、证据与会话记录"),
                                      ("verdict", {}, "无法从事件流补取本 job 已执行 step 的记录与证据"),
                                      (None, read, "无法从事件流补取本 job 的会话记录")):
        assert typed(render.explain_to_dict(run_id="r", status="aborted", results=[jr], session_sources={"d": source},
                                            recovered=recovered, recovery_errors={"d": "原因"},
                                            evidence_reader=lambda refs: (None, None))) == {
            "run_id": "r", "status": "aborted", "scopes": [{
                "scope_id": "d", "engine": "midscene", "status": "aborted", "error_type": None, "message": "m", "session_id": None,
                "report_refs": [], "aborted_hint": f"{prefix}：原因", "has_step_records": False, "scenarios": [], "recovered_steps": 0,
                "sessions": [], "device_observed_s": None, "device_observed_missing": None, "sessions_source": source}]}, source


def test_device_header_lines_show_device_and_console_link():
    """scope 表头（ADR 0051 决策 8）：代表会话的设备描述一行、会话 ARN 对应的 Device Farm 控制台链接一行，run 文本、explain 文本与报告页三处
    同一口径；桌面 job 没有这两行。"""
    from gherkai_core.adapters.report_store.local import render_index_html
    from gherkai_core.model import SessionRecord

    arn0 = "arn:aws:devicefarm:us-west-2:123456789012:session:proj-1/sess-0/00000"
    arn = "arn:aws:devicefarm:us-west-2:123456789012:session:proj-1/sess-1/00000"
    job = Job(scope_id="d", scope_name="d", engine="midscene", scenarios=(), timeout_s=300.0)
    sessions = [SessionRecord(session_id=arn0, name="n0", origin="created",
                              release="confirmed", observed_s=1.0, device={"platform": "android", "model": "Pixel 8"}),
                SessionRecord(session_id=arn, name="n1", origin="created", release="confirmed", observed_s=2.0,
                              device={"platform": "ios", "model": "iPhone 15", "osVersion": "17.5", "unit": "u-1"})]
    jr = JobResult(job=job, status=Status.PASSED, session_id=arn, sessions=sessions, device_observed_s=3.0, device_observed_missing=0)
    run = _result([job], [jr])
    url = "https://us-west-2.console.aws.amazon.com/devicefarm/home?region=us-west-2#/mobile/projects/proj-1/sessions/sess-1"

    def summary(device: list[str]) -> list:
        """这个 job 的 run 汇总：会话标识之后是 device 各行、控制台链接与设备占用时长。"""
        return ["", Tree([(0, "运行结果  总状态: passed"), (1, "job 'd': passed"), (2, f"session id: {arn}"),
                          *[(2, line) for line in device], (2, f"设备控制台: {url}"), (2, "设备占用时长: 3.0s")])]

    def document(device: dict | None) -> dict:
        """这个 job 的 explain 文档，代表会话的 device 是 device。"""
        return {"run_id": "r", "status": "passed", "scopes": [{
            "scope_id": "d", "engine": "midscene", "status": "passed", "error_type": None, "message": None, "session_id": arn,
            "report_refs": [], "aborted_hint": None, "has_step_records": False, "scenarios": [], "recovered_steps": 0,
            "sessions": [{"session_id": arn0, "name": "n0", "origin": "created", "release": "confirmed", "observed_s": 1.0,
                          "provider_minutes": None, "device": {"platform": "android", "model": "Pixel 8"}},
                         {"session_id": arn, "name": "n1", "origin": "created", "release": "confirmed", "observed_s": 2.0,
                          "provider_minutes": None, "device": device}],
            "device_observed_s": 3.0, "device_observed_missing": 0, "sessions_source": "verdict",
            "console_url": url}]}  # 控制台链接同时进 explain JSON 的 scopes[].console_url

    def explained(device: list[str]) -> list:
        """这个 job 的 explain 文本：scope 行下先是 device 各行，再是控制台链接、计量、会话与零记录的判定块。"""
        return [Tree([(0, "run r  status=passed"), (1, f"scope d  engine=midscene  status=passed  session={arn}"),
                      *[(2, line) for line in device], (2, f"console_url: {url}"),
                      (2, "device_observed_s: 3.0  device_observed_missing: 0"),
                      (2, "sessions: n0 (origin=created, release=confirmed, observed_s=1.0)、n1 (origin=created, release=confirmed, "
                          "observed_s=2.0)"),
                      (2, "判定：passed"), (2, "诊断细节见 worker 日志")])]

    # 取代表会话（session_id）那条的 device，不取首条
    assert _printed(render.render_text(run)) == summary(["设备: ios iPhone 15 17.5 （u-1）"])
    doc = _explain_doc([jr], run_id="r", status="passed", evidence_reader=lambda refs: (None, "no_ref"))
    assert typed(doc) == document({"platform": "ios", "model": "iPhone 15", "osVersion": "17.5", "unit": "u-1"})
    # explain 的文本 key 用 JSON 字段名（ADR 0042 决策四）
    assert _printed(render.render_explain_text(doc)) == explained(["device: platform=ios  model=iPhone 15  osVersion=17.5  unit=u-1"])
    assert render_index_html({"run_id": "r", "created_at": "", "report_index": []}, run) == _index_page("r", "#1a7f37", (
        "<body>\n"
        "<h1>运行报告</h1>\n"
        "<div class=\"summary\">\n"
        "  <div>run_id: <code>r</code></div>\n"
        "  <div>总状态: <span class=\"status\">passed</span> · 墙钟 ? · 成本 —</div>\n"
        "</div>\n"
        "<h2>判定明细（1 job）</h2>\n"
        "<div class=\"job\" id=\"node-j0\"><div class=\"jobhd\"><span class=\"dot\" style=\"background:#1a7f37\"></span><code>d</code> "
        f"<b>passed</b><div class=\"jobmeta\">midscene · 墙钟 ? · 会话 <code>{arn}</code> · 设备 ios iPhone 15 17.5 （u-1） · "
        f"<a href=\"{url}\">设备控制台</a> · 设备占用 3.0s</div></div></div>\n"
        + _NO_ARTIFACTS_TAIL))
    assert _printed(render.render_text(_sample_run())) == _sample_summary()
    # 代表会话已定而它没有 device：不借别的会话的机型（否则旧机型配新会话的链接）
    bare = JobResult(job=job, status=Status.PASSED, session_id=arn, device_observed_s=3.0, device_observed_missing=0,
                     sessions=[sessions[0], SessionRecord(session_id=arn, name="n1", origin="created", release="confirmed", observed_s=2.0)])
    assert _printed(render.render_text(_result([job], [bare]))) == summary([])
    bare_doc = _explain_doc([bare], run_id="r", status="passed", evidence_reader=lambda refs: (None, "no_ref"))
    assert typed(bare_doc) == document(None)
    assert _printed(render.render_explain_text(bare_doc)) == explained([])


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

    def device_tree(items: list[tuple[int, str]]) -> list:
        """这个 job 的 explain 文本，step 0 的控件各项是 items。"""
        return [Tree([
            (0, "run r  status=failed"),
            (1, "scope d  engine=midscene  status=failed"),
            (2, "device_observed_s: 1.0  device_observed_missing: 0"),
            (2, "sessions: n (origin=created, release=confirmed, observed_s=1.0)"),
            (2, "scenario d:0  n  failed"),
            (3, "step 0  Given a  failed"),
            (4, "step_kind: navigation"),
            (4, "url: null  (url_missing: no_web_context)"),
            (4, "controls: items=26  total=40  truncated=true"),
            (5, "type=Button  id=login  text=登录  a11y_id=btn-login"),
            *items,
            (4, "page_source: file:///ps.xml  (page_source_truncated: true)"),
            (3, "step 1  Then b  failed"),            # step_kind 为 ai 时不点明
            (4, "url: https://x/y"),
            (4, "controls: null  (controls_missing: timeout)"),
            (3, "step 2  Then c  failed"),
            (4, "证据缺失（设备目标上这一步应产证据，抽取失败）"),  # 不是桌面的「无 AI 证据」
        ])]

    # 文本形态按预算列出前 20 项控件，其余几项给一句；--full 全列
    assert _printed(render.render_explain_text(doc)) == device_tree(
        [*[(5, f"type=Text  text=t{i}") for i in range(19)], (5, "其余 6 项已省略（--full 查看）")])
    assert _printed(render.render_explain_text(doc, full=True)) == device_tree([(5, f"type=Text  text=t{i}") for i in range(25)])
    # 桌面 job 的各 step 都通过、文本里不展开，没有设备 evidence 的各行
    desktop_doc = _explain_doc(_sample_run().details, run_id="r", status="failed", evidence_reader=lambda refs: (None, "no_ref"))
    assert _printed(render.render_explain_text(desktop_doc)) == [Tree([
        (0, "run r  status=failed"),
        (1, "scope features/demo.feature:6  engine=midscene  status=passed  session=sess-abc"),
        (2, "report（Midscene report）: file:///x/report.html"),
    ])]


def test_desktop_job_with_sessions_lists_sessions_without_device_hints():
    """桌面 worker 也发会话事件（ADR 0051 决策 4）：桌面 job 带会话记录时，未确认停止的会话与结果未知的创建尝试照常列出（run 文本、
    explain 文本与报告页三处），设备侧的内容一律不出现——没有设备占用时长与计量两键、没有设备与控制台两行，failed 的 step 缺证据指针时
    给桌面的「无 AI 证据」，不给设备的抽取失败提示。设备与否按目标判（决策 7），不按有没有会话记录判。"""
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
    assert _printed(render.render_text(run)) == ["", Tree([
        (0, "运行结果  总状态: error"),
        (1, "job 'w': error  (release_failed: m)"),
        (2, "scenario 'w:0': failed"),
        (3, "step 0: failed (?)"),
        (2, "session id: bs-left"),
        (2, "未确认停止的会话: bs-left"),
        (2, "结果未知的创建尝试: gherkai:r:ab12:2:w"),
    ])]
    doc = _explain_doc([jr], run_id="r", status="error", evidence_reader=lambda refs: (None, "no_ref"))

    def session(session_id, name, origin, release):
        return {"session_id": session_id, "name": name, "origin": origin, "release": release, "observed_s": None,
                "provider_minutes": None, "device": None}

    # 没有设备计量两键与 console_url
    assert typed(doc) == {"run_id": "r", "status": "error", "scopes": [{
        "scope_id": "w", "engine": "novaact", "status": "error", "error_type": "release_failed", "message": "m",
        "session_id": "bs-left", "report_refs": [], "aborted_hint": None, "has_step_records": True, "recovered_steps": 0,
        "sessions_source": "verdict",
        "sessions": [session("bs-ok", "bs-ok", "created", "confirmed"), session("bs-left", "bs-left", "created", "unconfirmed"),
                     session(None, "gherkai:r:ab12:2:w", "attempted", "unconfirmed")],
        "scenarios": [{"scenario_id": "w:0", "name": "n", "status": "failed", "unfinished": False, "steps": [{
            "index": 0, "keyword": "Then", "text": "a", "status": "failed", "duration_ms": None, "error_type": None,
            "message": None, "votes": None, "shortcircuited": False, "report_refs": [], "record_missing": False,
            "record_source": "verdict", "evidence": None, "evidence_missing": "no_ref"}]}]}]}
    assert _printed(render.render_explain_text(doc)) == [Tree([
        (0, "run r  status=error"),
        (1, "scope w  engine=novaact  status=error  session=bs-left"),
        (2, "sessions: bs-ok (origin=created, release=confirmed, observed_s=null)、bs-left (origin=created, release=unconfirmed, "
            "observed_s=null)、gherkai:r:ab12:2:w (origin=attempted, release=unconfirmed, observed_s=null)"),
        (2, "判定：error  (release_failed: m)"),
        (2, "scenario w:0  n  failed"),
        (3, "step 0  Then a  failed"),
        (4, "无 AI 证据"),
    ])]
    assert render_index_html({"run_id": "r", "created_at": "", "report_index": []}, run) == _index_page("r", "#9a6700", (
        "<body>\n"
        "<h1>运行报告</h1>\n"
        "<div class=\"summary\">\n"
        "  <div>run_id: <code>r</code></div>\n"
        "  <div>总状态: <span class=\"status\">error</span> · 墙钟 ? · 成本 —</div>\n"
        "</div>\n"
        "<h2>判定明细（1 job）</h2>\n"
        "<div class=\"job\" id=\"node-j0\"><div class=\"jobhd\"><span class=\"dot\" style=\"background:#9a6700\"></span><code>w</code> "
        "<b>error</b> <span class=\"err\">release_failed: m</span><div class=\"jobmeta\">novaact · 墙钟 ? · 会话 <code>bs-left</code> · "
        "未确认停止的会话 <code>bs-left</code> · 结果未知的创建尝试 <code>gherkai:r:ab12:2:w</code></div></div><ul class=\"scns\">"
        "<li id=\"node-j0-s0\"><span class=\"dot\" style=\"background:#cf222e\"></span><span class=\"scn\">w:0</span> failed "
        "<span class=\"t\">?</span><ul class=\"steps\"><li id=\"node-j0-s0-t0\"><span class=\"dot\" style=\"background:#cf222e\"></span>"
        "<span class=\"stp\">step[0]</span> failed <span class=\"t\">?</span></li></ul></li></ul></div>\n"
        + _NO_ARTIFACTS_TAIL))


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
    assert _printed(render.render_text(run)) == ["", Tree([
        (0, "运行结果  总状态: error"),
        (1, "job 's': error"),
        (2, "scenario 's:0': error"),
        (3, "step 0: error (?)"),
        (3, "step 1: failed (?)"),  # 没有被短路的 step：全程没有旁注
    ])]


def test_to_dict_shape_and_no_dollar():
    def step(index: int, duration_ms: float, votes: dict | None) -> dict:
        return {"index": index, "status": "passed", "duration_ms": duration_ms, "votes": votes, "error_type": None, "message": None,
                "report_refs": [], "shortcircuited": False}

    # 不折美元：只有原生量，没有 cost_usd 一类的键。jobs[] 只留 scope_id 作关联键，engine 与 scope_name 只在 run_meta.jobs[] 里
    assert typed(render.to_dict(_sample_run())) == {
        "run_id": "20260629-test01",
        "run_meta": {
            "schema_version": 2, "cli_version": None, "worker_protocol_version": 2, "run_id": "20260629-test01", "created_at": "", "deadline_at": "2026-01-01T01:00:00+00:00",
            "jobs": [{"scope_id": "features/demo.feature:6", "scope_name": "demo", "engine": "midscene", "scenarios": [],
                      "assertion_votes": 1, "timeout_s": 300.0, "target": {"device": "desktop", "ui_kind": "web"},
                      "device_request": None}],
            "extra_http_headers": None, "max_concurrency": None, "steps_dir": None, "worker_variant": None, "worker_task_defs": None,
            "session_warmup_url": None},
        "status": "passed", "message": None, "duration_ms": 12000.0, "total_tokens": 10573, "total_time_worked_s": None,
        "jobs": [{
            "scope_id": "features/demo.feature:6", "status": "passed", "duration_ms": 11000.0, "total_tokens": 10573,
            "total_time_worked_s": None, "session_id": "sess-abc", "error_type": None, "message": None,
            "report_refs": [{"kind": "report", "ref": "file:///x/report.html", "label": "Midscene report"}],
            "scenarios": [{"scenario_id": "features/demo.feature:6", "status": "passed", "duration_ms": 10000.0, "report_refs": [],
                           "steps": [step(0, 3000.0, None), step(1, 7000.0, {"yes": 3, "total": 3})]}]}]}


def test_format_event_step_done_with_votes_and_cost():
    ev = StepDone(
        scenario_id="features/demo.feature:6",
        step_index=1,
        status=Status.PASSED,
        votes=Votes(yes=2, total=3),
        cost=Cost(tokens=1234),
    )
    assert render.format_event(ev) == "step_done scenario_id=features/demo.feature:6 step_index=1 status=passed votes=2/3 tokens=1234"


def test_format_event_single_vote_hides_tally():
    # assertion_votes=1 → Votes(1,1)：单次判定无抖动 tally 意义，渲染不显 "1/1"（避免噪声）
    ev = StepDone(scenario_id="x", step_index=0, status=Status.PASSED, votes=Votes(yes=1, total=1))
    assert render.format_event(ev) == "step_done scenario_id=x step_index=0 status=passed"  # total==1 隐藏
    # 但多票仍显
    ev3 = StepDone(scenario_id="x", step_index=0, status=Status.PASSED, votes=Votes(yes=3, total=3))
    assert render.format_event(ev3) == "step_done scenario_id=x step_index=0 status=passed votes=3/3"


def test_format_event_omits_scope_id():
    # scope_id 不再进事件行——它归 progress_line 的 `[core <scope>:event]` 前缀，
    # 行内只留前缀没有的字段，避免 `[core login:event] scope_done scope_id=login` 这种重复。
    assert render.format_event(ScopeDone(scope_id="login", session_id="s1")) == "scope_done"  # scope 归前缀，行内不再重复


def test_progress_line_prefix_is_the_job_handed_over_not_the_event_scope_id():
    """进度行的前缀取调度连同事件交来的 job（ADR 0030 决定一「回调的形态」小节）：事件体的 scopeId 写成别的 job、执行前被拒时兜底写的
    unknown，或事件根本不带 scopeId（scenario 与 step 事件，scenario 也可以不在计划里），前缀都是所属 job 的 scope_id。"""
    from gherkai_core.model import ScenarioStarted

    job = Job(scope_id="features/a.feature:3", scope_name="a", engine="midscene", scenarios=(), timeout_s=60.0)
    for ev, line in ((ScopeDone(scope_id="features/b.feature:9"), "scope_done"), (ScopeDone(scope_id="unknown"), "scope_done"),
                     (ScenarioStarted(scenario_id="不在计划里"), "scenario_started scenario_id=不在计划里")):
        assert render.progress_line(job, ev) == f"[core features/a.feature:3:event] {line}"


# ---- render_run_state：status 的 RunState 人读渲染（前端的事，从 gherkai 归位到此，ADR 0016「归属清算」条）----

def test_render_run_state_lists_jobs_and_session_lineage():
    from gherkai_core.model import JobState, RunState

    state = RunState(run_id="r1", status=Status.RUNNING, high_water_mark=3, jobs={
        "a": JobState("a", Status.PASSED, session_id="sess-1"),
        "b": JobState("b", Status.RUNNING),
    })
    # 有会话血缘则显示，没有的显示 -、不打裸 None；未达终态、没有 ended_at 时不打这一行（表格比各格的内容，ADR 0047）
    assert _printed(render.render_run_state(state)) == [
        "run r1: running",
        Table(["scope_id", "状态", "session"], [["a", "passed", "sess-1"], ["b", "running", "-"]]),
    ]


def test_render_run_state_shows_ended_at_when_terminal():
    from gherkai_core.model import JobState, RunState

    state = RunState(run_id="r1", status=Status.PASSED, high_water_mark=9,
                     jobs={"a": JobState("a", Status.PASSED)}, ended_at="2026-01-01T00:00:00Z")
    assert _printed(render.render_run_state(state)) == [
        "run r1: passed",
        Table(["scope_id", "状态", "session"], [["a", "passed", "-"]]),
        "ended_at=2026-01-01T00:00:00Z",
    ]


def test_render_text_shows_reason_for_fail_fast_states():
    """fail-fast 之后的两种 job 都没有归因（ADR 0031 决定一），人读文本照样给出原因，且不打裸 "None:" 前缀：被中止的 job（aborted）
    的原因在判定明细的 message 里；没有启动、由结束写记 skipped 的 job 没有明细，原因是运行态里的说明。"""
    fail_fast = RUN_ENDINGS["fail-fast"]
    jobs = [Job(scope_id=s, scope_name=s, engine="novaact", scenarios=[], timeout_s=300.0) for s in ("checkout", "login")]
    b = JobResult(job=jobs[1], status=Status.ABORTED)
    b.message = "fail-fast：其他 job 失败，本 job 被中止"
    out = render.render_text(_result(jobs, [b], ended={"checkout": (Status.SKIPPED, fail_fast.skipped_message)},
                                     run_message=fail_fast.run_message))
    assert _printed(out) == ["", Tree([
        (0, "运行结果  总状态: aborted"),
        (1, "说明: 有 job 出错，余下的 job 不再启动（fail-fast）"),
        (1, "job 'login': aborted  (fail-fast：其他 job 失败，本 job 被中止)"),
        (1, "job 'checkout': skipped  (fail-fast：其他 job 出错，本 job 没有启动)"),
    ])]


def test_render_text_step_reason_line_is_single_line_and_only_when_present():
    """step 级原因行（ADR 0042 决策三）：failed/error step 下附「原因: …」，多行/多余空白折叠成一行；passed 步不显。"""
    job = Job(scope_id="s", scope_name="s", engine="novaact", scenarios=(), timeout_s=300.0)
    jr = JobResult(job=job, status=Status.ERROR, scenarios=[ScenarioResult(scenario_id="s:1", status=Status.ERROR, steps=[
        StepResult(index=0, status=Status.PASSED, duration_ms=10.0),
        StepResult(index=1, status=Status.ERROR, error_type="timeout", duration_ms=20.0,
                   message="ActTimeoutError: 超时\n  at foo\n\n  at bar"),
    ])])
    assert _printed(render.render_text(_result([job], [jr]))) == ["", Tree([
        (0, "运行结果  总状态: error"),
        (1, "job 's': error"),
        (2, "scenario 's:1': error"),
        (3, "step 0: passed (0.0s)"),
        (3, "step 1: error (0.0s)"),
        (4, "原因: ActTimeoutError: 超时 at foo at bar"),
    ])]


def test_job_line_with_error_type_but_no_message_has_no_orphan_colon():
    """job 行有分类、message 为 None → 只显分类 `(worker_crashed)`，不打 `(worker_crashed: None)`——与报告页 index.html 判法一致。"""
    job = Job(scope_id="s", scope_name="s", engine="novaact", scenarios=[], timeout_s=300.0)
    jr = JobResult(job=job, status=Status.ERROR)
    jr.error_type = "worker_crashed"
    assert _printed(render.render_text(_result([job], [jr]))) == ["", Tree([
        (0, "运行结果  总状态: error"),
        (1, "job 's': error  (worker_crashed)"),
    ])]



def test_run_tree_attaches_reason_and_refs_under_their_step():
    """层级归属（ADR 0047）：原因与产物地址挂在所属 step 下，不挂到 scenario 或 job。"""
    from gherkai_core.model import ReportRef
    job = Job(scope_id="s", scope_name="s", engine="novaact", scenarios=(), timeout_s=300.0)
    st1 = StepResult(index=1, status=Status.FAILED, duration_ms=5.0, message="断言未过",
                     report_refs=[ReportRef(kind="evidence", ref="file:///e.json")])
    jr = JobResult(job=job, status=Status.FAILED, scenarios=[ScenarioResult(scenario_id="s:1", status=Status.FAILED, steps=[
        StepResult(index=0, status=Status.PASSED, duration_ms=1.0), st1])])
    assert _printed(render.render_text(_result([job], [jr]))) == ["", Tree([
        (0, "运行结果  总状态: failed"),
        (1, "job 's': failed"),
        (2, "scenario 's:1': failed"),
        (3, "step 0: passed (0.0s)"),
        (3, "step 1: failed (0.0s)"),
        (4, "原因: 断言未过"),
        (4, "report（evidence）: file:///e.json"),
    ])]
