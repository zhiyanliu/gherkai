"""S3ReportStore 对拍测试（ADR 0030 决定六 / 0027 / 0029）：与 LocalReportStore 同一批行为断言，moto mock、不产生真实 AWS 费用。

对拍**后端无关的行为契约**（manifest 形态是纯派生视图、不内嵌 result、report_index 扁平投影、index.html 渲染判定明细+链接、
空态有效页）——即 test_report_store.py 里那批。物理落点断言从「文件系统路径」换成「S3 对象 get」。

**S3 专属差异在于 href 等于原始 ref（[0027]/[0029]）**：Local 把 run 树内的 file:// 产物相对化 href；S3 版
**不相对化**（`s3://` 全局可寻址、无相对必要，只按 scheme 分支且 file:// 也不由 S3 store 相对化）——href 等于
worker 报的原始 ref。不拷贝产物（无 artifacts/ 对象）。这条对照 Local 的相对化，是本文件的 S3 专属重点。

复用 test_report_store 的 _run_with_refs/_rr/_jr 造数据（同一份 fixture 真理源）。
"""
from __future__ import annotations

import sys
from pathlib import Path
from urllib.parse import urlparse

from gherkai_core.model import ScenarioResult, Status, StepResult
from tests.test_report_store import _jr, _rr, _run_with_refs

# 整份出口的共用辅助在 cli/tests（与 _doc_rules.py 同样经 sys.path 复用）
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import json_doc  # noqa: E402


def _read_s3(aws, uri: str) -> str:
    """把 write() 返回的 s3:// ResourceUri 取回对象正文（测试侧读内容用）。"""
    p = urlparse(uri)
    assert p.scheme == "s3"
    body = aws["s3"].get_object(Bucket=p.netloc, Key=p.path.lstrip("/"))["Body"].read()
    return body.decode("utf-8")


def _read_manifest(aws, run_id: str, prefix: str = ""):
    """S3 上这个 run 的 manifest 对象：按 UTF-8 严格解码，须恰是一个 JSON 值、末尾不带换行，读成按确切类型比的值。"""
    body = aws["s3"].get_object(Bucket=aws["bucket"], Key=f"{prefix}{run_id}/manifest.json")["Body"].read()
    return json_doc(body.decode("utf-8"), end="")


def _refs_manifest(tmp_path, created_at: str) -> dict:
    """`_run_with_refs(tmp_path)` 在 S3 上写出的 manifest：只有导航，不内嵌 result；report_index 是 scope 级的 report 与 step 级的
    trajectory 各一条，href 都是 worker 报的原始 file:// 引用、不相对化。"""
    run_dir = f"{tmp_path}/reports/20260629-abc123"
    return {"schema_version": 1, "run_id": "20260629-abc123", "created_at": created_at, "report_index": [
        {"scope_id": "features/wiki.feature:6", "scenario_id": None, "step_index": None, "engine": "midscene", "kind": "report",
         "href": f"file://{run_dir}/midscene-run/report/x.html", "label": "Midscene report"},
        {"scope_id": "features/wiki.feature:6", "scenario_id": "features/wiki.feature:6", "step_index": 0, "engine": "midscene",
         "kind": "trajectory", "href": f"file://{run_dir}/nova-trajectories/sess/act_0.html", "label": None}]}


def _passed_page(run_id: str, body: str) -> str:
    """状态为 passed、墙钟与成本都没有的 run 的入口页：摘要之后接 body（判定明细与报告产物两节，每行以换行结尾）。"""
    return (
        "<!doctype html>\n"
        '<html lang="zh"><head><meta charset="utf-8">\n'
        f"<title>运行报告 {run_id}</title>\n"
        "<style>\n"
        "  body { font: 14px/1.5 -apple-system, system-ui, sans-serif; margin: 2rem; color: #1f2328; }\n"
        "  h1 { font-size: 1.2rem; }\n"
        "  h2 { font-size: 1rem; margin: 1.4rem 0 .5rem; }\n"
        "  .summary { padding: .6rem .9rem; border-left: 4px solid #1a7f37; background: #f6f8fa; margin: 1rem 0; }\n"
        "  .status { font-weight: 700; color: #1a7f37; text-transform: uppercase; }\n"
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
        "<body>\n"
        "<h1>运行报告</h1>\n"
        '<div class="summary">\n'
        f"  <div>run_id: <code>{run_id}</code></div>\n"
        '  <div>总状态: <span class="status">passed</span> · 墙钟 ? · 成本 —</div>\n'
        "</div>\n"
        + body
        + "</body></html>\n"
    )


_DOT = '<span class="dot" style="background:#1a7f37"></span>'  # passed 的圆点


# ---- 写 manifest + index，返回 s3:// ResourceUri（对拍 test_writes_manifest_and_index）----
def test_writes_manifest_and_index(s3_report_store, aws, tmp_path):
    run = _run_with_refs(tmp_path)
    index = s3_report_store.write(run.run_id, run, created_at="2026-06-29T00:00:00Z")

    # 返回 s3:// ResourceUri，指向 index.html
    assert index.startswith(f"s3://{aws['bucket']}/") and index.endswith("/20260629-abc123/index.html")
    # 两个对象都真落了 S3
    listed = aws["s3"].list_objects_v2(Bucket=aws["bucket"], Prefix="20260629-abc123/")
    keys = {o["Key"] for o in listed["Contents"]}
    assert keys == {"20260629-abc123/manifest.json", "20260629-abc123/index.html"}
    # index.html 取得回、非空
    assert "<html" in _read_s3(aws, index).lower()


# ---- manifest 形态（对拍 test_manifest_shape）----
def test_manifest_shape(s3_report_store, aws, tmp_path):
    run = _run_with_refs(tmp_path)
    s3_report_store.write(run.run_id, run, created_at="2026-06-29T00:00:00Z")
    # 纯派生视图：不内嵌 result 真值副本（靠 run_id 软引用，[0027]/[0016]）；report_index 扁平投影（对拍 local，ADR 0027）
    assert _read_manifest(aws, "20260629-abc123") == _refs_manifest(tmp_path, "2026-06-29T00:00:00Z")


# ---- index.html 链接 + 判定明细（对拍 test_index_html_links_and_summary）----
def test_index_html_links_and_summary(s3_report_store, aws, tmp_path):
    run = _run_with_refs(tmp_path)
    idx = s3_report_store.write(run.run_id, run, created_at="x")
    txt = _read_s3(aws, idx)
    assert "20260629-abc123" in txt
    assert "passed" in txt.lower()
    assert "midscene" in txt
    assert "Midscene report" in txt          # label 作锚文本
    assert "[report]" in txt and "[trajectory]" in txt
    assert "判定明细" in txt
    assert "features/wiki.feature:6" in txt   # scenario_id
    assert "step[0]" in txt                   # step 级判定


# ---- 连锁失败旁注在 S3 index.html 对称（复用 local 渲染，ADR 0031 决定六）----
def test_index_html_taints_shortcircuited_step(s3_report_store, aws):
    # S3 版复用 local 的 render_index_html，taint 行为应自动对称——显式锚住，防未来 S3 分叉出独立渲染。
    run = _rr(
        "chain",
        [_jr("s", "novaact", status=Status.ERROR, scenarios=[
            ScenarioResult(scenario_id="s:0", status=Status.ERROR, steps=[
                StepResult(index=0, status=Status.ERROR, error_type="network_error"),
                StepResult(index=1, status=Status.SKIPPED, shortcircuited=True),  # 被短路 → 旁注
            ]),
        ])],
        status=Status.ERROR,
    )
    txt = _read_s3(aws, s3_report_store.write(run.run_id, run))
    assert "被跳过" in txt and "skipped" in txt


# ---- S3 专属：href 等于原始 ref、不相对化（对照 Local 的相对化，[0027]/[0029]）----
def test_s3_href_not_relativized_kept_as_ref(s3_report_store, aws, tmp_path):
    # fixture 的产物是 file:// 绝对 ref。Local 会把它相对化成 "midscene-run/report/x.html"；
    # S3 store **不相对化**——href 等于原始 ref（此处仍是绝对 file://，证明 S3 未碰 href 相对化）。
    run = _run_with_refs(tmp_path)
    s3_report_store.write(run.run_id, run)
    # href 保持绝对 file://（未被相对化）——与 Local 的相对 "midscene-run/..." 形成对照
    assert _read_manifest(aws, "20260629-abc123") == _refs_manifest(tmp_path, "")
    # 桶里只有这两个对象：没有 artifacts/ 一类拷贝过来的产物
    listed = aws["s3"].list_objects_v2(Bucket=aws["bucket"])
    assert sorted(o["Key"] for o in listed["Contents"]) == ["20260629-abc123/index.html", "20260629-abc123/manifest.json"]


def test_s3_refs_without_a_link_are_shown_as_text(s3_report_store, aws, tmp_path):
    """生成不了链接的判据与 Local 同一份（ADR 0027「解析不出的 ref 不抛错」条）：以 `file://` 开头或不带 scheme、却取不回本机绝对路径的
    ref（空串、`file://[`、相对的裸路径）href 为 null、入口页按文本显示，同一组 ref 在本机报告里为 null 的恰是这几条；s3 引用与别的带
    scheme 的引用（含不是 worker 写法的 `FILE:///x`）等于 ref。"""
    from gherkai_core.adapters.report_store.local import LocalReportStore
    from gherkai_core.model import ReportRef, ResourceUri

    refs = ["s3://b/runs/build#4?x/a.html", "", "file://[", "https://[", "file:///abs/x.html", "rel/x.html", "FILE:///x"]
    run = _rr("odd-s3", [_jr("s", "e", status=Status.PASSED,
                             report_refs=tuple(ReportRef(kind="report", ref=ResourceUri(r)) for r in refs))],
              status=Status.PASSED)
    idx = s3_report_store.write(run.run_id, run)
    manifest = {"schema_version": 1, "run_id": "odd-s3", "created_at": "", "report_index": [
        {"scope_id": "s", "scenario_id": None, "step_index": None, "engine": "e", "kind": "report", "href": href, "label": None}
        for href in ("s3://b/runs/build#4?x/a.html", None, None, "https://[", "file:///abs/x.html", None, "FILE:///x")]}
    assert _read_manifest(aws, "odd-s3") == manifest
    LocalReportStore(tmp_path).write(run.run_id, run)
    assert json_doc((tmp_path / "odd-s3" / "manifest.json").read_bytes().decode("utf-8"), end="") == manifest

    def ref(seq: int, shown: str) -> str:
        return (f'<li id="ref-{seq}">{_DOT}<code>s</code> <a class="uplink" href="#node-j0" title="定位到判定明细">↑</a> '
                f'<span class="eng">e</span> <span class="kind">[report]</span> {shown}</li>\n')

    not_a_path = '<span class="note">（不是本机文件的绝对路径，没有生成链接）</span>'
    assert _read_s3(aws, idx) == _passed_page("odd-s3", (
        "<h2>判定明细（1 job）</h2>\n"
        f'<div class="job" id="node-j0"><div class="jobhd">{_DOT}<code>s</code> <b>passed</b> <a class="clip" href="#ref-0" '
        'title="7 个报告产物">📎×7</a><div class="jobmeta">e · 墙钟 ?</div></div></div>\n'
        "<h2>报告产物（7）——引擎原生产物 + 每个 AI 步骤的证据</h2>\n"
        '<ul class="refs">\n'
        + ref(0, '<a href="s3://b/runs/build#4?x/a.html">report</a>')
        + ref(1, 'report <span class="note">（引用为空，没有生成链接）</span>')
        + ref(2, f"report <code>file://[</code> {not_a_path}")
        + ref(3, '<a href="https://[">report</a>')
        + ref(4, '<a href="file:///abs/x.html">report</a>')
        + ref(5, f"report <code>rel/x.html</code> {not_a_path}")
        + ref(6, '<a href="FILE:///x">report</a>')
        + "</ul>\n"))


# ---- 空 report_refs 仍出有效页（对拍 test_empty_report_refs_still_valid_index）----
def test_empty_report_refs_still_valid_index(s3_report_store, aws):
    run = _rr("empty-run", [_jr("s", "novaact", status=Status.PASSED)], status=Status.PASSED)
    idx = s3_report_store.write(run.run_id, run)
    assert _read_s3(aws, idx) == _passed_page("empty-run", (  # 空态有效页
        "<h2>判定明细（1 job）</h2>\n"
        f'<div class="job" id="node-j0"><div class="jobhd">{_DOT}<code>s</code> <b>passed</b><div class="jobmeta">novaact · 墙钟 ?'
        "</div></div></div>\n"
        "<h2>报告产物（0）——引擎原生产物 + 每个 AI 步骤的证据</h2>\n"
        '<p class="empty">本次 run 无报告产物（纯确定性步骤既不产引擎报告、也不产 AI 步骤证据；判定明细见上）。</p>\n'))
    assert _read_manifest(aws, "empty-run") == {"schema_version": 1, "run_id": "empty-run", "created_at": "", "report_index": []}


# ---- key 前缀隔离（S3 专属：多租户/多环境前缀不串）----
def test_prefix_lands_under_prefix(aws, tmp_path):
    from gherkai_core.adapters.report_store.s3 import S3ReportStore
    store = S3ReportStore(aws["s3"], aws["bucket"], prefix="tenantX/")
    run = _run_with_refs(tmp_path)
    idx = store.write(run.run_id, run, created_at="x")
    # 返回 URI 与实际对象都带前缀
    assert idx == f"s3://{aws['bucket']}/tenantX/20260629-abc123/index.html"
    listed = aws["s3"].list_objects_v2(Bucket=aws["bucket"], Prefix="tenantX/20260629-abc123/")
    keys = {o["Key"] for o in listed["Contents"]}
    assert keys == {"tenantX/20260629-abc123/manifest.json", "tenantX/20260629-abc123/index.html"}
    # 前缀外无泄漏
    assert aws["s3"].list_objects_v2(Bucket=aws["bucket"], Prefix="20260629-abc123/").get("KeyCount", 0) == 0
