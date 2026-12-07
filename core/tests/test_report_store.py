"""LocalReportStore 单测（ADR 0027）：归集 manifest + index，纯本地、不连引擎。"""
import os
import sys
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import url2pathname

from gherkai_core.adapters.report_store.local import LocalReportStore
from gherkai_core.model import (
    Job,
    JobResult,
    JobState,
    ReportRef,
    ResourceUri,
    RunMeta,
    RunResult,
    RunState,
    ScenarioResult,
    Status,
    StepResult,
    Votes,
)
from gherkai_core.project import assemble_run_result
from gherkai_core.wire import WORKER_PROTOCOL_VERSION

# 整份出口的共用辅助在 cli/tests（与 _doc_rules.py 同样经 sys.path 复用）
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import json_doc  # noqa: E402


def _manifest(run_dir: Path):
    """run 目录里写下的 manifest.json，读成值（文件末尾没有换行）。"""
    return json_doc((run_dir / "manifest.json").read_bytes().decode("utf-8"), end="")


def _entry(scope_id: str, engine: str, kind: str, href: str | None, *, scenario_id: str | None = None,
           step_index: int | None = None, label: str | None = None) -> dict:
    """manifest 的 report_index 里的一条（全部键）。"""
    return {"scope_id": scope_id, "scenario_id": scenario_id, "step_index": step_index, "engine": engine, "kind": kind, "href": href,
            "label": label}


def _uri_to_path(uri: str) -> Path:
    """write() 现返回 file:// ResourceUri（ADR 0027 统一资源指针）；测试侧还原成本地 Path 读内容。"""
    return Path(url2pathname(urlparse(uri).path))


def _page(run_id: str, color: str, body: str) -> str:
    """入口页的整页：页头的标题带 run 标识，样式表是固定的，其中摘要的边线与总状态的颜色是 run 的状态色（color）；body 是自 <body> 起的
    其余部分。"""
    return ('<!doctype html>\n'
            '<html lang="zh"><head><meta charset="utf-8">\n'
            f'<title>运行报告 {run_id}</title>\n'
            '<style>\n'
            '  body { font: 14px/1.5 -apple-system, system-ui, sans-serif; margin: 2rem; color: #1f2328; }\n'
            '  h1 { font-size: 1.2rem; }\n'
            '  h2 { font-size: 1rem; margin: 1.4rem 0 .5rem; }\n'
            f'  .summary {{ padding: .6rem .9rem; border-left: 4px solid {color}; background: #f6f8fa; margin: 1rem 0; }}\n'
            f'  .status {{ font-weight: 700; color: {color}; text-transform: uppercase; }}\n'
            '  .job { margin: .8rem 0; padding: .5rem .8rem; border: 1px solid #e1e4e8; border-radius: 6px; }\n'
            '  .jobhd b { text-transform: uppercase; font-size: .85em; }\n'
            '  .jobmeta { color: #57606a; font-size: .85em; margin: .2rem 0 .3rem 1.1rem; }\n'
            '  ul.scns, ul.steps { list-style: none; padding-left: 1.1rem; margin: .2rem 0; }\n'
            '  ul.steps { padding-left: 1.6rem; }\n'
            '  ul.scns li, ul.steps li { padding: .15rem 0; }\n'
            '  .scn { color: #1f2328; }\n'
            '  .stp { color: #57606a; }\n'
            '  .t { color: #8c959f; font-size: .85em; }\n'
            '  .votes { color: #0969da; font-size: .85em; }\n'
            '  .err { color: #cf222e; font-size: .85em; }\n'
            '  .note { color: #57606a; font-size: .85em; }\n'
            '  .taint { color: #9a6700; font-size: .85em; }\n'
            '  ul.refs { list-style: none; padding: 0; }\n'
            '  ul.refs li { padding: .35rem 0; border-bottom: 1px solid #eee; }\n'
            '  .dot { display: inline-block; width: .6rem; height: .6rem; border-radius: 50%; margin-right: .5rem; vertical-align: middle; }\n'
            '  .eng { color: #57606a; }\n'
            '  .kind { color: #8250df; font-size: .85em; }\n'
            '  code { background: #eff1f3; padding: .1rem .3rem; border-radius: 4px; }\n'
            '  .empty { color: #57606a; }\n'
            '  /* 判定明细树 ↔ 产物列表的双向关联：📎（树→产物）、↑（产物→树），点击平滑滚动 + 高亮落点 */\n'
            '  .clip, .uplink { text-decoration: none; font-size: .85em; }\n'
            '  .clip { color: #8250df; }\n'
            '  .uplink { color: #57606a; }\n'
            '  html { scroll-behavior: smooth; }\n'
            '  :target { background: #fff8c5; border-radius: 4px; box-shadow: 0 0 0 4px #fff8c5; }\n'
            '</style></head>\n'
            + body)


# 入口页上没有报告产物时的那一节（标题与空态说明）
_NO_REFS = ('<h2>报告产物（0）——引擎原生产物 + 每个 AI 步骤的证据</h2>\n'
            '<p class="empty">本次 run 无报告产物（纯确定性步骤既不产引擎报告、也不产 AI 步骤证据；判定明细见上）。</p>\n')


def _jr(scope_id: str, engine: str, **kw) -> JobResult:
    """测试 helper：JobResult 持有 Job（definition）+ 判定字段。"""
    job = Job(scope_id=scope_id, scope_name=scope_id, engine=engine, scenarios=(), timeout_s=300.0)
    return JobResult(job=job, **kw)


def _rr(run_id: str, jobs: list[JobResult], *, status: Status, duration_ms: float | None = None, message: str | None = None,
        without_detail: tuple[tuple[str, Status, str | None], ...] = ()) -> RunResult:
    """测试 helper：与生产同一处组装 RunResult（`project.assemble_run_result`）。jobs 是有判定明细的 job，运行态里它们的状态取明细的
    状态；without_detail 是由结束写结束的 job，每项 (scope_id, 状态, job 级说明)，排在运行定义的末尾。status 与 message 是运行态的 run 级
    状态与说明；原生量合计由明细求和。"""
    ended = tuple(Job(scope_id=sid, scope_name=sid, engine="novaact", scenarios=(), timeout_s=300.0) for sid, _, _ in without_detail)
    meta = RunMeta(run_id=run_id, created_at="", jobs=tuple(jr.job for jr in jobs) + ended,
                   deadline_at="2026-01-01T01:00:00+00:00", worker_protocol_version=WORKER_PROTOCOL_VERSION)
    states = {jr.scope_id: JobState(jr.scope_id, jr.status) for jr in jobs}
    states.update({sid: JobState(sid, st, message=msg) for sid, st, msg in without_detail})
    state = RunState(run_id=run_id, status=status, jobs=states, message=message)
    return assemble_run_result(meta, state, jobs, duration_ms=duration_ms)


_RUN_ID = "20260629-abc123"


def _run_with_refs(tmp: Path) -> RunResult:
    # 造真实产物文件，落在 **run 树内**（reports/<run_id>/ 下，对齐真实用法：cli 把 SDK 落点设进 run 目录，
    # ADR 0027）——使 href 相对化命中；相对 run_dir 后 href 应是 "midscene-run/report/x.html" 这类树内相对路径。
    run_dir = tmp / "reports" / _RUN_ID
    report = run_dir / "midscene-run" / "report"
    report.mkdir(parents=True)
    html = report / "x.html"
    html.write_text("<html>原生报告</html>", encoding="utf-8")
    traj = run_dir / "nova-trajectories" / "sess"
    traj.mkdir(parents=True)
    traj_html = traj / "act_0.html"
    traj_html.write_text("<html>traj</html>", encoding="utf-8")
    return _rr(
        _RUN_ID,
        [
            _jr(
                "features/wiki.feature:6", "midscene",
                status=Status.PASSED,
                total_tokens=10573,
                duration_ms=11000.0,
                # scope 级 ref（Midscene report，kind=report，ADR 0027）
                report_refs=(ReportRef(kind="report", ref=ResourceUri(f"file://{html}"), label="Midscene report"),),
                scenarios=[
                    ScenarioResult(
                        scenario_id="features/wiki.feature:6",
                        status=Status.PASSED,
                        # step 级 ref（Nova trajectory 下沉，kind=trajectory，ADR 0027）
                        steps=[StepResult(index=0, status=Status.PASSED,
                                          report_refs=(ReportRef(kind="trajectory", ref=ResourceUri(f"file://{traj_html}")),))],
                    )
                ],
            )
        ],
        status=Status.PASSED,
        duration_ms=12000.0,
    )


def test_writes_manifest_and_index(tmp_path: Path):
    run = _run_with_refs(tmp_path)
    store = LocalReportStore(tmp_path / "reports")
    index = store.write(run.run_id, run, created_at="2026-06-29T00:00:00Z")

    run_dir = tmp_path / "reports" / "20260629-abc123"
    # write 返回 index.html 的 file:// ResourceUri
    assert index == (run_dir / "index.html").resolve().as_uri()
    # 原子写（tmp+rename）不许留残骸、也不许把产物权限收窄成 owner-only——报告是给人/CI/静态 server 读的：run 目录里只有两份报告文件与
    # 用例摆进去的产物，两份报告文件都是 0644
    assert (sorted(p.name for p in run_dir.iterdir()),
            {name: (run_dir / name).stat().st_mode & 0o777 for name in ("manifest.json", "index.html")}) == (
        ["index.html", "manifest.json", "midscene-run", "nova-trajectories"], {"manifest.json": 0o644, "index.html": 0o644})


def test_report_files_keep_explicit_mode_under_tight_umask(tmp_path: Path):
    """收紧 umask 也必须落 0644——这是「报告写面退回 write_text」的判别式护栏。

    `write_text` 的权限随 umask 走（077 下落成 0600），原子助手显式 chmod 成声明的 mode；报告是给人/CI/
    静态 server 读的那一份（ADR 0027），权限不该随环境漂移。原子性本身由 test_atomic_write.py 的通用用例钉。
    """
    run = _run_with_refs(tmp_path)
    old_umask = os.umask(0o077)
    try:
        LocalReportStore(tmp_path / "reports").write(run.run_id, run, created_at="2026-06-29T00:00:00Z")
    finally:
        os.umask(old_umask)
    run_dir = tmp_path / "reports" / _RUN_ID
    for name in ("manifest.json", "index.html"):
        assert (run_dir / name).stat().st_mode & 0o777 == 0o644, (name, oct((run_dir / name).stat().st_mode & 0o777))


def test_manifest_shape(tmp_path: Path):
    run = _run_with_refs(tmp_path)
    store = LocalReportStore(tmp_path / "reports")
    store.write(run.run_id, run, created_at="2026-06-29T00:00:00Z")
    # 不带产品名（tool）、不内嵌 result 真值副本（靠 run_id 软引用，判定真值在 ResultStore）。report_index 扁平投影：scope 级
    # （scenario_id 与 step_index 为空）report 与 step 级 trajectory 各一条，粒度由挂载层级表达、不由 kind（ADR 0027）；每条只含 href
    # （导航链接），不含 ref（原始指针无人读、会成绝对泄漏）；产物在 run 树内，href 是相对 run_dir 的 POSIX 路径（目录可整体搬走、链接不断）
    assert _manifest(tmp_path / "reports" / "20260629-abc123") == {
        "schema_version": 1, "run_id": "20260629-abc123", "created_at": "2026-06-29T00:00:00Z",
        "report_index": [
            _entry("features/wiki.feature:6", "midscene", "report", "midscene-run/report/x.html", label="Midscene report"),
            _entry("features/wiki.feature:6", "midscene", "trajectory", "nova-trajectories/sess/act_0.html",
                   scenario_id="features/wiki.feature:6", step_index=0)]}


def test_index_html_links_and_summary(tmp_path: Path):
    # 摘要带 run_id、总状态、墙钟与成本；判定明细块：scope_id / scenario_id / step 直接呈现在页上（不止产物导航）；产物导航里 label 作锚文本，
    # kind 原样回显（不分支），step 级 trajectory 带 step[N]（同 scenario 多 trajectory 区分）
    run = _run_with_refs(tmp_path)
    store = LocalReportStore(tmp_path / "reports")
    idx = store.write(run.run_id, run, created_at="x")
    assert _uri_to_path(idx).read_bytes().decode("utf-8") == _page("20260629-abc123", "#1a7f37", (
        '<body>\n'
        '<h1>运行报告</h1>\n'
        '<div class="summary">\n'
        '  <div>run_id: <code>20260629-abc123</code></div>\n'
        '  <div>总状态: <span class="status">passed</span> · 墙钟 12.0s · 成本 10573 tokens</div>\n'
        '</div>\n'
        '<h2>判定明细（1 job）</h2>\n'
        '<div class="job" id="node-j0">'
        '<div class="jobhd"><span class="dot" style="background:#1a7f37"></span><code>features/wiki.feature:6</code> <b>passed</b> '
        '<a class="clip" href="#ref-0" title="1 个报告产物">📎</a>'
        '<div class="jobmeta">midscene · 墙钟 11.0s · 10573 tokens</div></div><ul class="scns">'
        '<li id="node-j0-s0"><span class="dot" style="background:#1a7f37"></span><span class="scn">features/wiki.feature:6</span> passed '
        '<span class="t">?</span>'
        '<ul class="steps">'
        '<li id="node-j0-s0-t0"><span class="dot" style="background:#1a7f37"></span><span class="stp">step[0]</span> passed <span class="t">?</span> '
        '<a class="clip" href="#ref-1" title="1 个报告产物">📎</a></li></ul></li></ul></div>\n'
        '<h2>报告产物（2）——引擎原生产物 + 每个 AI 步骤的证据</h2>\n'
        '<ul class="refs">\n'
        '<li id="ref-0"><span class="dot" style="background:#1a7f37"></span><code>features/wiki.feature:6</code> '
        '<a class="uplink" href="#node-j0" title="定位到判定明细">↑</a> <span class="eng">midscene</span> <span class="kind">[report]</span> '
        '<a href="midscene-run/report/x.html">Midscene report</a></li>\n'
        '<li id="ref-1"><span class="dot" style="background:#1a7f37"></span><code>features/wiki.feature:6 · features/wiki.feature:6 · step[0]</code> '
        '<a class="uplink" href="#node-j0-s0-t0" title="定位到判定明细">↑</a> <span class="eng">midscene</span> <span class="kind">[trajectory]</span> '
        '<a href="nova-trajectories/sess/act_0.html">trajectory</a></li>\n'
        '</ul>\n'
        '</body></html>\n'))


def test_index_html_votes_tally_shown_only_when_multi_vote(tmp_path: Path):
    # 投票 tally：assertion_votes>1 才在 index.html 显 N/N 票；==1（单次判定）隐藏（避免 1/1 噪声）。
    def _run(total: int) -> RunResult:
        return _rr("vrun", [_jr(
            "s", "midscene", status=Status.PASSED,
            scenarios=[ScenarioResult(scenario_id="s:0", status=Status.PASSED, steps=[
                StepResult(index=0, status=Status.PASSED, votes=Votes(yes=total, total=total)),
            ])],
        )], status=Status.PASSED)

    def page(tally: str) -> str:
        return _page("vrun", "#1a7f37", (
            '<body>\n'
            '<h1>运行报告</h1>\n'
            '<div class="summary">\n'
            '  <div>run_id: <code>vrun</code></div>\n'
            '  <div>总状态: <span class="status">passed</span> · 墙钟 ? · 成本 —</div>\n'
            '</div>\n'
            '<h2>判定明细（1 job）</h2>\n'
            '<div class="job" id="node-j0">'
            '<div class="jobhd"><span class="dot" style="background:#1a7f37"></span><code>s</code> <b>passed</b>'
            '<div class="jobmeta">midscene · 墙钟 ?</div></div><ul class="scns">'
            '<li id="node-j0-s0"><span class="dot" style="background:#1a7f37"></span><span class="scn">s:0</span> passed <span class="t">?</span>'
            '<ul class="steps">'
            f'<li id="node-j0-s0-t0"><span class="dot" style="background:#1a7f37"></span><span class="stp">step[0]</span> passed <span class="t">?</span>'
            f'{tally}</li></ul></li></ul></div>\n'
            f'{_NO_REFS}'
            '</body></html>\n'))

    store = LocalReportStore(tmp_path / "reports")
    # 多票：显 tally
    txt3 = _uri_to_path(store.write("vrun", _run(3), created_at="x")).read_bytes().decode("utf-8")
    # 单票：隐藏（不出现 1/1 票）
    import shutil; shutil.rmtree(tmp_path / "reports")
    txt1 = _uri_to_path(store.write("vrun", _run(1), created_at="x")).read_bytes().decode("utf-8")
    assert (txt3, txt1) == (page(' <span class="votes">3/3 票</span>'), page(""))


def test_index_html_shows_verdict_even_without_report_refs(tmp_path: Path):
    # 使用方痛点护栏：纯确定性 run（无报告产物 report_refs=[]）的 index.html 也要能看懂结果——
    # 判定明细（job/scenario/step status + 时长 + sessionId）直接渲染，不再是一张白纸。
    run = _rr(
        "det-run",
        [_jr(
            "features/anchor.feature:7", "midscene",
            status=Status.PASSED, duration_ms=3800.0, session_id="01KW9DSK",
            scenarios=[ScenarioResult(
                scenario_id="features/anchor.feature:7", status=Status.PASSED, duration_ms=3200.0,
                steps=[
                    StepResult(index=0, status=Status.PASSED, duration_ms=3200.0),
                    StepResult(index=1, status=Status.PASSED, duration_ms=0.04),
                ],
            )],
        )],
        status=Status.PASSED, duration_ms=4000.0,
    )
    store = LocalReportStore(tmp_path / "reports")
    idx = store.write(run.run_id, run)
    # 判定明细可见，sessionId 呈现（会话血缘可追）；产物区为空但有意义提示，且不含已移除的底注（「本页不解析其内容」一类内部设计语）
    assert _uri_to_path(idx).read_bytes().decode("utf-8") == _page("det-run", "#1a7f37", (
        '<body>\n'
        '<h1>运行报告</h1>\n'
        '<div class="summary">\n'
        '  <div>run_id: <code>det-run</code></div>\n'
        '  <div>总状态: <span class="status">passed</span> · 墙钟 4.0s · 成本 —</div>\n'
        '</div>\n'
        '<h2>判定明细（1 job）</h2>\n'
        '<div class="job" id="node-j0">'
        '<div class="jobhd"><span class="dot" style="background:#1a7f37"></span><code>features/anchor.feature:7</code> <b>passed</b>'
        '<div class="jobmeta">midscene · 墙钟 3.8s · 会话 <code>01KW9DSK</code></div></div><ul class="scns">'
        '<li id="node-j0-s0"><span class="dot" style="background:#1a7f37"></span><span class="scn">features/anchor.feature:7</span> passed '
        '<span class="t">3.2s</span>'
        '<ul class="steps">'
        '<li id="node-j0-s0-t0"><span class="dot" style="background:#1a7f37"></span><span class="stp">step[0]</span> passed <span class="t">3.2s</span></li>'
        '<li id="node-j0-s0-t1"><span class="dot" style="background:#1a7f37"></span><span class="stp">step[1]</span> passed <span class="t">0.0s</span></li>'
        '</ul></li></ul></div>\n'
        f'{_NO_REFS}'
        '</body></html>\n'))


def test_index_html_taints_shortcircuited_step(tmp_path: Path):
    # 连锁失败旁注（ADR 0031 决定六）：index.html 判定明细里，被 scope 内短路的 step（shortcircuited=True，
    # status=skipped）加视觉旁注"因前置 step error 被跳过"。判据读 shortcircuited 布尔（不再按 status 顺序猜）。
    run = _rr(
        "chain",
        [_jr(
            "s", "novaact", status=Status.ERROR,
            scenarios=[ScenarioResult(
                scenario_id="s:0", status=Status.ERROR,
                steps=[
                    StepResult(index=0, status=Status.ERROR, error_type="network_error"),   # 上游 error（不加旁注）
                    StepResult(index=1, status=Status.SKIPPED, shortcircuited=True),          # 被短路 → 加旁注
                ],
            )],
        )],
        status=Status.ERROR,
    )
    store = LocalReportStore(tmp_path / "reports")
    # 旁注只挂 step[1]（shortcircuited，显 skipped 态），不挂 step[0]（error 本身）
    assert _uri_to_path(store.write(run.run_id, run)).read_bytes().decode("utf-8") == _page("chain", "#9a6700", (
        '<body>\n'
        '<h1>运行报告</h1>\n'
        '<div class="summary">\n'
        '  <div>run_id: <code>chain</code></div>\n'
        '  <div>总状态: <span class="status">error</span> · 墙钟 ? · 成本 —</div>\n'
        '</div>\n'
        '<h2>判定明细（1 job）</h2>\n'
        '<div class="job" id="node-j0">'
        '<div class="jobhd"><span class="dot" style="background:#9a6700"></span><code>s</code> <b>error</b>'
        '<div class="jobmeta">novaact · 墙钟 ?</div></div><ul class="scns">'
        '<li id="node-j0-s0"><span class="dot" style="background:#9a6700"></span><span class="scn">s:0</span> error <span class="t">?</span>'
        '<ul class="steps">'
        '<li id="node-j0-s0-t0"><span class="dot" style="background:#9a6700"></span><span class="stp">step[0]</span> error <span class="t">?</span> '
        '<span class="err">network_error</span></li>'
        '<li id="node-j0-s0-t1"><span class="dot" style="background:#8c959f"></span><span class="stp">step[1]</span> skipped <span class="t">?</span> '
        '<span class="taint">⚠ 因前置 step error 被跳过（未执行）</span></li></ul></li></ul></div>\n'
        f'{_NO_REFS}'
        '</body></html>\n'))


def test_index_html_no_taint_on_plain_failed(tmp_path: Path):
    # 反向护栏（ADR 0031 决定六）：普通 failed（非短路、shortcircuited=False）不加旁注——
    # 避免误伤正常业务失败。判据迁到 shortcircuited 后，"error 后的 failed"若非短路态就不该再加旁注。
    run = _rr(
        "plain",
        [_jr(
            "s", "novaact", status=Status.ERROR,
            scenarios=[ScenarioResult(
                scenario_id="s:0", status=Status.ERROR,
                steps=[
                    StepResult(index=0, status=Status.ERROR, error_type="network_error"),
                    StepResult(index=1, status=Status.FAILED, error_type="assertion_failed"),  # 普通 failed，非短路
                ],
            )],
        )],
        status=Status.ERROR,
    )
    store = LocalReportStore(tmp_path / "reports")
    # 无 shortcircuited step → 无旁注 span，taint 只剩样式表里的定义
    assert _uri_to_path(store.write(run.run_id, run)).read_bytes().decode("utf-8") == _page("plain", "#9a6700", (
        '<body>\n'
        '<h1>运行报告</h1>\n'
        '<div class="summary">\n'
        '  <div>run_id: <code>plain</code></div>\n'
        '  <div>总状态: <span class="status">error</span> · 墙钟 ? · 成本 —</div>\n'
        '</div>\n'
        '<h2>判定明细（1 job）</h2>\n'
        '<div class="job" id="node-j0">'
        '<div class="jobhd"><span class="dot" style="background:#9a6700"></span><code>s</code> <b>error</b>'
        '<div class="jobmeta">novaact · 墙钟 ?</div></div><ul class="scns">'
        '<li id="node-j0-s0"><span class="dot" style="background:#9a6700"></span><span class="scn">s:0</span> error <span class="t">?</span>'
        '<ul class="steps">'
        '<li id="node-j0-s0-t0"><span class="dot" style="background:#9a6700"></span><span class="stp">step[0]</span> error <span class="t">?</span> '
        '<span class="err">network_error</span></li>'
        '<li id="node-j0-s0-t1"><span class="dot" style="background:#cf222e"></span><span class="stp">step[1]</span> failed <span class="t">?</span> '
        '<span class="err">assertion_failed</span></li></ul></li></ul></div>\n'
        f'{_NO_REFS}'
        '</body></html>\n'))


def test_href_relativized_for_artifact_in_run_tree(tmp_path: Path):
    # href 相对化（ADR 0027）：产物在 run 树内 → href 是相对 run_dir 的 POSIX 路径（目录可整拷、链接不断）；
    # 不拷贝产物（无 artifacts/ 目录）、不改写 ref（manifest 已不含 ref）。
    run = _run_with_refs(tmp_path)
    store = LocalReportStore(tmp_path / "reports")
    store.write(run.run_id, run)
    run_dir = tmp_path / "reports" / _RUN_ID
    assert not (run_dir / "artifacts").exists()  # 不再拷贝产物
    href = "midscene-run/report/x.html"  # 相对 run_dir
    assert _manifest(run_dir) == {
        "schema_version": 1, "run_id": _RUN_ID, "created_at": "",
        "report_index": [
            _entry("features/wiki.feature:6", "midscene", "report", href, label="Midscene report"),
            _entry("features/wiki.feature:6", "midscene", "trajectory", "nova-trajectories/sess/act_0.html",
                   scenario_id="features/wiki.feature:6", step_index=0)]}
    # href 相对链接从 run_dir 出发解析得回原文件（验证"目录可整体搬走"）
    assert (run_dir / href).read_bytes().decode("utf-8") == "<html>原生报告</html>"


def test_href_for_artifacts_outside_the_run_tree_is_the_encoded_absolute_file_uri(tmp_path: Path):
    # 产物落在 run 树外（worker 没吃到 NOVA_LOGS_DIR/MIDSCENE_RUN_DIR、落 SDK 临时目录）→ href 是 file:// 接百分号编码之后的绝对路径
    # （该条不可移植，ADR 0027「href 相对化」节）。非"所有 local href 都相对"。ref 是 worker 的写法（file:// 接原样的路径），文件名里的
    # `#` 原样留在 ref 里；href 里它被编码，浏览器不会把它之后的部分当作片段，链接解码之后仍是那个文件。
    outside = tmp_path / "elsewhere"; outside.mkdir()
    plain = outside / "x.html"; plain.write_text("out", encoding="utf-8")
    hashed = outside / "build#4 报告.html"; hashed.write_text("hashed", encoding="utf-8")
    run = _rr("outside-run", [
        _jr("s", "midscene", status=Status.PASSED,
            report_refs=(ReportRef(kind="report", ref=ResourceUri(f"file://{plain}")),
                         ReportRef(kind="report", ref=ResourceUri(f"file://{hashed}")))),
    ], status=Status.PASSED)
    store = LocalReportStore(tmp_path / "reports")
    store.write(run.run_id, run)
    hashed_href = f"{outside.as_uri()}/build%234%20%E6%8A%A5%E5%91%8A.html"
    assert _manifest(tmp_path / "reports" / "outside-run") == {
        "schema_version": 1, "run_id": "outside-run", "created_at": "",
        "report_index": [_entry("s", "midscene", "report", f"{outside.as_uri()}/x.html"),
                         _entry("s", "midscene", "report", hashed_href)]}
    assert _uri_to_path(hashed_href).read_bytes().decode("utf-8") == "hashed"


def test_href_in_the_run_tree_is_the_encoded_relative_path_of_the_raw_file_path(tmp_path: Path):
    # ref 是 worker 的写法：file:// 接原样的本机路径，不做百分号编码（ADR 0024「事件的读法」条第 8 项）。路径里的空格、汉字、`#`、`?`、
    # `%41` 都原样取回：按 URI 解析会截掉 `#` 与 `?` 之后的部分、把 `%41` 还原成 `A`，指向别的文件。href 是相对 run 目录、按 URL 规则
    # 做百分号编码的路径（ADR 0027「href 相对化」节），第一段里的 `:` 同样编码（不然浏览器会把它前面的部分当作 scheme）；把 href 解码
    # 之后从 run 目录读，得到的就是那个文件。入口页上每条引用只有这一个链接。
    from urllib.parse import unquote
    run_dir = tmp_path / "reports" / "pe"
    sub = run_dir / "nova-trajectories"; sub.mkdir(parents=True)
    src = sub / "trajectory 词条页#b?c%41.html"
    src.write_text("traj", encoding="utf-8")
    decoy = sub / "trajectory 词条页"  # 按 URI 解析截掉 `#` 之后得到的路径：放一个别的文件，指错时读到的是它
    decoy.write_text("decoy", encoding="utf-8")
    colon = run_dir / "a:b"; colon.mkdir()
    (colon / "x.html").write_text("colon", encoding="utf-8")
    run = _rr("pe", [
        _jr("s", "novaact", status=Status.PASSED,
            report_refs=(ReportRef(kind="trajectory", ref=ResourceUri(f"file://{src}")),
                         ReportRef(kind="trajectory", ref=ResourceUri(f"file://{colon / 'x.html'}")))),
    ], status=Status.PASSED)
    store = LocalReportStore(tmp_path / "reports")
    store.write(run.run_id, run)
    first, second = "nova-trajectories/trajectory%20%E8%AF%8D%E6%9D%A1%E9%A1%B5%23b%3Fc%2541.html", "a%3Ab/x.html"
    assert _manifest(run_dir) == {
        "schema_version": 1, "run_id": "pe", "created_at": "",
        "report_index": [_entry("s", "novaact", "trajectory", first), _entry("s", "novaact", "trajectory", second)]}
    assert (run_dir / unquote(first)).read_bytes().decode("utf-8") == "traj"
    assert (run_dir / unquote(second)).read_bytes().decode("utf-8") == "colon"
    assert (run_dir / "index.html").read_bytes().decode("utf-8") == _page("pe", "#1a7f37", (
        '<body>\n'
        '<h1>运行报告</h1>\n'
        '<div class="summary">\n'
        '  <div>run_id: <code>pe</code></div>\n'
        '  <div>总状态: <span class="status">passed</span> · 墙钟 ? · 成本 —</div>\n'
        '</div>\n'
        '<h2>判定明细（1 job）</h2>\n'
        '<div class="job" id="node-j0">'
        '<div class="jobhd"><span class="dot" style="background:#1a7f37"></span><code>s</code> <b>passed</b> '
        '<a class="clip" href="#ref-0" title="2 个报告产物">📎×2</a><div class="jobmeta">novaact · 墙钟 ?</div></div></div>\n'
        '<h2>报告产物（2）——引擎原生产物 + 每个 AI 步骤的证据</h2>\n'
        '<ul class="refs">\n'
        '<li id="ref-0"><span class="dot" style="background:#1a7f37"></span><code>s</code> '
        '<a class="uplink" href="#node-j0" title="定位到判定明细">↑</a> <span class="eng">novaact</span> <span class="kind">[trajectory]</span> '
        f'<a href="{first}">trajectory</a></li>\n'
        '<li id="ref-1"><span class="dot" style="background:#1a7f37"></span><code>s</code> '
        '<a class="uplink" href="#node-j0" title="定位到判定明细">↑</a> <span class="eng">novaact</span> <span class="kind">[trajectory]</span> '
        f'<a href="{second}">trajectory</a></li>\n'
        '</ul>\n'
        '</body></html>\n'))


def test_file_uri_with_remote_host_gets_no_link_and_is_shown_as_text(tmp_path: Path):
    """file://server/share/x.html：去掉 file:// 之后余下的不以 / 开头，取不回绝对路径，不当本机文件（不对当前目录解析；file://localhost/x
    同样，见 test_local_path_from_uri_takes_the_raw_path_after_file_prefix）。它当作链接会指向另一台主机，与读取（取不回、读不到）不是同
    一个东西，所以生成不了链接（ADR 0027「解析不出的 ref 不抛错」条）：manifest 里 href 为 null，入口页按文本显示这条引用、不给 `<a>`。"""
    run = _rr("unc", [
        _jr("s", "e", status=Status.PASSED,
            report_refs=(ReportRef(kind="report", ref=ResourceUri("file://server/share/x.html")),)),
    ], status=Status.PASSED)
    store = LocalReportStore(tmp_path / "reports")
    index = store.write(run.run_id, run)
    assert _manifest(tmp_path / "reports" / "unc") == {
        "schema_version": 1, "run_id": "unc", "created_at": "", "report_index": [_entry("s", "e", "report", None)]}
    assert _uri_to_path(index).read_bytes().decode("utf-8") == _page("unc", "#1a7f37", (
        '<body>\n'
        '<h1>运行报告</h1>\n'
        '<div class="summary">\n'
        '  <div>run_id: <code>unc</code></div>\n'
        '  <div>总状态: <span class="status">passed</span> · 墙钟 ? · 成本 —</div>\n'
        '</div>\n'
        '<h2>判定明细（1 job）</h2>\n'
        '<div class="job" id="node-j0">'
        '<div class="jobhd"><span class="dot" style="background:#1a7f37"></span><code>s</code> <b>passed</b> '
        '<a class="clip" href="#ref-0" title="1 个报告产物">📎</a><div class="jobmeta">e · 墙钟 ?</div></div></div>\n'
        '<h2>报告产物（1）——引擎原生产物 + 每个 AI 步骤的证据</h2>\n'
        '<ul class="refs">\n'
        '<li id="ref-0"><span class="dot" style="background:#1a7f37"></span><code>s</code> '
        '<a class="uplink" href="#node-j0" title="定位到判定明细">↑</a> <span class="eng">e</span> <span class="kind">[report]</span> '
        'report <code>file://server/share/x.html</code> <span class="note">（不是本机文件的绝对路径，没有生成链接）</span></li>\n'
        '</ul>\n'
        '</body></html>\n'))


def test_remote_ref_kept_as_ref(tmp_path: Path):
    # 未来引擎报 https:// / s3:// 外部 URL：不相对化（只 file:// 相对化，只按 scheme 分支），href 原样。
    run = _rr("r", [
        _jr("s", "future", status=Status.PASSED,
            report_refs=(ReportRef(kind="video", ref=ResourceUri("https://example.com/rec.mp4")),)),
    ], status=Status.PASSED)
    store = LocalReportStore(tmp_path / "reports")
    store.write(run.run_id, run)
    # 新 kind 零改 core；远端不相对、原样
    assert _manifest(tmp_path / "reports" / "r") == {
        "schema_version": 1, "run_id": "r", "created_at": "",
        "report_index": [_entry("s", "future", "video", "https://example.com/rec.mp4")]}


def test_href_relativized_through_symlinked_run_dir(tmp_path: Path):
    # 锚住 _relative_href 里 run_dir.resolve() 的 symlink 防御（否则 macOS /tmp↔/private/tmp
    # 或任何 symlinked 落点下，run_dir(经 symlink) 与 ref(已规范化绝对) 不一致 → relative_to 抛 ValueError →
    # 误回落绝对 href、报告失可移植性）。用真 os.symlink 构造：run_dir 经软链传入，产物 ref 用规范化绝对路径。
    real_base = tmp_path / "real"; real_base.mkdir()
    link_base = tmp_path / "link"
    os.symlink(real_base, link_base)  # link_base → real_base
    # 产物落在（经软链看到的）run_dir 树内，但 ref 用规范化绝对路径（模拟 worker 报 file://<resolved>）
    run_id = "sym-run"
    art = real_base / run_id / "midscene-run" / "report"
    art.mkdir(parents=True)
    html = art / "x.html"; html.write_text("<html>s</html>", encoding="utf-8")
    ref = ResourceUri(f"file://{html.resolve()}")  # 规范化绝对（不含软链段）
    run = _rr(run_id, [
        _jr("s", "midscene", status=Status.PASSED,
            report_refs=(ReportRef(kind="report", ref=ref),)),
    ], status=Status.PASSED)
    # store 的 root 经软链传入 → run_dir 为 link/<run_id>（含软链段），与 ref（已规范化）字面不一致
    store = LocalReportStore(link_base)
    store.write(run.run_id, run)
    # 两侧都 resolve 后才能算相对 → href 仍是树内相对路径（去掉任一 resolve 会回落绝对 file://，测试即红）
    assert _manifest(real_base / run_id) == {
        "schema_version": 1, "run_id": "sym-run", "created_at": "",
        "report_index": [_entry("s", "midscene", "report", "midscene-run/report/x.html")]}


def test_href_relativized_for_bare_path_ref(tmp_path: Path):
    # 裸路径 ref（无 scheme）原样当作本机路径相对化（ADR 0027「href 相对化」节）。两个 worker 都写 file://，但协议只核 ref 是字符串，
    # 这一支由取回路径的规则给出——显式测，避免它悄悄失效或被误删。
    run_dir = tmp_path / "reports" / "bare"
    sub = run_dir / "nova-trajectories"; sub.mkdir(parents=True)
    src = sub / "act_0.html"; src.write_text("bare", encoding="utf-8")
    ref = ResourceUri(str(src.resolve()))  # 裸绝对路径，无 file:// 前缀
    run = _rr("bare", [
        _jr("s", "novaact", status=Status.PASSED,
            report_refs=(ReportRef(kind="trajectory", ref=ref),)),
    ], status=Status.PASSED)
    store = LocalReportStore(tmp_path / "reports")
    store.write(run.run_id, run)
    # 裸本地路径也相对化
    assert _manifest(run_dir) == {
        "schema_version": 1, "run_id": "bare", "created_at": "",
        "report_index": [_entry("s", "novaact", "trajectory", "nova-trajectories/act_0.html")]}


def test_refs_that_are_not_valid_uris_still_get_a_report(tmp_path: Path):
    """协议只核 ref 是字符串，它不一定是合法的 URI（ADR 0027「解析不出的 `ref` 不抛错」条）。按 URI 解析时 `file://[` 与 `https://[` 都
    抛错（Invalid IPv6 URL），本机报告随之写不出来；现在 write() 照常写出 manifest 与 index.html。以 `file://` 开头或不带 scheme、却
    取不回本机绝对路径的（`file://[`、`file://`、相对的裸路径、空串）生成不了链接：manifest 里 href 为 null，入口页按文本显示引用原文
    （经 HTML 转义），空串写明引用为空，都不给 `<a>`。带 scheme 的原样等于 ref：`https://[` 如此，不是 worker 写法的 `file:/x`、
    `FILE:///x` 同样如此（它们不经取回的路径生成链接）。含 NUL（resolve 抛错）的按树外给编码之后的 file:// 地址。解释器解码非 UTF-8
    字节时留下的代理码元（U+DC80 到 U+DCFF，两端各取一个）在树内与树外两支都按原来的字节编码。index.html 里的 `<a href>` 经 HTML
    转义。"""
    run_dir = tmp_path / "reports" / "odd"
    outside = tmp_path / "elsewhere"
    refs = ["file://[", "https://[", "", "file://", "file:/x", "FILE:///x", "rel/<b>.html", "file:///tmp/a\x00b.html",
            f"file://{run_dir}/x\udcff.html", f"file://{outside}/y\udc80.html", 'https://example.com/"><script>']
    run = _rr("odd", [
        _jr("s", "e", status=Status.PASSED,
            report_refs=tuple(ReportRef(kind="report", ref=ResourceUri(r)) for r in refs)),
    ], status=Status.PASSED)
    index = LocalReportStore(tmp_path / "reports").write(run.run_id, run)
    outside_href = f"{outside.resolve().as_uri()}/y%80.html"
    hrefs = [None, "https://[", None, None, "file:/x", "FILE:///x", None, "file:///tmp/a%00b.html", "x%FF.html", outside_href,
             'https://example.com/"><script>']
    assert _manifest(run_dir) == {
        "schema_version": 1, "run_id": "odd", "created_at": "", "report_index": [_entry("s", "e", "report", h) for h in hrefs]}

    def row(n: int, shown: str) -> str:
        """产物列表里的第 n 行：锚点之前的部分各行相同，shown 是锚文本连同其后的部分。"""
        return (f'<li id="ref-{n}"><span class="dot" style="background:#1a7f37"></span><code>s</code> '
                '<a class="uplink" href="#node-j0" title="定位到判定明细">↑</a> <span class="eng">e</span> <span class="kind">[report]</span> '
                f'{shown}</li>\n')

    not_local = '<span class="note">（不是本机文件的绝对路径，没有生成链接）</span>'
    assert _uri_to_path(index).read_bytes().decode("utf-8") == _page("odd", "#1a7f37", (
        '<body>\n'
        '<h1>运行报告</h1>\n'
        '<div class="summary">\n'
        '  <div>run_id: <code>odd</code></div>\n'
        '  <div>总状态: <span class="status">passed</span> · 墙钟 ? · 成本 —</div>\n'
        '</div>\n'
        '<h2>判定明细（1 job）</h2>\n'
        '<div class="job" id="node-j0">'
        '<div class="jobhd"><span class="dot" style="background:#1a7f37"></span><code>s</code> <b>passed</b> '
        '<a class="clip" href="#ref-0" title="11 个报告产物">📎×11</a><div class="jobmeta">e · 墙钟 ?</div></div></div>\n'
        '<h2>报告产物（11）——引擎原生产物 + 每个 AI 步骤的证据</h2>\n'
        '<ul class="refs">\n'
        + row(0, f'report <code>file://[</code> {not_local}')
        + row(1, '<a href="https://[">report</a>')
        + row(2, 'report <span class="note">（引用为空，没有生成链接）</span>')
        + row(3, f'report <code>file://</code> {not_local}')
        + row(4, '<a href="file:/x">report</a>')
        + row(5, '<a href="FILE:///x">report</a>')
        + row(6, f'report <code>rel/&lt;b&gt;.html</code> {not_local}')
        + row(7, '<a href="file:///tmp/a%00b.html">report</a>')
        + row(8, '<a href="x%FF.html">report</a>')
        + row(9, f'<a href="{outside_href}">report</a>')
        + row(10, '<a href="https://example.com/&quot;&gt;&lt;script&gt;">report</a>')
        + '</ul>\n'
        '</body></html>\n'))


def test_out_of_tree_href_through_a_symlink_and_dot_dot_opens_the_file_that_is_read(tmp_path: Path):
    """树外的引用经目录符号链接再接 `..`（ADR 0027「href 相对化」节）：读取（`compose.read_resource` 用的 `local_path_from_uri`）由文件
    系统先跟随符号链接、再处理 `..`，读到符号链接目标的上一级里的文件；浏览器打开链接时先按字面消去 `..`。href 用 resolve() 之后的
    路径生成，不含 `..`，按 URL 的规则消去点段、解码之后打开的是同一个文件。按字面消去 `..` 得到的位置放一个别的文件：链接用原样的路径
    生成时，打开的是它。"""
    import posixpath
    from urllib.parse import unquote

    from gherkai_core.adapters.report_store.local import local_path_from_uri
    real = tmp_path / "real" / "a" / "b"; real.mkdir(parents=True)
    (tmp_path / "real" / "a" / "目标 #1.txt").write_text("right", encoding="utf-8")
    (tmp_path / "目标 #1.txt").write_text("decoy", encoding="utf-8")
    link = tmp_path / "link"; link.symlink_to(real, target_is_directory=True)
    ref = f"file://{link}/../目标 #1.txt"
    assert local_path_from_uri(ref).read_bytes().decode("utf-8") == "right"
    run = _rr("sym-out", [
        _jr("s", "e", status=Status.PASSED, report_refs=(ReportRef(kind="report", ref=ResourceUri(ref)),)),
    ], status=Status.PASSED)
    LocalReportStore(tmp_path / "reports").write(run.run_id, run)
    # file:// 接符号链接目标的上一级的绝对路径，不含 `..`，`#` 编码之后不成片段
    href = f"{(tmp_path / 'real' / 'a').as_uri()}/%E7%9B%AE%E6%A0%87%20%231.txt"
    assert _manifest(tmp_path / "reports" / "sym-out") == {
        "schema_version": 1, "run_id": "sym-out", "created_at": "", "report_index": [_entry("s", "e", "report", href)]}

    def browser_opens(link_href: str) -> Path:  # 浏览器的做法：消去点段、解码
        return Path(posixpath.normpath(unquote(urlparse(link_href).path)))

    assert browser_opens(href).read_bytes().decode("utf-8") == "right"
    assert browser_opens(href) == local_path_from_uri(ref).resolve()
    # 用原样的路径生成的链接打开的是另一个文件
    assert browser_opens(local_path_from_uri(ref).as_uri()).read_bytes().decode("utf-8") == "decoy"


def test_local_path_from_uri_takes_the_raw_path_after_file_prefix():
    """取回本机路径的规则（ADR 0024「事件的读法」条第 8 项）：只认精确小写的 `file://` 开头，去掉它、余下原样当作路径（不解百分号、
    不截 `#` 与 `?`）；没有这个开头的串原样当作路径；两种都须是绝对路径，否则不是本机文件（不对当前目录解析）。别的 scheme（以字母
    开头）与 `file://[` 一类取不回绝对路径的串都由这一条返回 None，不抛错；以 `/` 开头的串即使后面带着 scheme 的形态，也是裸的绝对路径。"""
    from gherkai_core.adapters.report_store.local import local_path_from_uri
    assert local_path_from_uri("file:///a%41#b?c") == Path("/a%41#b?c")
    assert local_path_from_uri("file:///a b/汉字.html") == Path("/a b/汉字.html")
    assert local_path_from_uri("/bare/abs#1.html") == Path("/bare/abs#1.html")
    assert local_path_from_uri("/x:y") == Path("/x:y")  # 以 / 开头，没有 scheme
    assert local_path_from_uri("/s3://b/k") == Path("/s3://b/k")
    for ref in ["file://localhost/x", "file://host/x", "file://rel", "file://", "file://[", "file:/x", "FILE:///x",
                "s3://b/k", "https://[", "https://example.com/a", "C:/x", "rel/bare.html", ""]:
        assert local_path_from_uri(ref) is None, ref


def test_empty_report_refs_still_valid_index(tmp_path: Path):
    run = _rr("empty-run", [_jr("s", "novaact", status=Status.PASSED)], status=Status.PASSED)
    store = LocalReportStore(tmp_path / "reports")
    idx = store.write(run.run_id, run)
    # 空态有效页
    assert _uri_to_path(idx).read_bytes().decode("utf-8") == _page("empty-run", "#1a7f37", (
        '<body>\n'
        '<h1>运行报告</h1>\n'
        '<div class="summary">\n'
        '  <div>run_id: <code>empty-run</code></div>\n'
        '  <div>总状态: <span class="status">passed</span> · 墙钟 ? · 成本 —</div>\n'
        '</div>\n'
        '<h2>判定明细（1 job）</h2>\n'
        '<div class="job" id="node-j0">'
        '<div class="jobhd"><span class="dot" style="background:#1a7f37"></span><code>s</code> <b>passed</b>'
        '<div class="jobmeta">novaact · 墙钟 ?</div></div></div>\n'
        f'{_NO_REFS}'
        '</body></html>\n'))
    assert _manifest(tmp_path / "reports" / "empty-run") == {
        "schema_version": 1, "run_id": "empty-run", "created_at": "", "report_index": []}


def test_index_shows_fail_fast_reason_in_neutral_note_not_error_red(tmp_path):
    """由结束写结束的 job（这里是 fail-fast 之后没有启动、记 skipped 的）没有判定明细，原因是运行态里的 job 级说明 → index 也得显；用中性
    note 色而非 err 红（ADR 0031 决定一；ADR 0027「index.html 形态」里由结束写结束的 job 一条；颜色跟 status 走，没运行不等于出错）。
    与 render_text 的口径对齐。"""
    store = LocalReportStore(tmp_path)
    reason = "fail-fast：其他 job 出错，本 job 没有启动"
    run = _rr("r-ff", [], status=Status.ABORTED, message="有 job 出错，余下的 job 不再启动（fail-fast）",
              without_detail=(("checkout", Status.SKIPPED, reason),))
    html = _uri_to_path(store.write(run.run_id, run, created_at="2026-06-29T00:00:00Z")).read_bytes().decode("utf-8")
    assert html == _page("r-ff", "#8250df", (
        '<body>\n'
        '<h1>运行报告</h1>\n'
        '<div class="summary">\n'
        '  <div>run_id: <code>r-ff</code></div>\n'
        '  <div>总状态: <span class="status">aborted</span> · 墙钟 ? · 成本 —</div>\n'
        '  <div>说明: 有 job 出错，余下的 job 不再启动（fail-fast）</div>\n'
        '</div>\n'
        '<h2>判定明细（0 job，另有 1 job 没有判定明细）</h2>\n'
        '<div class="job">'
        '<div class="jobhd"><span class="dot" style="background:#8c959f"></span><code>checkout</code> <b>skipped</b> '
        f'<span class="note">{reason}</span></div></div>\n'
        f'{_NO_REFS}'
        '</body></html>\n'))


def test_index_lists_jobs_ended_without_detail_after_the_detailed_ones_without_a_tree(tmp_path):
    """有判定明细的 job 在前（按运行定义的次序，各有一棵树、状态取运行态）；由结束写结束的 job 排在后面（这里在运行定义里 b 排在 a 之前），
    按运行定义的次序，每个一行：
    圆点按运行态的状态上色、写状态词与 job 级说明，没有树、没有锚点与 📎；标题另计没有判定明细的 job 数（ADR 0027「index.html 形态」）。"""
    detailed = _jr("a", "novaact", status=Status.PASSED, scenarios=[ScenarioResult(scenario_id="a:0", status=Status.PASSED)])
    ended = {"b": (Status.SKIPPED, "执行这个 run 的 gherkai 进程已退出，job 没有启动（已记为已结束）"),
             "c": (Status.ABORTED, "执行这个 run 的 gherkai 进程已退出，job 没有结果（已记为已结束）")}
    jobs = (Job(scope_id="b", scope_name="b", engine="novaact", scenarios=(), timeout_s=300.0), detailed.job,
            Job(scope_id="c", scope_name="c", engine="novaact", scenarios=(), timeout_s=300.0))
    meta = RunMeta(run_id="order", created_at="", jobs=jobs, deadline_at="2026-01-01T01:00:00+00:00",
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)
    # 运行态里 a 的状态与明细里的不同：页面以运行态为准
    states = {"a": JobState("a", Status.ERROR), **{sid: JobState(sid, st, message=msg) for sid, (st, msg) in ended.items()}}
    run = assemble_run_result(meta, RunState(run_id="order", status=Status.ERROR, jobs=states,
                                             message="执行这个 run 的 gherkai 进程已退出（已记为已结束）"),
                              [detailed], duration_ms=None)
    txt = _uri_to_path(LocalReportStore(tmp_path).write(run.run_id, run)).read_bytes().decode("utf-8")
    # a 的状态取运行态（error），不取明细里的 passed；只有 a 有锚点与树；b、c 各按状态上色（skipped 与 aborted）；run 级说明在摘要里
    assert txt == _page("order", "#9a6700", (
        '<body>\n'
        '<h1>运行报告</h1>\n'
        '<div class="summary">\n'
        '  <div>run_id: <code>order</code></div>\n'
        '  <div>总状态: <span class="status">error</span> · 墙钟 ? · 成本 —</div>\n'
        '  <div>说明: 执行这个 run 的 gherkai 进程已退出（已记为已结束）</div>\n'
        '</div>\n'
        '<h2>判定明细（1 job，另有 2 job 没有判定明细）</h2>\n'
        '<div class="job" id="node-j0">'
        '<div class="jobhd"><span class="dot" style="background:#9a6700"></span><code>a</code> <b>error</b>'
        '<div class="jobmeta">novaact · 墙钟 ?</div></div><ul class="scns">'
        '<li id="node-j0-s0"><span class="dot" style="background:#1a7f37"></span><span class="scn">a:0</span> passed <span class="t">?</span></li>'
        '</ul></div>\n'
        '<div class="job">'
        '<div class="jobhd"><span class="dot" style="background:#8c959f"></span><code>b</code> <b>skipped</b> '
        '<span class="note">执行这个 run 的 gherkai 进程已退出，job 没有启动（已记为已结束）</span></div></div>\n'
        '<div class="job">'
        '<div class="jobhd"><span class="dot" style="background:#8250df"></span><code>c</code> <b>aborted</b> '
        '<span class="note">执行这个 run 的 gherkai 进程已退出，job 没有结果（已记为已结束）</span></div></div>\n'
        f'{_NO_REFS}'
        '</body></html>\n'))


def test_index_notes_the_unrecorded_device_metering_only_for_a_device_job_ended_while_running(tmp_path):
    """执行中被结束写结束的设备 job（带认领时刻、没有判定明细）在它那一行写明设备占用时长没有记录、可以用 explain 查看（ADR 0051 决策 7）；
    没有启动过的设备 job 与执行中被结束的桌面 job 不写这一句。run 级合计不动：只合计有判定明细的 job，这里为 0.0 与 0。报告不读事件。"""
    from gherkai_core.model import Target

    claimed = "2026-09-10T08:06:31+00:00"
    device = Target(device="android", ui_kind="web")
    jobs = (Job(scope_id="d", scope_name="d", engine="midscene", scenarios=(), timeout_s=300.0, target=device),
            Job(scope_id="p", scope_name="p", engine="midscene", scenarios=(), timeout_s=300.0, target=device),
            Job(scope_id="w", scope_name="w", engine="novaact", scenarios=(), timeout_s=300.0))
    meta = RunMeta(run_id="metering", created_at="", jobs=jobs, deadline_at="2026-01-01T01:00:00+00:00",
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)
    states = {"d": JobState("d", Status.ABORTED, session_id="arn:d", claimed_at=claimed, message="没有结果"),
              "p": JobState("p", Status.SKIPPED, message="没有启动"),
              "w": JobState("w", Status.ABORTED, session_id="bs-1", claimed_at=claimed, message="没有结果")}
    run = assemble_run_result(meta, RunState(run_id="metering", status=Status.ABORTED, jobs=states), [], duration_ms=None)
    assert (run.device_observed_s, run.device_observed_missing) == (0.0, 0)
    txt = _uri_to_path(LocalReportStore(tmp_path).write(run.run_id, run)).read_bytes().decode("utf-8")
    # 只有 d 那一行在 job 级说明之后另写一句设备占用时长没有记录；p（没有启动过）与 w（桌面）都没有
    assert txt == _page("metering", "#8250df", (
        '<body>\n'
        '<h1>运行报告</h1>\n'
        '<div class="summary">\n'
        '  <div>run_id: <code>metering</code></div>\n'
        '  <div>总状态: <span class="status">aborted</span> · 墙钟 ? · 成本 —</div>\n'
        '</div>\n'
        '<h2>判定明细（0 job，另有 3 job 没有判定明细）</h2>\n'
        '<div class="job">'
        '<div class="jobhd"><span class="dot" style="background:#8250df"></span><code>d</code> <b>aborted</b> '
        '<span class="note">没有结果</span>'
        '<div class="jobmeta">这个 job 在执行中被结束，会话是否已停止与设备占用时长都没有记录：可以用 gherkai explain 查看它的会话，'
        '未确认停止的会话可能仍在计费，请到设备控制台核对</div></div></div>\n'
        '<div class="job">'
        '<div class="jobhd"><span class="dot" style="background:#8c959f"></span><code>p</code> <b>skipped</b> '
        '<span class="note">没有启动</span></div></div>\n'
        '<div class="job">'
        '<div class="jobhd"><span class="dot" style="background:#8250df"></span><code>w</code> <b>aborted</b> '
        '<span class="note">没有结果</span></div></div>\n'
        f'{_NO_REFS}'
        '</body></html>\n'))


def test_index_html_step_reason_follows_job_style_and_has_no_orphan_css_class(tmp_path):
    """step 原因（ADR 0042 决策三）沿用 job 行两分支：有 error_type → 同一个 err 红 span「error_type: message」；
    无分类 → note 灰。并固化「页面用到的每个 class 都在 <style> 里有定义」，防再出现孤儿类。"""
    import re
    from gherkai_core.model import ScenarioResult, StepResult
    jr = _jr("s", "novaact", status=Status.ERROR, scenarios=[ScenarioResult(scenario_id="s:1", status=Status.ERROR, steps=[
        StepResult(index=0, status=Status.FAILED, error_type="assertion_failed", message="AI 断言未过多数票（0/1）：x"),
        StepResult(index=1, status=Status.ERROR, message="只有原因没有分类"),
        StepResult(index=2, status=Status.PASSED),
    ])])
    uri = LocalReportStore(tmp_path).write("r1", _rr("r1", [jr], status=Status.ERROR))
    page = _page("r1", "#9a6700", (
        '<body>\n'
        '<h1>运行报告</h1>\n'
        '<div class="summary">\n'
        '  <div>run_id: <code>r1</code></div>\n'
        '  <div>总状态: <span class="status">error</span> · 墙钟 ? · 成本 —</div>\n'
        '</div>\n'
        '<h2>判定明细（1 job）</h2>\n'
        '<div class="job" id="node-j0">'
        '<div class="jobhd"><span class="dot" style="background:#9a6700"></span><code>s</code> <b>error</b>'
        '<div class="jobmeta">novaact · 墙钟 ?</div></div><ul class="scns">'
        '<li id="node-j0-s0"><span class="dot" style="background:#9a6700"></span><span class="scn">s:1</span> error <span class="t">?</span>'
        '<ul class="steps">'
        '<li id="node-j0-s0-t0"><span class="dot" style="background:#cf222e"></span><span class="stp">step[0]</span> failed <span class="t">?</span> '
        '<span class="err">assertion_failed: AI 断言未过多数票（0/1）：x</span></li>'
        '<li id="node-j0-s0-t1"><span class="dot" style="background:#9a6700"></span><span class="stp">step[1]</span> error <span class="t">?</span> '
        '<span class="note">只有原因没有分类</span></li>'
        '<li id="node-j0-s0-t2"><span class="dot" style="background:#1a7f37"></span><span class="stp">step[2]</span> passed <span class="t">?</span></li>'
        '</ul></li></ul></div>\n'
        f'{_NO_REFS}'
        '</body></html>\n'))
    assert _uri_to_path(uri).read_bytes().decode("utf-8") == page
    # 写出的页面与期望整页相同，页面用到的 class 是否都有定义在期望上核对
    used = set(re.findall(r'class="([a-zA-Z][\w-]*)"', page))
    style = page[page.index("<style>"):page.index("</style>")]
    defined = set(re.findall(r"\.([a-zA-Z][\w-]*)", style))  # 复合选择器（ul.scns / .jobhd b）也算定义
    assert used <= defined, f"孤儿 class：{sorted(used - defined)}"


def test_index_reason_with_error_type_but_no_message_has_no_orphan_colon(tmp_path):
    """有分类而 message 为空 → 只显分类，别拼出吊着的冒号（`error_type: `）。job 行与 step 行共用同一份原因
    渲染，故两处一起钉——当前生产的 job 级 error_type 与 message 恒成对赋值，这里钉的是渲染本身的契约。"""
    jr = _jr("s", "novaact", status=Status.ERROR, error_type="worker_crashed", scenarios=[
        ScenarioResult(scenario_id="s:1", status=Status.ERROR, steps=[
            StepResult(index=0, status=Status.ERROR, error_type="network_error"),
        ]),
    ])
    uri = LocalReportStore(tmp_path).write("r-nomsg", _rr("r-nomsg", [jr], status=Status.ERROR))
    assert _uri_to_path(uri).read_bytes().decode("utf-8") == _page("r-nomsg", "#9a6700", (
        '<body>\n'
        '<h1>运行报告</h1>\n'
        '<div class="summary">\n'
        '  <div>run_id: <code>r-nomsg</code></div>\n'
        '  <div>总状态: <span class="status">error</span> · 墙钟 ? · 成本 —</div>\n'
        '</div>\n'
        '<h2>判定明细（1 job）</h2>\n'
        '<div class="job" id="node-j0">'
        '<div class="jobhd"><span class="dot" style="background:#9a6700"></span><code>s</code> <b>error</b> '
        '<span class="err">worker_crashed</span><div class="jobmeta">novaact · 墙钟 ?</div></div><ul class="scns">'
        '<li id="node-j0-s0"><span class="dot" style="background:#9a6700"></span><span class="scn">s:1</span> error <span class="t">?</span>'
        '<ul class="steps">'
        '<li id="node-j0-s0-t0"><span class="dot" style="background:#9a6700"></span><span class="stp">step[0]</span> error <span class="t">?</span> '
        '<span class="err">network_error</span></li></ul></li></ul></div>\n'
        f'{_NO_REFS}'
        '</body></html>\n'))
