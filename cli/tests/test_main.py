"""cli 入口 _cmd_run 接线测试：monkeypatch schedule（不起子进程、不产生 AWS 费用），

验证落盘三层产物 + --json 输出形状（单一可解析 JSON 文档，回归护栏 ADR 0016/0027）。
"""
from __future__ import annotations

import json

import pytest
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from gherkai_core.model import JobResult, JobState, Status
from gherkai_core.project import TRUNCATION_CHECK_HINT
from gherkai_core.run_status import RUN_ENDINGS, CommitOutcome
from gherkai_core.schedule import Execution
from gherkai_core.serialize import RUN_RECORD_FORMAT_VERSION
from gherkai_core.wire import WORKER_PROTOCOL_VERSION

from gherkai_cli import __main__ as m
from gherkai_cli import submission
from gherkai_runtime import compose, detached, textui

from _backend_data_versions import stub_backend_data_versions, with_interface
from _exits import cli_exit, Exit, FileOpen, opened_files, outcome, parse_output, Raised, Table, Tree
from _exits import aws_requests
from _exits import installed_as, json_doc
from _doctor_rows import FAILED_TAIL, doc as _doctor_doc, human as _doctor_human
from _inline_children import inline_children  # noqa: F401 —— 夹具：本机 submit 启动的后台推进进程在线程里执行
from _fake_worker import FAKE_MIN_GRACE_S, FAKE_MODEL_ID  # 假 worker 自报的下限 / 模型 id（autouse 夹具注的那份）

# 收集期取到的真实现：conftest 的 autouse 替身在用例运行时才装上，要让真契约校验参与的用例把它装回去
_REAL_QUERY_CAPABILITIES = compose.query_capabilities


def _resolution(engine: str, variant: str) -> compose.WorkerResolution:
    """`resolve_worker_variant` 替身给出的一个引擎的解析结果：记录里的协议版本与本命令行工具相同、能力对象是最小的一份。"""
    return compose.WorkerResolution(engine=engine, variant=variant, revision_arn=f"arn:{engine}:7", digest="sha256:0",
                                    worker_protocol_version=WORKER_PROTOCOL_VERSION,
                                    capabilities={"engine": engine, "targets": [{"device": "desktop", "ui_kinds": ["web"]}]},
                                    pushed_at="2026-09-08T00:00:00+00:00")


def _execution(run_meta, results, stopped_by=None) -> Execution:
    """假 schedule 交回的执行事实：判出结果的 job、余下的 job 不再启动的来源（没有为 None）；墙钟时长取 0。"""
    return Execution(run_meta=run_meta, results=tuple(results), stopped_by=stopped_by, duration_ms=0.0)


def _fake_schedule_factory():
    """造一个不起 worker 的假 schedule：发事件给 sink（进度）+ on_event（persistence 刷 RUNNING）+ 每 job
    fire on_job_complete（验证实时落库路径）+ 交回执行事实。"""
    from gherkai_core.model import ScopeStarted

    def fake_schedule(run_meta, engines, sink, opts=None, on_job_complete=None, on_event=None):
        results = []
        for j in run_meta.jobs:
            ev = ScopeStarted(scope_id=j.scope_id)
            sink(j, ev)                    # 进度 [event] 路由（连同所属的 job 交出，ports.Sink）
            if on_event is not None:
                on_event(j, ev)            # 旁路观察者：persistence 刷 RUNNING（sink_lock 外，ADR 0030）
            jr = JobResult(job=j, status=Status.PASSED)
            results.append(jr)
            if on_job_complete is not None:
                on_job_complete(jr)        # job 完成即回调：persistence 实时落 ResultStore + RunStore
        return _execution(run_meta, results)
    return fake_schedule


def _write_feature(tmp_path: Path) -> Path:
    feat = tmp_path / "demo.feature"
    feat.write_text(
        "Feature: demo\n  Scenario: s\n    When \"做点啥\"\n", encoding="utf-8"
    )
    return feat


@pytest.fixture
def advanced(monkeypatch) -> list:
    """本机 submit 的用例配合 `inline_children` 使用：后台推进进程照常建 run、回报，推进本身换成记录调用的函数（不起 worker），
    依次记下它收到的运行定义。run 因此停在 pending、带后台执行标记，与刚提交还没有推进的 run 相同。"""
    calls: list = []
    monkeypatch.setattr(detached, "advance_local_run", lambda advancer, meta, **kw: calls.append(meta))
    return calls


def _submitted_run_dir(reports: Path) -> Path:
    """本机 submit 之后报告目录里唯一的 run 目录。"""
    [run_dir] = [d for d in reports.iterdir() if d.is_dir()]
    return run_dir


def test_json_output_is_single_parseable_document(tmp_path, monkeypatch, capsys):
    # --json + 默认归集：stdout 必须是**单个** JSON 文档（不得吐两个对象，回归护栏）。
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    feat = _write_feature(tmp_path)
    report_dir = tmp_path / "reports"

    rc = m.main(["run", str(feat), "--json", "--report-dir", str(report_dir)])
    assert rc == 0

    captured = capsys.readouterr()
    out, err = captured.out, captured.err
    doc = json.loads(out)  # 整段必须是单一合法 JSON（两个对象拼接、或进度污染都会在此抛错）
    assert doc["status"] == "passed"
    # 产物落点折进同一文档的 artifacts（不再二次 print）
    assert "artifacts" in doc
    assert doc["artifacts"]["run_meta"].endswith("run_meta.json")
    assert "run.json" not in out  # 不再引用三层重构后不存在的 run.json
    # stdout/stderr 切分（业界惯例）：进度/落点提示全在 stderr，stdout 只放纯 JSON 数据
    assert "plan:" not in out and "plan:" in err      # plan 进度 → stderr
    assert "run_id=" not in out and "run_id=" in err  # run_id 提示 → stderr
    assert "报告:" not in out and "报告:" in err  # 落点提示 → stderr


def test_text_mode_summary_on_stdout_progress_on_stderr(tmp_path, monkeypatch, capsys):
    # 非 --json（人看模式）：核心产出是文本汇总 → stdout；进度/落点 → stderr。
    # 这样 `gherkai run … > summary.txt` 拿到纯净汇总，进度照样在终端可见。
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    feat = _write_feature(tmp_path)
    rc = m.main(["run", str(feat), "--report-dir", str(tmp_path / "reports")])
    assert rc == 0
    captured = capsys.readouterr()
    out, err = captured.out, captured.err
    # 主输出（文本汇总）在 stdout
    assert "运行结果" in out and "总状态" in out
    # 进度/event/落点提示在 stderr，不污染 stdout。event 行前缀 `[core <scope>:event]`，与 worker 透传行
    # `[worker <scope>:err]` 同骨架 `[producer scope:kind]`（并发批量运行期间区分来源、scope 同列可竖扫）。
    assert "plan:" in err and ":event]" in err and "报告:" in err
    assert "plan:" not in out and ":event]" not in out


def test_progress_lines_are_prefixed_by_the_job_handed_over_with_the_event(tmp_path, monkeypatch, capsys):
    """前台进度行的前缀取调度连同事件交来的 job，不读事件体（ADR 0030 决定一「回调的形态」小节）：worker 执行前被拒时 scopeId 兜底写的
    unknown、scenario 不在计划里的 scenario_started，都显示在所属 job 名下，不出现 `[core unknown` 或 `[core ?`。"""
    from gherkai_core.model import ScenarioStarted, ScopeDone

    stray = (ScopeDone(scope_id="unknown"), ScenarioStarted(scenario_id="不在计划里"))
    scopes: list[str] = []

    def fake_schedule(run_meta, engines, sink, opts=None, on_job_complete=None, on_event=None):
        results = []
        for j in run_meta.jobs:
            scopes.append(j.scope_id)
            for ev in stray:
                sink(j, ev)
            jr = JobResult(job=j, status=Status.PASSED)
            results.append(jr)
            if on_job_complete is not None:
                on_job_complete(jr)
        return _execution(run_meta, results)

    monkeypatch.setattr(m, "schedule", fake_schedule)
    rc = m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(tmp_path / "reports")])
    assert rc == 0
    err = capsys.readouterr().err
    [scope_id] = scopes
    assert [line for line in err.splitlines() if line.startswith("[core ")] == [
        f"[core {scope_id}:event] scope_done", f"[core {scope_id}:event] scenario_started scenario_id=不在计划里"]
    assert "[core unknown" not in err and "[core ?" not in err


def test_run_writes_three_layer_artifacts(tmp_path, monkeypatch, capsys):
    # 默认归集落三层产物：RunStore(run_meta+run_state) + ResultStore(jobs/) + ReportStore(index/manifest)。
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    feat = _write_feature(tmp_path)
    report_dir = tmp_path / "reports"

    rc = m.main(["run", str(feat), "--json", "--report-dir", str(report_dir)])
    assert rc == 0

    run_dirs = list(report_dir.iterdir())
    assert len(run_dirs) == 1
    run_dir = run_dirs[0]
    assert (run_dir / "run_meta.json").exists()
    assert (run_dir / "run_state.json").exists()
    assert (run_dir / "manifest.json").exists()
    assert (run_dir / "index.html").exists()
    assert (run_dir / "jobs").is_dir()
    # 判定明细一份一个文件，文件名就是运行态里这个 job 点名的标识
    [job_state] = json.loads((run_dir / "run_state.json").read_text(encoding="utf-8"))["jobs"]
    assert [p.name for p in (run_dir / "jobs").glob("*.json")] == [f"{job_state['result_id']}.json"]
    # 三层重构后不存在单一 run.json
    assert not (run_dir / "run.json").exists()


def test_no_report_skips_artifacts(tmp_path, monkeypatch, capsys):
    # --no-report：不落盘、--json 仍是单一文档（无 artifacts 键）。
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    feat = _write_feature(tmp_path)
    report_dir = tmp_path / "reports"

    rc = m.main(["run", str(feat), "--json", "--no-report", "--report-dir", str(report_dir)])
    assert rc == 0
    out = capsys.readouterr().out
    doc = json.loads(out)
    assert "artifacts" not in doc
    assert not report_dir.exists()  # --no-report 不创建落点


def test_assertion_votes_outside_one_to_five_rejected(tmp_path, monkeypatch, capsys):
    # --assertion-votes 取 1 到 5（ADR 0014「现状与未决」），两侧越界是同一处检查、在入口以退出码 2 拒绝。小于 1 时 worker 执行
    # 0 次 AI 断言——0 → 全判失败（假阴性）；负数 → 0>负/2=True 全绿但零 AI 调用（假阳性，最危险）。大于 5 时说明给出改法。
    called = {"n": 0}
    def spy_schedule(*a, **k):
        called["n"] += 1
        return _fake_schedule_factory()(*a, **k)
    monkeypatch.setattr(m, "schedule", spy_schedule)
    feat = _write_feature(tmp_path)
    for bad, why in (("0", "不被执行"), ("-1", "不被执行"), ("6", "改写这条断言的措辞或改成确定性 step"), ("100", "分多次执行")):
        rc = m.main(["run", str(feat), "--assertion-votes", bad, "--no-report"])
        assert rc == 2, f"--assertion-votes {bad} 应退出码 2"
        err = capsys.readouterr().err
        assert f"--assertion-votes 须为 1 到 5 之间的整数（收到 {bad}）" in err and why in err
    assert called["n"] == 0  # schedule 从未被调用——坏值在入口就被拦，没白起 worker
    for bad in ("0", "6"):  # plan 与 submit 走同一处检查
        assert m.main(["plan", str(feat), "--assertion-votes", bad]) == 2
        assert "须为 1 到 5 之间的整数" in capsys.readouterr().err
        assert m.main(["submit", str(feat), "--assertion-votes", bad, "--report-dir", str(tmp_path / "r")]) == 2
        assert "须为 1 到 5 之间的整数" in capsys.readouterr().err
    assert not (tmp_path / "r").exists()


@pytest.mark.parametrize("votes", ["1", "5"])
def test_assertion_votes_at_both_ends_of_the_range_pass(tmp_path, monkeypatch, capsys, votes):
    feat = _write_feature(tmp_path)
    assert m.main(["plan", str(feat), "--json", "--assertion-votes", votes]) == 0
    assert json.loads(capsys.readouterr().out)["jobs"][0]["assertion_votes"] == int(votes)
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    assert m.main(["run", str(feat), "--assertion-votes", votes, "--no-report"]) == 0


def test_assertion_votes_help_states_the_range(capsys):
    """三个命令的 --help 都写出取值范围。"""
    for cmd in ("run", "plan", "submit"):
        with pytest.raises(SystemExit):
            m.main([cmd, "--help"])
        out = re.sub(r"\s+", "", capsys.readouterr().out)  # argparse 按终端宽度折行，中文长串也可能在字间折开
        assert "取1到5之间的整数" in out, cmd


def _write_feature_with_jobs(tmp_path: Path, n: int) -> Path:
    """一条未标 scope 的 Outline，展开成 n 个 scenario、各自一个 job。"""
    feat = tmp_path / "many.feature"
    rows = "".join(f"      | {i} |\n" for i in range(n))
    feat.write_text(f"Feature: F\n  Scenario Outline: o <n>\n    When \"做 <n>\"\n    Examples:\n      | n |\n{rows}",
                    encoding="utf-8")
    return feat


def _size_cap_line(err: str) -> str:
    [line] = [ln for ln in err.splitlines() if "超过了一个 run 的上限" in ln]
    return line


def test_run_size_cap_rejects_plan_run_and_local_submit_with_one_sentence(tmp_path, monkeypatch, capsys):
    """一个 run 至多 500 个 job（ADR 0025「一个 run 的规模上限」）：plan、run、本机 submit 以同一句说明、退出码 2 结束，没有开始执行——
    schedule 一次没调、后台推进进程没有启动、报告目录没有建。500 个 job 照常通过。"""
    import subprocess

    assert m.main(["plan", str(_write_feature_with_jobs(tmp_path, 500))]) == 0
    capsys.readouterr()
    called = {"n": 0}
    monkeypatch.setattr(m, "schedule", lambda *a, **k: called.__setitem__("n", called["n"] + 1))
    forked = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: forked.append(cmd))
    feat = _write_feature_with_jobs(tmp_path, 501)
    reports = tmp_path / "reports"
    lines = []
    for argv in (["plan", str(feat)],
                 ["run", str(feat), "--report-dir", str(reports)],
                 ["submit", str(feat), "--report-dir", str(reports)]):
        assert m.main(argv) == 2, argv[0]
        lines.append(_size_cap_line(capsys.readouterr().err))
    assert len(set(lines)) == 1 and "501 个 job" in lines[0] and "500" in lines[0]
    # 前缀不预设原因：job 太多不是配置矛盾，run 与 submit 下也不说「plan 失败」
    assert lines[0].startswith("用例预检未通过，拒绝运行：这个 run 有 501 个 job")
    assert "配置矛盾" not in lines[0] and "plan 失败" not in lines[0]
    assert called["n"] == 0 and forked == [] and not reports.exists()


def test_feature_path_that_is_not_valid_utf8_exits_2(tmp_path, monkeypatch, capsys):
    """Linux 上文件名含非 UTF-8 字节时，命令行参数按 surrogateescape 解码，uri 里带孤立代理字符：plan、run、submit 以退出码 2
    结束并说明改名，不以回溯结束。这台机器的文件系统未必接受这样的文件名，所以由 load_feature 直接给出这样的 uri。"""
    from gherkai_core.scope import FeatureSource

    feat = _write_feature(tmp_path)
    text = feat.read_text(encoding="utf-8")
    monkeypatch.setattr(compose, "load_feature", lambda path: FeatureSource(uri="caf\udce9.feature", text=text))
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("不应开始执行"))
    for argv in (["plan", str(feat)], ["run", str(feat), "--no-report"],
                 ["submit", str(feat), "--report-dir", str(tmp_path / "r")]):
        assert m.main(argv) == 2, argv[0]
        err = capsys.readouterr().err
        assert "用例预检未通过，拒绝运行：" in err and "不是有效的 UTF-8 文本" in err, argv[0]
    assert not (tmp_path / "r").exists()


def test_run_rejects_max_concurrency_below_one(tmp_path, monkeypatch, capsys):
    # --max-concurrency < 1 在入口被拒（退出码 2）：<=0 会让 plan_next 永不提议起 job → run 卡死在 pending
    # （比「慢一点」严重得多）。**零副作用**：schedule 一次没调、落点目录都没建（拒在读 feature/落库之前）。
    called = {"n": 0}
    monkeypatch.setattr(m, "schedule", lambda *a, **k: called.__setitem__("n", called["n"] + 1))
    feat = _write_feature(tmp_path)
    report_dir = tmp_path / "reports"
    for bad in ("0", "-1"):
        rc = m.main(["run", str(feat), "--max-concurrency", bad, "--report-dir", str(report_dir)])
        assert rc == 2, f"--max-concurrency {bad} 应退出码 2"
        assert "--max-concurrency" in capsys.readouterr().err
    assert called["n"] == 0          # schedule 从未被调用
    assert not report_dir.exists()   # 落库也没发生（persistence.begin 都没走到）


def test_submit_rejects_max_concurrency_below_one(tmp_path, monkeypatch, capsys):
    # 同上，submit 侧（坏值会随 definition 到达推进器 → 三路推进器全空转）。零副作用即没启动后台推进进程、
    # 没写 run 目录（对齐 test_tunnel_cli 的「隧道一次都没起」断言风格：早拒才真零副作用）。
    import subprocess

    forked = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: forked.append(cmd))
    feat = _write_feature(tmp_path)
    report_dir = tmp_path / "reports"
    for bad in ("0", "-1"):
        rc = m.main(["submit", str(feat), "--max-concurrency", bad, "--report-dir", str(report_dir)])
        assert rc == 2, f"--max-concurrency {bad} 应退出码 2"
        assert "--max-concurrency" in capsys.readouterr().err
    assert forked == []              # 后台推进进程一次也没有启动
    assert not report_dir.exists()   # definition 也没落库


# ---- 用例预检（plan）：纯本地、不连 AWS、零费用 ----

def test_plan_text_shows_scope_grouping(tmp_path, capsys):
    # plan 子命令：读 feature → 渲染 scope/job 分组，不起 worker（无需 monkeypatch schedule）。
    feat = tmp_path / "demo.feature"
    feat.write_text(
        "@scope:s @engine:midscene\nFeature: F\n  Scenario: a\n    When \"做事\"\n    Then \"对吗\"\n",
        encoding="utf-8",
    )
    rc = m.main(["plan", str(feat)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "plan（用例预检，未执行）" in out
    assert "1 job(scope)" in out
    assert "engine=midscene" in out          # @engine tag 生效
    assert "Then" in out and "对吗" in out    # step 预览


# ---- 测试目标与按目标的 timeout（ADR 0048 决策 4、5；0034「job timeout」节）----

def test_plan_shows_target_and_device_session_count(tmp_path, capsys):
    feat = _write_feature(tmp_path)
    assert m.main(["plan", str(feat)]) == 0
    out = capsys.readouterr().out
    assert "target=desktop/web" in out and "远程访问会话 0" in out
    assert m.main(["plan", str(feat), "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["device_session_count"] == 0
    assert doc["jobs"][0]["target"] == {"device": "desktop", "ui_kind": "web"} and doc["jobs"][0]["device_request"] is None  # 键集固定
    assert doc["jobs"][0]["timeout_s"] == 300.0  # 不给 --default-job-timeout（哨兵「未指定」）：plan 层按目标补桌面缺省 300


def test_default_job_timeout_sentinel_explicit_and_non_finite(tmp_path, capsys):
    feat = _write_feature(tmp_path)
    assert m.main(["plan", str(feat), "--json", "--default-job-timeout", "0"]) == 0
    assert json.loads(capsys.readouterr().out)["jobs"][0]["timeout_s"] == 7200.0  # 显式非正：取产品上限（不再有「不超时」）
    assert m.main(["plan", str(feat), "--json", "--default-job-timeout", "7201"]) == 2  # 有效预算超过上限：计划阶段拒绝
    assert "超过了上限 7200 秒" in capsys.readouterr().err
    assert m.main(["plan", str(feat), "--json", "--default-job-timeout", "120"]) == 0
    assert json.loads(capsys.readouterr().out)["jobs"][0]["timeout_s"] == 120.0  # 显式 120 与内建缺省可区分
    for bad in ("nan", "inf", "1e400", "abc"):  # 归一化只接受有限数（nan / inf 会让超时保护静默失效）
        with pytest.raises(SystemExit) as ei:
            m.main(["plan", str(feat), "--default-job-timeout", bad])
        assert ei.value.code == 2
        assert "--default-job-timeout" in capsys.readouterr().err


def test_plan_config_receives_sentinel_explicit_value_and_device_defaults(tmp_path, monkeypatch):
    """CLI 组装的 PlanConfig：不给 --default-job-timeout 传「未指定」哨兵 None（与显式 300 可区分）；设备缺省与下限按内建获取预算算出
    （600 加 900 / 600 加 180）；桌面缺省 300。"""
    box = {}
    real_plan = m.plan

    def spy(features, cfg, **kw):
        box["cfg"] = cfg
        return real_plan(features, cfg, **kw)

    monkeypatch.setattr(m, "plan", spy)
    feat = _write_feature(tmp_path)
    assert m.main(["plan", str(feat)]) == 0
    cfg = box["cfg"]
    assert cfg.default_job_timeout_s is None
    assert (cfg.default_desktop_job_timeout_s, cfg.default_device_job_timeout_s, cfg.min_device_job_timeout_s) == (300.0, 1500.0, 780.0)
    assert m.main(["plan", str(feat), "--default-job-timeout", "300"]) == 0
    assert box["cfg"].default_job_timeout_s == 300.0


@pytest.mark.parametrize("cmd", ["run", "submit"])
def test_run_and_submit_reject_non_finite_default_job_timeout(tmp_path, cmd, capsys):
    """三处 --default-job-timeout 各自声明：run 与 submit 对 nan / inf 同样以退出码 2 结束（argparse 层）。"""
    feat = _write_feature(tmp_path)
    for bad in ("nan", "inf"):
        with pytest.raises(SystemExit) as ei:
            m.main([cmd, str(feat), "--default-job-timeout", bad])
        assert ei.value.code == 2 and "--default-job-timeout" in capsys.readouterr().err


def test_plan_shows_device_target_and_session_count_when_engine_supports_it(tmp_path, monkeypatch, capsys):
    """ADR 0048 决策 5：引擎自述支持 Android 时，plan 显示 target=android/web、远程访问会话数 1，--json 里 device_session_count 为 1、
    job 带 target、timeout_s 取设备缺省 1500。"""
    feat = tmp_path / "dev.feature"
    feat.write_text("@device:android\nFeature: F\n  Scenario: a\n    When \"做事\"\n", encoding="utf-8")

    def caps_with_android(engine, *, cli_version, steps_dir=None, timeout_s=60.0):
        return {"schema_version": 2, "engine": engine, "min_grace_s": 150.0, "deterministic_steps": [], "model_id": "m",
                "targets": [{"device": "desktop", "ui_kinds": ["web"]}, {"device": "android", "ui_kinds": ["web", "app"], "max_session_s": 8000.0}]}

    def no_match(engine, *a, **k):
        raise compose.WorkerUnavailableError(engine, "查询超时")  # 取不到：标注降级，plan 本体照出

    monkeypatch.setattr(compose, "query_capabilities", caps_with_android)
    monkeypatch.setattr(compose, "match_deterministic", no_match)
    assert m.main(["plan", str(feat)]) == 0
    out = capsys.readouterr().out
    assert "target=android/web" in out and "远程访问会话 1" in out
    assert m.main(["plan", str(feat), "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["device_session_count"] == 1
    assert doc["jobs"][0]["target"] == {"device": "android", "ui_kind": "web"} and doc["jobs"][0]["timeout_s"] == 1500.0


def test_validate_definition_rejects_plan_form_device_job_before_writing():
    """写 definition 之前的结构校验（ADR 0048 决策 3 第一处）：组合根尚未填入设备请求的设备 job 以退出码 2 被拒；桌面 job 放行。"""
    from gherkai_core.model import Job, Scenario, Step, Target

    scs = (Scenario(id="f:1", name="n", steps=(Step(0, "When", "x"),)),)
    device = Job(scope_id="d", scope_name="d", engine="midscene", scenarios=scs, timeout_s=1500.0, target=Target(device="android", ui_kind="web"))
    desktop = Job(scope_id="w", scope_name="w", engine="midscene", scenarios=scs, timeout_s=300.0)
    assert submission.validate_definition([desktop]) is None
    assert submission.validate_definition([desktop, device]) == 2


def test_plan_json_app_entry_is_exactly_alias_and_app_id():
    """plan 形态的应用条目只有别名与包名两键（位置三项由组合根在提交时填入，ADR 0048 决策 3）。"""
    from gherkai_core.model import AppRef, Job, Scenario, Step, Target

    scs = (Scenario(id="f:1", name="n", steps=(Step(0, "When", "x"),)),)
    job = Job(scope_id="d", scope_name="d", engine="midscene", scenarios=scs, timeout_s=1500.0,
              target=Target(device="android", ui_kind="app", app=AppRef(alias="shop", app_id="com.example.shop")))
    doc = m.render.plan_to_dict([job], "midscene", None)
    assert doc["jobs"][0]["target"] == {"device": "android", "ui_kind": "app", "app": {"alias": "shop", "app_id": "com.example.shop"}}


def test_cloud_submit_rejects_device_job_in_shared_prestep_before_touching_cloud(tmp_path, monkeypatch, capsys):
    """设备选择接在 run / submit 的共享前置里（ADR 0053 决策 4）：没有任何来源指定设备的设备 job 在这里以退出码 2 被拒、消息是产品语言，
    之后的云端解析一步都不走（删掉接线这条用例会撞到被禁的云端调用）。本机 run 的同一拒绝见
    test_project_config 的 test_unspecified_device_plan_warns_but_run_and_submit_exit_2_before_any_cloud_call。"""
    feat = tmp_path / "dev.feature"
    feat.write_text("@device:android\nFeature: F\n  Scenario: a\n    When \"做事\"\n", encoding="utf-8")

    def forbidden(*a, **k):
        raise AssertionError("设备 job 应在写前校验被拒，不该走到云端解析")

    monkeypatch.setattr(compose, "resolve_cloud_target", forbidden)
    monkeypatch.setattr(m, "_cloud_data_versions_gate", forbidden)
    assert m.main(["submit", str(feat), "--backend", "cloud", "--prefix", "p-"]) == 2
    err = capsys.readouterr().err
    assert "没有指定用哪台设备" in err and "[devices.android]" in err and "--android-device-arn" in err
    assert "当且仅当" not in err and "设备请求" not in err


def test_device_target_rejected_by_plan_and_preflight_when_engine_lacks_target(tmp_path, monkeypatch, capsys):
    """ADR 0048 决策 4：假 worker 自述只有桌面网页，标了 @device:android 的 scope 在 plan 与 run 的执行前预检都以退出码 2 结束、消息给出改法；
    不建立任何会话（run 不该走到 schedule）。"""
    feat = tmp_path / "dev.feature"
    feat.write_text("@device:android\nFeature: F\n  Scenario: a\n    When \"做事\"\n", encoding="utf-8")
    assert m.main(["plan", str(feat)]) == 2
    err = capsys.readouterr().err
    assert "不支持这个目标" in err and "Android 网页" in err and "@engine:" in err and "--default-engine" in err
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    assert m.main(["run", str(feat), "--no-report"]) == 2
    assert "不支持这个目标" in capsys.readouterr().err


def test_plan_target_check_degrades_when_capabilities_unavailable(tmp_path, monkeypatch, capsys):
    """能力自述取不到（引擎没装、查询失败）时 plan 只警告、不判定（ADR 0048 决策 4），最终由执行前预检拒绝。"""
    feat = tmp_path / "dev.feature"
    feat.write_text("@device:android\nFeature: F\n  Scenario: a\n    When \"做事\"\n", encoding="utf-8")

    def unavailable(engine, *, cli_version, steps_dir=None, timeout_s=60.0):
        raise compose.WorkerUnavailableError(engine, "自述超时")

    def no_match(engine, *a, **k):
        raise compose.WorkerUnavailableError(engine, "查询超时")

    monkeypatch.setattr(compose, "query_capabilities", unavailable)
    monkeypatch.setattr(compose, "match_deterministic", no_match)
    assert m.main(["plan", str(feat)]) == 0
    err = capsys.readouterr().err
    assert "目标核对降级" in err and "不支持这个目标" not in err


def _fake_old_worker(tmp_path: Path, monkeypatch, *, engine: str, schema_version: int) -> Path:
    """真起子进程的假 worker（经定位链第一级的 env 覆写）：能力自述报给定的协议版本、不带 targets（1.4 的形态），
    匹配查询逐条答作走 AI 并以 0 退出（1.4 的 Midscene worker 对对象条目的实际行为）。返回记录每次所收 flag 的日志文件。"""
    import shlex
    import sys

    log = tmp_path / "worker-calls.log"
    script = tmp_path / "old_worker.py"
    script.write_text(
        "import json, sys\n"
        "log, flag = sys.argv[1], sys.argv[2]\n"
        "open(log, 'a', encoding='utf-8').write(flag + '\\n')\n"
        "if flag == '--capabilities':\n"
        f"    print(json.dumps({{'schema_version': {schema_version}, 'engine': '{engine}', 'min_grace_s': 31,"
        " 'deterministic_steps': [], 'model_id': 'm'}))\n"
        "elif flag == '--match-steps':\n"
        "    print(json.dumps([None for _ in json.load(sys.stdin)]))\n",
        encoding="utf-8")
    monkeypatch.setenv(f"GHERKAI_WORKER_{engine.upper()}_CMD",
                       f"{shlex.quote(sys.executable)} {shlex.quote(str(script))} {shlex.quote(str(log))}")
    monkeypatch.delenv(f"GHERKAI_WORKER_{engine.upper()}_CWD", raising=False)
    monkeypatch.setattr(compose, "query_capabilities", _REAL_QUERY_CAPABILITIES)  # 真契约校验参与
    return log


def test_plan_checks_protocol_version_before_match_query(tmp_path, monkeypatch, capsys):
    """ADR 0036 决策 4「匹配查询的前置」：新命令行工具配协议版本为 1 的旧 Midscene worker，plan 先取能力自述、核到协议版本不同即以
    退出码 2 结束并原样输出协议版本不同那一句（不加「自述失败」之类的前缀，与 run 等命令同一句），不发匹配查询（旧 worker 对匹配
    查询的回答形状完全合法，先发就会被当作全部走 AI）。"""
    feat = tmp_path / "t.feature"
    feat.write_text('@engine:midscene\nFeature: t\n  Scenario: s\n    Given "https://example.com/"\n', encoding="utf-8")
    log = _fake_old_worker(tmp_path, monkeypatch, engine="midscene", schema_version=1)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")
    assert m.main(["plan", str(feat)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    import os
    import shlex

    cmd = " ".join(shlex.split(os.environ["GHERKAI_WORKER_MIDSCENE_CMD"]))
    assert captured.err == (f"引擎 midscene 的 worker（{cmd}）报出的 worker 协议版本是 1，本机 gherkai 1.5.0 是 "
                            f"{compose.WORKER_PROTOCOL_VERSION}，没有用它执行。数据版本相同的两方才能一起使用。\n")
    assert log.read_text(encoding="utf-8").split() == ["--capabilities"]  # 匹配查询没有发出


@pytest.mark.parametrize("schema_part", ["", "'schema_version': None, ", "'schema_version': '2', "])
def test_plan_exits_2_without_match_query_when_protocol_version_unreadable(tmp_path, monkeypatch, capsys, schema_part):
    """自述里的 schema_version 缺席或不是整数：读不出协议版本，是自述不合约定、不是取不到 worker——plan 不降级，以退出码 2 结束、不发
    匹配查询，说明是「读不出它的 worker 协议版本」那一句，不加固定话（ADR 0036 决策 4，0048 决策 4 的降级只对取不到）。"""
    import shlex
    import sys

    feat = tmp_path / "t.feature"
    feat.write_text('@engine:midscene\nFeature: t\n  Scenario: s\n    Given "https://example.com/"\n', encoding="utf-8")
    log = tmp_path / "calls.log"
    script = tmp_path / "w.py"
    script.write_text("import json, sys\nopen(sys.argv[1], 'a').write(sys.argv[2] + '\\n')\n"
                      "print(json.dumps({" + schema_part + "'engine': 'midscene', 'targets': [{'device': 'desktop', 'ui_kinds': ['web']}],"
                      " 'min_grace_s': 31, 'deterministic_steps': [], 'model_id': 'm'}))\n", encoding="utf-8")
    monkeypatch.setenv("GHERKAI_WORKER_MIDSCENE_CMD", f"{shlex.quote(sys.executable)} {shlex.quote(str(script))} {shlex.quote(str(log))}")
    monkeypatch.setattr(compose, "query_capabilities", _REAL_QUERY_CAPABILITIES)
    got = cli_exit(capsys, ["plan", str(feat)])
    why = "缺席" if not schema_part else "不是整数"
    sentence = f"引擎 midscene 的 worker 的能力自述里的 schema_version {why}，读不出它的 worker 协议版本。没有用它执行。"
    assert (got, log.read_text(encoding="utf-8").split("\n")) == (Exit(2, "", f"{sentence}\n"), ["--capabilities", ""])


@pytest.mark.parametrize("answer, timeout, sentence", [
    ({"model_id": ""}, None, "引擎 novaact 的 worker 的能力自述不合 worker 协议版本 2 的约定：model_id（所用的模型）不是非空字符串。没有用它执行。"),
    ({"engine": "midscene"}, None,
     "要问的是引擎 novaact 的 worker，回答的却自称 'midscene'——这个引擎的 worker 路径指错了？（检查 GHERKAI_WORKER_*_CMD）"),
    ({}, "120s", "引擎 novaact 的 worker 自述失败，plan 拒绝出结果：环境变量 NOVA_ACT_TIMEOUT_S 须是正整数秒（单个 AI 操作的时间上界），"
                 "当前值：'120s'。改成整数秒（如 120），或删掉它使用默认值 120。"),
], ids=["model_id_empty", "wrong_engine", "timeout_not_integer"])
def test_plan_exits_2_without_match_query_when_capabilities_incompatible_or_misconfigured(tmp_path, monkeypatch, capsys, answer, timeout,
                                                                                          sentence):
    """替身 worker 的能力自述取到了但不兼容（协议版本 2 而 model_id 为空串；或自称 midscene），或 NOVA_ACT_TIMEOUT_S 取值为 120s（不是
    整数秒）：plan 与 run 同样以退出码 2 结束、转述该项诊断，不降级、不发匹配查询（ADR 0036 决策 4：plan 不比 run 宽）。标准输出为空，
    标准错误恰是一行：不兼容的那一句原样输出、不加前缀，超时配置那一项前面点明 plan 拒绝出结果；两者都不接 worker 非零退出时的成因
    提示。起的子进程整份比对：不兼容时只有那一次 --capabilities，超时配置不合法时在拉起 worker 之前就停下。worker 自述非零退出的整份
    输出经真实 worker 子进程核对，见 test_engine_availability.py。"""
    import sys

    monkeypatch.setattr(compose, "_nova_act_timeout_cached", None)  # 按这个用例的环境变量重新读
    if timeout is None:
        monkeypatch.delenv("NOVA_ACT_TIMEOUT_S", raising=False)
    else:
        monkeypatch.setenv("NOVA_ACT_TIMEOUT_S", timeout)
    script = _capabilities_stub(tmp_path, monkeypatch, [{**_PROTOCOL_2_CAPABILITIES, **answer}])
    feat = _det_feature(tmp_path)
    spawned = _record_spawns(monkeypatch)
    got = cli_exit(capsys, ["plan", str(feat)])
    assert (got, spawned) == (Exit(2, "", f"{sentence}\n"),
                              [] if timeout else [[sys.executable, str(script), "--capabilities"]])


def test_plan_asks_capabilities_before_match_once_per_engine(tmp_path, monkeypatch, capsys):
    """正常路径的顺序（ADR 0036 决策 4）：每个用到的引擎先各取一次能力自述（桌面 job 也问），全部核过之后才发匹配查询；
    标注阶段的目标交集复用那一份、不再重问，故每引擎恰好自述一次、匹配查询一次。"""
    feat = tmp_path / "mixed.feature"
    feat.write_text(
        "Feature: mixed\n"
        "  @engine:midscene\n  Scenario: a\n    When \"做点啥\"\n"
        "  @engine:novaact\n  Scenario: b\n    When \"做点啥\"\n", encoding="utf-8")
    _fake_locator(monkeypatch, available=("novaact", "midscene"))
    calls: list[tuple[str, str]] = []
    stubbed = compose.query_capabilities  # conftest autouse 的确定性假替身
    monkeypatch.setattr(m.compose, "query_capabilities",
                        lambda engine, **kw: calls.append(("capabilities", engine)) or stubbed(engine, **kw))
    monkeypatch.setattr(m.compose, "match_deterministic",
                        lambda engine, items, *, cli_version, steps_dir=None: calls.append(("match", engine)) or [None for _ in items])
    assert m.main(["plan", str(feat)]) == 0
    assert sorted(calls[:2]) == [("capabilities", "midscene"), ("capabilities", "novaact")]
    assert sorted(calls[2:]) == [("match", "midscene"), ("match", "novaact")]
    assert "降级" not in capsys.readouterr().err


def test_target_rejections_flag_timeout_over_session_limit():
    """执行前预检的第二项目标检查（ADR 0048 决策 3）：job 墙钟预算超过该目标的会话上限即拒绝；桌面条目不带上限不检查。"""
    from gherkai_core.model import Job, Scenario, Step, Target

    caps = {"targets": [{"device": "android", "ui_kinds": ["web", "app"], "max_session_s": 8000.0}, {"device": "desktop", "ui_kinds": ["web"]}]}
    scs = (Scenario(id="f:1", name="n", steps=(Step(0, "When", "x"),)),)
    over = Job(scope_id="s", scope_name="s", engine="midscene", scenarios=scs, timeout_s=9000.0, target=Target(device="android", ui_kind="web"))
    [msg] = submission.target_rejections([over], caps)
    assert "超过了引擎 midscene 在 Android 网页上的会话上限 8000 秒" in msg and "--default-job-timeout" in msg
    within = Job(scope_id="s", scope_name="s", engine="midscene", scenarios=scs, timeout_s=7000.0, target=Target(device="android", ui_kind="web"))
    desktop = Job(scope_id="d", scope_name="d", engine="midscene", scenarios=scs, timeout_s=99999.0)
    assert submission.target_rejections([within, desktop], caps) == []


def test_plan_json_shape(tmp_path, capsys):
    feat = tmp_path / "demo.feature"
    feat.write_text("Feature: F\n  Scenario: a\n    When \"做事\"\n", encoding="utf-8")
    rc = m.main(["plan", str(feat), "--default-engine", "midscene", "--json"])
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)   # 单一 JSON 文档
    assert doc["job_count"] == 1 and doc["scenario_count"] == 1
    assert doc["default_engine"] == "midscene"
    assert doc["jobs"][0]["engine"] == "midscene"   # 未标 @engine → 用 default


def test_plan_rejects_engine_conflict(tmp_path, capsys):
    # 同 scope 多 engine → FeatureContractError，预检在实际运行前拦截、以退出码 2 结束（省钱）
    feat = tmp_path / "conflict.feature"
    feat.write_text(
        "@scope:x @engine:midscene\nFeature: F\n  Scenario: a\n    When \"x\"\n"
        "  @scope:x @engine:novaact\n  Scenario: b\n    When \"y\"\n",
        encoding="utf-8",
    )
    rc = m.main(["plan", str(feat)])
    assert rc == 2
    assert "多个 @engine" in capsys.readouterr().err   # 错误走 stderr


def test_plan_text_argument_hint(tmp_path, capsys):
    # 文本模式对 DataTable/DocString 标注尺寸（保持紧凑；完整内容走 --json）
    feat = tmp_path / "arg.feature"
    feat.write_text(
        "Feature: F\n  Scenario: a\n    When 填表\n      | k | v |\n      | 用户名 | alice |\n"
        "    Then 反馈\n      \"\"\"\n      行1\n      行2\n      \"\"\"\n",
        encoding="utf-8",
    )
    rc = m.main(["plan", str(feat)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "+dataTable(2×2)" in out    # 2 行 × 2 列
    assert "+docString(2 行)" in out


# ---- #7 run 退出码 + ScheduleOpts 参数映射 ----
def _capturing_schedule(status, opts_box):
    """假 schedule：把传入 opts 存进 opts_box、每个 job 都判出指定 status（验退出码/参数映射）。"""
    def fake(run_meta, engines, sink, opts=None, on_job_complete=None, on_event=None):
        opts_box["opts"] = opts
        opts_box["run_meta"] = run_meta
        results = [JobResult(job=j, status=status) for j in run_meta.jobs]
        if on_job_complete is not None:
            for jr in results:
                on_job_complete(jr)
        return _execution(run_meta, results)
    return fake


def test_run_exit_code_1_on_failed(tmp_path, monkeypatch, capsys):
    box = {}
    monkeypatch.setattr(m, "schedule", _capturing_schedule(Status.FAILED, box))
    rc = m.main(["run", str(_write_feature(tmp_path)), "--no-report"])
    assert rc == 1  # 运行结束但有 failed → 退出码 1（CI 据此判红）


def test_run_exit_code_1_on_error(tmp_path, monkeypatch, capsys):
    box = {}
    monkeypatch.setattr(m, "schedule", _capturing_schedule(Status.ERROR, box))
    rc = m.main(["run", str(_write_feature(tmp_path)), "--no-report"])
    assert rc == 1


def test_run_schedule_opts_mapping(tmp_path, monkeypatch, capsys):
    box = {}
    monkeypatch.setattr(m, "schedule", _capturing_schedule(Status.PASSED, box))
    # grace 用合法值（≥ Nova 下限）；默认引擎 novaact → min_grace 取该引擎 worker 自报的下限（假 worker 见 conftest）。
    good_grace = FAKE_MIN_GRACE_S["novaact"] + 10
    m.main(["run", str(_write_feature(tmp_path)), "--no-report",
            "--max-concurrency", "3", "--default-job-timeout", "120", "--grace", str(good_grace), "--fail-fast"])
    o = box["opts"]
    assert o.max_concurrency == 3 and o.fail_fast is True
    assert o.grace_period_s == float(good_grace)
    # timeout 载体在 definition（ADR 0034「job timeout」节）：--default-job-timeout 填进未标 @timeout 的 Job
    assert all(j.timeout_s == 120.0 for j in box["run_meta"].jobs)
    # max_concurrency 同步落 definition（ADR 0034 机制四）：同步 run 的 ScheduleOpts 仍直用 flag（同进程），
    # 但 meta 照落——definition 要诚实记「这个 run 声明了几路并行」
    assert box["run_meta"].max_concurrency == 3
    # min_grace_s 也传给 core（核心不变量：core enforce grace≥此下限，ADR 0024 grace 硬约束）
    assert o.min_grace_s == FAKE_MIN_GRACE_S["novaact"]


def test_run_grace_too_small_rejected(tmp_path, monkeypatch, capsys):
    # 显式给过小 grace（< Nova 下限）→ 入口给退出码 2「没开始执行就被拒」（ADR 0024 grace 硬约束、对齐 votes 校验惯例）。
    box = {}
    monkeypatch.setattr(m, "schedule", _capturing_schedule(Status.PASSED, box))
    rc = m.main(["run", str(_write_feature(tmp_path)), "--no-report", "--grace", "5"])
    assert rc == 2
    assert "opts" not in box  # schedule 根本没被调（运行前就拒了）
    assert "--grace=5.0" in capsys.readouterr().err  # 诊断打到 stderr


def test_run_grace_nan_inf_rejected(tmp_path, monkeypatch, capsys):
    """--grace inf/nan 同拒（退出码 2）：inf 会让 SIGKILL 兜底永不触发、软停失效即挂死（ADR 0024/0026）；
    与 @timeout 的「有限正数」判据相同。"""
    for bad in ("inf", "nan"):
        box = {}
        monkeypatch.setattr(m, "schedule", _capturing_schedule(Status.PASSED, box))
        rc = m.main(["run", str(_write_feature(tmp_path)), "--no-report", "--grace", bad])
        assert rc == 2, bad
        assert "opts" not in box
        assert "有限正数" in capsys.readouterr().err


def test_run_grace_sentinel_derives_from_engine_self_report(tmp_path, monkeypatch, capsys):
    """不给 --grace（哨兵默认 None）→ 按本 run 引擎**自报**的下限推导（ADR 0024「引擎自报下限」）：
    novaact-only run 的 grace 等于 min_grace，即该引擎 worker 报的值，不再是组合根算的常量、也不是旧的硬编码 10。"""
    box = {}
    monkeypatch.setattr(m, "schedule", _capturing_schedule(Status.PASSED, box))
    m.main(["run", str(_write_feature(tmp_path)), "--no-report"])
    o = box["opts"]
    assert o.grace_period_s == FAKE_MIN_GRACE_S["novaact"]
    assert o.min_grace_s == FAKE_MIN_GRACE_S["novaact"]


def test_run_grace_mixed_engines_takes_max_of_self_reported(tmp_path, monkeypatch, capsys):
    """混引擎 run 取各引擎自报下限的 max（grace 是 run 级单值，ADR 0024）——两个引擎都问、按大的那个定。

    执行前预检期间的询问单独计数：执行前预检之后计算停止宽限期时，缓存里没有的引擎会再问一次，整条命令的询问记录在执行前预检漏问一个
    引擎时也凑得齐。两个引擎都在执行前预检里问过时，计算停止宽限期命中同一份进程内缓存，整条命令每个引擎只问一次。"""
    feat = tmp_path / "mixed.feature"
    feat.write_text(
        "Feature: mixed\n"
        "  @engine:midscene\n  Scenario: a\n    When \"做点啥\"\n"
        "  @engine:novaact\n  Scenario: b\n    When \"做点啥\"\n", encoding="utf-8")
    _fake_locator(monkeypatch, available=("novaact", "midscene"))  # 两个引擎都得「装了」才能取得（dev 机常缺 midscene）
    in_preflight = {"on": False}
    asked: list[str] = []
    asked_overall: list[str] = []
    stubbed = compose.query_capabilities  # conftest autouse 装的确定性假替身（不是真 spawn），此处只在它外面加计数

    def counting_query(engine, **kw):
        asked_overall.append(engine)
        if in_preflight["on"]:
            asked.append(engine)
        return stubbed(engine, **kw)

    real_preflight = m._preflight_worker_runtimes

    def preflight(*a, **kw):
        in_preflight["on"] = True
        try:
            return real_preflight(*a, **kw)
        finally:
            in_preflight["on"] = False

    monkeypatch.setattr(m.compose, "query_capabilities", counting_query)
    monkeypatch.setattr(m, "_preflight_worker_runtimes", preflight)
    box = {}
    monkeypatch.setattr(m, "schedule", _capturing_schedule(Status.PASSED, box))
    assert m.main(["run", str(feat), "--no-report"]) == 0
    assert sorted(asked) == ["midscene", "novaact"]
    assert sorted(asked_overall) == ["midscene", "novaact"]
    assert box["opts"].min_grace_s == max(FAKE_MIN_GRACE_S.values())


def test_local_run_asks_each_engine_for_capabilities_once(tmp_path, monkeypatch, capsys):
    """本机 run **每引擎只问一次能力自述**（ADR 0036「5.」一次 spawn 拿全：steps 加载结果 + 清单 + grace 下限）。

    运行前检查带着解析出的 steps 目录问那一次，2a 的 grace 下限就复用同一份对象（compose 的进程内缓存，下限与
    使用方 step 无关）——两处各问一次等于每个引擎多 spawn 一个 worker（Nova 每次还要 import SDK）。
    计数装在假替身**外面**：替身只替掉「问 worker」那一跳，被测的是 cli 与 compose 的复用逻辑。
    """
    steps = tmp_path / "steps"
    steps.mkdir()
    asked: list[tuple] = []
    stubbed = compose.query_capabilities  # conftest autouse 装的确定性假替身（不是真 spawn）
    monkeypatch.setattr(m.compose, "query_capabilities",
                        lambda engine, **kw: asked.append((engine, kw.get("steps_dir"))) or stubbed(engine, **kw))
    box = {}
    monkeypatch.setattr(m, "schedule", _capturing_schedule(Status.PASSED, box))
    assert m.main(["run", str(_write_feature(tmp_path)), "--no-report", "--steps-dir", str(steps)]) == 0
    assert asked == [("novaact", str(steps.resolve()))]  # 只一次，且带着解析出的 steps 目录
    assert box["opts"].min_grace_s == FAKE_MIN_GRACE_S["novaact"]  # 下限仍取自那份自述


def test_run_engine_self_describe_failure_refuses_to_run(tmp_path, monkeypatch, capsys):
    """替身 worker 的 --capabilities 向标准错误写「unrecognized arguments: --capabilities」加一个换行、以 2 退出（不认能力自述这个
    入口）：取不到引擎自报的下限，run **以退出码 2 结束、绝不回落猜的下限**（ADR 0024「引擎自报下限」fail-loud；回落就是 grace 默默
    不够、收尾被强杀）。标准输出为空，标准错误是 plan 的进度行之后接自述失败那一句、下一行是两种成因；起的子进程整份只有那一次
    --capabilities，没有以 job 模式拉起 worker。"""
    import sys

    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    feat = _write_feature(project)
    script = _capabilities_stub(tmp_path, monkeypatch, [("", "unrecognized arguments: --capabilities\n", 2)])
    spawned = _record_spawns(monkeypatch)
    got = cli_exit(capsys, ["run", str(feat), "--no-report"])
    assert (got, spawned) == (
        Exit(2, "", f"{_plan_progress(feat, 'run')}引擎 novaact 的 worker 自述失败，拒绝运行：引擎 novaact 的能力自述失败（退出码 2）："
                    f"unrecognized arguments: --capabilities\n{_CAUSES_LINE}\n"),
        [[sys.executable, str(script), "--capabilities"]])


def test_run_timeout_nonpositive_maps_to_product_cap(tmp_path, monkeypatch, capsys):
    # --default-job-timeout <=0 → Job.timeout_s 取产品上限 7200（ADR 0054 决策十），是有逻辑的转换，护住它
    box = {}
    monkeypatch.setattr(m, "schedule", _capturing_schedule(Status.PASSED, box))
    m.main(["run", str(_write_feature(tmp_path)), "--no-report", "--default-job-timeout", "0"])
    assert box["run_meta"].jobs and all(j.timeout_s == 7200.0 for j in box["run_meta"].jobs)


def _deadline_offset_s(meta) -> float:
    from datetime import datetime
    return (datetime.fromisoformat(meta.deadline_at) - datetime.fromisoformat(meta.created_at)).total_seconds()


def test_run_writes_deadline_from_the_resolved_grace_even_with_no_report(tmp_path, monkeypatch, capsys):
    """前台 run 的运行期限（ADR 0054 决策二）：本机后端的每 job 尾段取这次调用解析出的停止宽限 G，2G + 10 秒；
    `--no-report` 不落任何记录，definition 里同样带期限（执行方要用它）。不给 --grace 时 G 跟随引擎自报的下限。"""
    from gherkai_core.schedule import ScheduleOpts
    box = {}
    monkeypatch.setattr(m, "schedule", _capturing_schedule(Status.PASSED, box))
    assert m.main(["run", str(_write_feature(tmp_path)), "--no-report", "--default-job-timeout", "600", "--grace", "200"]) == 0
    assert _deadline_offset_s(box["run_meta"]) == 900 + 600 + 2 * 200 + 10
    assert m.main(["run", str(_write_feature(tmp_path)), "--no-report"]) == 0
    [job] = box["run_meta"].jobs
    grace = max(FAKE_MIN_GRACE_S[job.engine], ScheduleOpts.grace_period_s)
    assert _deadline_offset_s(box["run_meta"]) == 900 + 300 + 2 * grace + 10


def test_local_submit_and_run_hand_their_own_release_to_the_worker_lookups(tmp_path, monkeypatch, inline_children, advanced):
    """命令行工具自己的发行版本由调用点传入（ADR 0037 决策 7 开头一段，不缺省成 runtime 包的版本）：前台 run 交给装配引擎的定位链，
    本机 submit 的后台推进进程交给它的装配（定位链第四级与停止宽限的查询），运行前检查的能力自述查询同样收到它。run 的宽限循环与
    本机 submit 的宽限在正常流程里命中缓存、不去问 worker，缓存没命中时才用到这个版本，所以这里核的是它们交出的参数。"""
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.3")
    asked: list = []
    real_query = m.compose.query_capabilities
    monkeypatch.setattr(m.compose, "query_capabilities", lambda engine, **kw: asked.append(kw["cli_version"]) or real_query(engine, **kw))
    graced: list = []
    real_grace = m.compose.engine_min_grace
    monkeypatch.setattr(m.compose, "engine_min_grace", lambda engine, **kw: graced.append(kw["cli_version"]) or real_grace(engine, **kw))
    built: dict = {}
    real_build = m.compose.build_engines
    monkeypatch.setattr(m.compose, "build_engines", lambda **kw: built.update(kw) or real_build(**kw))
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    assert m.main(["run", str(_write_feature(tmp_path)), "--no-report"]) == 0
    assert built["cli_version"] == "1.5.3" and asked and set(asked) == {"1.5.3"}
    assert graced == ["1.5.3"]  # run 的宽限循环
    assembled: list = []
    real_assemble = detached.assemble_local_run
    monkeypatch.setattr(detached, "assemble_local_run", lambda *a, **kw: assembled.append(kw) or real_assemble(*a, **kw))
    assert m.main(["submit", str(_write_feature(tmp_path)), "--report-dir", str(tmp_path / "reports")]) == 0
    inline_children.settle()
    assert [kw["cli_version"] for kw in assembled] == ["1.5.3"]
    assert graced == ["1.5.3"] * 2  # 本机 submit 的宽限（推进本身被替换，启动器不去问）


def test_local_submit_deadline_takes_the_largest_engine_grace(tmp_path, monkeypatch, inline_children, advanced):
    """本机 submit 没有 run 级的停止宽限：期限取这个 run 用到的各引擎自报宽限里最大的一个，每个 job 都按它算尾段。宽限由提交进程算好
    交给后台推进进程，写进它生成的运行定义，推进用的也是这一份。"""
    from gherkai_core.serialize import run_meta_from_dict

    _fake_locator(monkeypatch, available=("novaact", "midscene"))  # 两个引擎都在本机（运行前检查要找到 worker）
    feat = tmp_path / "two.feature"
    feat.write_text("Feature: F\n  @scope:a @engine:novaact\n  Scenario: s1\n    When \"做 A\"\n"
                    "  @scope:b @engine:midscene\n  Scenario: s2\n    When \"做 B\"\n", encoding="utf-8")
    reports = tmp_path / "reports"
    assert m.main(["submit", str(feat), "--report-dir", str(reports)]) == 0
    inline_children.settle()
    run_dir = _submitted_run_dir(reports)
    meta = run_meta_from_dict(json.loads((run_dir / "run_meta.json").read_text(encoding="utf-8")))
    grace = max(FAKE_MIN_GRACE_S.values())
    assert _deadline_offset_s(meta) == 900 + 2 * (300 + 2 * grace + 10)
    assert advanced == [meta]


def test_local_submit_exits_2_when_engine_grace_cannot_be_read(tmp_path, monkeypatch, capsys):
    """本机 submit 取不到引擎自报宽限时与 run 一样拒绝：替身 worker 第一次答合约定的能力自述、此后向标准错误写 boom 并以 3 退出，执行前
    预检通过之后、宽限查询之前清空进程内的自述缓存。submit 以退出码 2 结束、标准输出为空；起的子进程整份是两次 --capabilities，没有
    起后台推进进程；--report-dir 指向的目录没有建出。"""
    import sys

    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    feat = _write_feature(project)
    script = _capabilities_stub(tmp_path, monkeypatch, [_PROTOCOL_2_CAPABILITIES, ("", "boom\n", 3)])
    real_grace = m.compose.engine_min_grace

    def grace_after_the_cache_is_cleared(engine, *, cli_version):
        compose._CAPABILITIES_CACHE.clear()
        return real_grace(engine, cli_version=cli_version)

    monkeypatch.setattr(m.compose, "engine_min_grace", grace_after_the_cache_is_cleared)
    spawned = _record_spawns(monkeypatch)
    got = cli_exit(capsys, ["submit", str(feat), "--report-dir", "reports"])
    # 前缀与执行前预检、run 的宽限查询遇到同一种失败时相同（「拒绝运行」）：同一条命令里同一种失败不出两种说法
    assert got == Exit(2, "", "plan: 1 job(s)  (default_engine=novaact)\n"
                              "引擎 novaact 的 worker 自述失败，拒绝运行：引擎 novaact 的能力自述失败（退出码 3）：boom\n"
                              "（以 worker 自己的报错为准；若它只报了一句解析错误、没说原因，常见成因是 steps/ 目录里的文件加载失败，"
                              "或这个 worker 不认能力自述这个入口）\n")
    assert spawned == [[sys.executable, str(script), "--capabilities"]] * 2
    assert not (project / "reports").exists()


@pytest.mark.parametrize("command", ["run", "submit"])
def test_grace_lookup_outputs_the_protocol_mismatch_sentence_as_is(tmp_path, monkeypatch, capsys, command):
    """停止宽限下限的查询在缓存没命中时真去问 worker，问到的协议版本不同：替身 worker 第一次答协议版本 2 的合法自述、此后答协议版本 1，
    执行前预检通过之后、宽限查询之前清空进程内的自述缓存。run 与本机 submit 都以退出码 2 结束，标准输出为空，标准错误与预检就报出协议
    版本 1 时同一命令的整份标准错误相同（原样输出那一句、不加「worker 自述失败」的前缀，ADR 0036 决策 4：各命令转述同一句）；两条命令
    起的子进程整份是两次 --capabilities，没有以 job 模式拉起 worker，submit 没有起后台推进进程。"""
    import sys

    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    feat = _write_feature(project)
    script = _capabilities_stub(tmp_path, monkeypatch, [{**_PROTOCOL_1_CAPABILITIES, "schema_version": 2}, _PROTOCOL_1_CAPABILITIES])
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")
    real_grace = m.compose.engine_min_grace

    def grace_after_the_cache_is_cleared(engine, *, cli_version):
        compose._CAPABILITIES_CACHE.clear()
        return real_grace(engine, cli_version=cli_version)

    monkeypatch.setattr(m.compose, "engine_min_grace", grace_after_the_cache_is_cleared)
    spawned = _record_spawns(monkeypatch)
    got = cli_exit(capsys, [command, str(feat), "--report-dir", "reports"])
    sentence = (f"引擎 novaact 的 worker（{sys.executable} {script}）报出的 worker 协议版本是 1，本机 gherkai 1.5.0 是 2，没有用它执行。"
                "数据版本相同的两方才能一起使用。")
    assert (got, spawned) == (Exit(2, "", f"{_plan_progress(feat, command)}{sentence}\n"),
                              [[sys.executable, str(script), "--capabilities"]] * 2)


# ---- #8 畸形 feature → 友好诊断、以退出码 2 结束、无 traceback ----
def test_malformed_feature_friendly_diagnostic(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())  # 不该走到 schedule
    bad = tmp_path / "bad.feature"
    bad.write_text("this is not gherkin\n  garbage\n", encoding="utf-8")
    for cmd in ("plan", "run"):
        rc = m.main([cmd, str(bad), "--no-report"] if cmd == "run" else [cmd, str(bad)])
        assert rc == 2, f"{cmd} 畸形 feature 应以退出码 2 结束"
        err = capsys.readouterr().err
        assert "语法错误" in err and "Traceback" not in err  # 友好诊断、非 Python traceback


# ---- 前台实时写的写序：逐 job 先存明细、再写终态并点名，收尾按点名读回（ADR 0030 决定三）----
# 用 fake store 记录调用序（共享一个有序 log），注入真 RunPersistence 编排——测真实写序、非 mock 行为。
# 注入点是 patch compose.build_local_stores（ADR 0016：local 装配下沉 compose 后的注入锚，取代旧的 m.Local*）。
def _recording_build_local_stores(calls: list, named: list):
    """返回一个替换 compose.build_local_stores 的 fake：产出三个记录调用的 fake store + make_artifacts。run store 在内存里持有
    运行态，终态写与结束写对它的作用取 core 的那一处定义（`run_status.commit_applied`、`ending_applied`），与两个真 adapter 相同。
    判定存储按标识存取，读回的就是那个标识下存的一份。named 依次记下 (哪一方, scope_id, 标识)：保存时记 "saved"，终态写里给出的
    JobState 记 "committed"。"""
    from dataclasses import replace

    from gherkai_core.run_status import commit_applied, ending_applied

    class FakeRunStore:
        state = None

        def preflight(self): calls.append(("run", "preflight", None))

        def create_run(self, meta, initial_state):
            calls.append(("run", "create_run", None))
            self.state = initial_state

        def update_job_state(self, run_id, js):
            calls.append(("run", "update_job_state", js.scope_id))
            self.state = replace(self.state, status=Status.RUNNING, jobs={**self.state.jobs, js.scope_id: js})
            return True

        def commit_job_states(self, run_id, job_states, *, ended_at):
            calls.append(("run", "commit_job_states", ",".join(js.scope_id for js in job_states)))
            named.extend(("committed", js.scope_id, js.result_id) for js in job_states)
            new_state, outcome = commit_applied(self.state, job_states, ended_at=ended_at)
            if new_state is not None:
                self.state = new_state
            return outcome

        def end_run(self, run_id, ending, *, ended_at):
            calls.append(("run", "end_run", None))
            new_state = ending_applied(self.state, ending, ended_at=ended_at)
            if new_state is not None:
                self.state = new_state
            return new_state is not None

        def load_run_state(self, run_id):
            calls.append(("run", "load_run_state", None))
            return self.state

    class FakeResultStore:
        def __init__(self):
            self.saved = {}  # 标识 → 明细

        def preflight(self): calls.append(("result", "preflight", None))

        def save_job_result(self, run_id, result_id, jr):
            calls.append(("result", "save_job_result", jr.scope_id))
            named.append(("saved", jr.scope_id, result_id))
            self.saved[result_id] = jr

        def load_job_result(self, run_id, result_id):
            calls.append(("result", "load_job_result", result_id))
            return self.saved.get(result_id)

    class FakeReportStore:
        def preflight(self): calls.append(("report", "preflight", None))
        def write(self, run_id, result, *, created_at=""):
            calls.append(("report", "write", None))
            return f"file:///fake/{run_id}/index.html"

    def fake_build(*, report_dir, lock_holder=None):
        def make_artifacts(run_id, report_index):
            d = {"run_meta": f"file:///{run_id}/run_meta.json", "run_state": f"file:///{run_id}/run_state.json",
                 "jobs_dir": f"file:///{run_id}/jobs"}
            if report_index is not None:
                d["report_index"] = str(report_index)
            return d
        return FakeRunStore(), FakeResultStore(), FakeReportStore(), make_artifacts

    return fake_build


def _two_scope_feature(tmp_path: Path) -> Path:
    feat = tmp_path / "two.feature"
    feat.write_text(
        "Feature: F\n"
        "  @scope:a\n  Scenario: sa\n    When \"x\"\n"
        "  @scope:b\n  Scenario: sb\n    When \"y\"\n",
        encoding="utf-8",
    )
    return feat


def test_realtime_commit_point_write_order(tmp_path, monkeypatch, capsys):
    calls: list = []
    named: list = []
    # 注入 fake（patch compose.build_local_stores：cli 调它拿三 store → 喂给真 RunPersistence）
    monkeypatch.setattr(m.compose, "build_local_stores", _recording_build_local_stores(calls, named))
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())  # 每 job fire on_job_complete

    rc = m.main(["run", str(_two_scope_feature(tmp_path)), "--report-dir", str(tmp_path / "r"), "--quiet"])
    assert rc == 0

    methods = [(s, mth) for (s, mth, _) in calls]
    # ① create_run 是第一个**写**（preflight 探活在它之前、但那是探底不是写）；create_run 在所有 save_job_result 之前
    writes = [(s, mth) for (s, mth) in methods if mth != "preflight"]
    assert writes[0] == ("run", "create_run")
    first_save = next(i for i, (s, mth) in enumerate(methods) if mth == "save_job_result")
    create_idx = methods.index(("run", "create_run"))
    assert create_idx < first_save
    # ①b preflight（三个 store 各一次）全在 create_run 之前（ADR 0030 决定七：begin 先探活再写）
    last_preflight = max(i for i, (s, mth) in enumerate(methods) if mth == "preflight")
    assert last_preflight < create_idx
    assert sum(1 for (s, mth) in methods if mth == "preflight") == 3
    # ② 每 job 一次 save_job_result（两个 scope 即两次），各配一次只记它自己的终态写 commit_job_states
    saves = [scope for (s, mth, scope) in calls if mth == "save_job_result"]
    commits = [scope for (s, mth, scope) in calls if mth == "commit_job_states"]
    assert sorted(saves) == ["a", "b"] and sorted(commits) == ["a", "b"]
    # ②b 点名：终态写给出的 JobState 带的就是这个 job 那次保存用的标识，两个 job 的标识不同
    saved = {sid: rid for (side, sid, rid) in named if side == "saved"}
    committed = {sid: rid for (side, sid, rid) in named if side == "committed"}
    assert committed == saved and len(set(saved.values())) == 2 and None not in saved.values()
    # ③ 逐 job 的提交点：明细先存、这个 job 的终态写紧跟其后，中间没有别的写
    for scope in ("a", "b"):
        si = calls.index(("result", "save_job_result", scope))
        assert calls[si + 1] == ("run", "commit_job_states", scope)
    # ④ 最后一个 job 的终态写使 run 成为终态：之后不再做结束写；为组装汇总读一次运行态，再按其中点名的标识逐个读回明细
    assert ("run", "end_run") not in methods
    last_commit = max(i for i, (s, mth) in enumerate(methods) if mth == "commit_job_states")
    read_idx = methods.index(("run", "load_run_state"))
    assert last_commit < read_idx
    assert methods[read_idx + 1:read_idx + 3] == [("result", "load_job_result")] * 2
    assert sorted(rid for (s, mth, rid) in calls if mth == "load_job_result") == sorted(saved.values())
    # ⑤ ReportStore.write 最后（派生、永远最后），紧跟在读回明细之后
    assert methods[-1] == ("report", "write") and read_idx == len(methods) - 4


# ---- 前台 run 建 run 失败：一句说明、退出码 2、不打回溯，不开始执行（ADR 0030 决定七）----
# 与本机后台推进进程同一函数、同一句（`_run_record_failure`）。记录还没有写下、建事件库失败两种另见 test_tunnel_cli。

_FIXED_RUN_ID = "20300102T030405Z-abcdef"


class _RecordingTunnel:
    """登记进 `tunnel.PROVIDERS` 的假隧道服务：只模仿口子的外部表面（前置检查、起隧道、返回对象的 close），记下关闭的次数。"""

    url = "https://t.example.test"

    def __init__(self) -> None:
        self.closes = 0

    def check_prerequisites(self) -> None:
        pass

    def start(self, local_origin, *, closes_at, timeout_s=None):
        from gherkai_runtime import tunnel as gtunnel

        return gtunnel.TunnelInfo(url=self.url, local_origin=gtunnel.normalize_origin(local_origin),
                                  warmup_url=gtunnel.warmup_url_for(self.url, "a" * 32), closer=self._close)

    def _close(self) -> None:
        self.closes += 1


def test_run_on_an_existing_run_exits_2_with_its_own_sentence_and_closes_the_session_at_exit(tmp_path, monkeypatch, capsys):
    """前台 run 建 run 时这个 run 已经存在（报告目录里已有同一标识的运行态）：说「已经存在、没有重新建立」而不是写记录失败，退出码 2、
    不打回溯、不开始执行，已有的运行态不被改动。隧道在建 run 之前已经建成：关闭会话登记在 atexit 上，命令返回时会话仍开着、进程退出时
    关闭（ADR 0035 决策 3「寿命」）。"""
    import atexit

    from gherkai_runtime import tunnel as gtunnel

    service = _RecordingTunnel()
    monkeypatch.setitem(gtunnel.PROVIDERS, "ngrok", lambda: service)
    registered: list = []
    monkeypatch.setattr(atexit, "register", lambda fn, *a, **k: registered.append(fn) or fn)
    monkeypatch.setattr(compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("run 已存在时不该开始执行"))
    reports = tmp_path / "reports"
    existing = reports / _FIXED_RUN_ID / "run_state.json"
    existing.parent.mkdir(parents=True)
    existing.write_text("{}", encoding="utf-8")
    rc = m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(reports),
                 "--expose-local", "http://localhost:3000"])
    cap = capsys.readouterr()
    assert rc == 2 and cap.out == ""
    assert f"run {_FIXED_RUN_ID} 已经存在，没有重新建立。请重新执行这条命令。" in cap.err.splitlines()
    assert "写这个 run 的记录失败" not in cap.err and "Traceback" not in cap.err
    assert existing.read_text(encoding="utf-8") == "{}"
    closers = [fn for fn in registered if isinstance(getattr(fn, "__self__", None), gtunnel.TunnelInfo)]
    assert len(closers) == 1 and service.closes == 0
    closers[0]()
    assert service.closes == 1


def test_run_quiet_worker_log_failure_after_the_record_exits_2_and_leaves_the_run_pending(tmp_path, monkeypatch, capsys):
    """前台 run 的记录已写下、`--quiet` 的 worker 日志打不开（日志的位置被一个目录占着）：说明记录已写下、还没有开始执行、停在 pending，
    退出码 2、不打回溯；与本机后台推进进程打不开 reconcile.log 是同一句。日志的位置在真实的建 run 返回之后才被占上：事先在 run 目录里
    放东西，建 run 会因为这个位置已有非空目录而得到「已经存在」。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore

    monkeypatch.setattr(compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("准备执行用的文件失败时不该开始执行"))
    real_build = compose.build_local_stores

    def build_then_block_the_log(**kw):
        stores = real_build(**kw)
        real_create = stores[0].create_run

        def create_then_block(meta, initial_state):
            real_create(meta, initial_state)
            (Path(kw["report_dir"]) / meta.run_id / "worker.log").mkdir()
        stores[0].create_run = create_then_block
        return stores

    monkeypatch.setattr(compose, "build_local_stores", build_then_block_the_log)
    reports = tmp_path / "reports"
    rc = m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(reports), "--quiet"])
    cap = capsys.readouterr()
    assert rc == 2 and cap.out == ""
    assert f"run {_FIXED_RUN_ID} 的记录已经写下，但在报告目录 {reports.resolve()} 里准备执行用的文件失败：" in cap.err
    assert "还没有开始执行，这个 run 在记录里停在 pending。" in cap.err and "Traceback" not in cap.err
    assert LocalRunStore(reports).load_run_state(_FIXED_RUN_ID).status == Status.PENDING


# ---- run 被别处结束：本机 run 执行中途另一个写入方结束了这个 run，前台服从记录（ADR 0054 决策五「执行方服从记录」）----
# 得知之后本次判出的结果不写进记录，结束时不覆盖已有的终态、不生成报告，stdout 不输出，退出码 1（处理过中断时按信号取）。

_ENDED_AT = "2026-11-15T00:00:00+00:00"
_SETTLED = RUN_ENDINGS["settle-advancer-exited"]  # 处置「锁拿到了」那一行：另一个写入方用的结束写


def _detail_files(run_dir: Path) -> list[str]:
    """run 目录下全部判定明细文件的标识（文件名去掉扩展名），排序给出；目录不在时为空。端口不提供列举，用例直接看存放处，以确认
    没有多存、也没有漏存。"""
    jobs_dir = run_dir / "jobs"
    return sorted(p.stem for p in jobs_dir.glob("*.json")) if jobs_dir.is_dir() else []


def _schedule_ended_elsewhere(end_it, *, signum=None):
    """假 schedule：第一个 job 完成之后调 end_it(run_id)，模拟另一个写入方在本次执行进行中把这个 run 记为已结束，余下的 job
    照常执行并完成。给了 signum 时另像真 schedule 一样处理一次使用方中断（向本进程发信号、回调 on_interrupt(1)），判定不变。"""
    import signal as _signal

    inner = _fake_schedule_factory()

    def fake_schedule(run_meta, engines, sink, opts=None, on_job_complete=None, on_event=None):
        if signum is not None:
            _signal.raise_signal(signum)
            opts.on_interrupt(1)
        ended: list[str] = []

        def on_complete(jr):
            on_job_complete(jr)
            if not ended:
                ended.append(jr.scope_id)
                end_it(run_meta.run_id)

        return inner(run_meta, engines, sink, opts, on_job_complete=on_complete, on_event=on_event)

    return fake_schedule


def _end_locally(reports: Path):
    """另一个写入方：同一个报告目录上的 run store 以结束写结束这个 run（处置那一行，与处置方用的是同一个写入口）。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore

    def end_it(run_id: str) -> None:
        assert LocalRunStore(reports).end_run(run_id, _SETTLED, ended_at=_ENDED_AT) is True

    return end_it


@pytest.mark.parametrize("flags", [[], ["--json"]], ids=["text", "json"])
def test_run_keeps_the_recorded_end_when_the_run_was_ended_elsewhere(tmp_path, monkeypatch, capsys, flags):
    """本机后端：a 判出结果之后、b 执行之前，run 被别处以结束写结束（b 记 skipped，run 记 aborted 并带说明）。b 的执行中的写写不成，
    前台由此得知 run 已结束：b 判出的结果不存明细、不写终态，结束时不覆盖这条记录、不生成报告；stdout 什么都不输出（结果以记录为准），
    stderr 说明记录里的状态与原因、给出判定明细的落点；退出码 1。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore

    reports = tmp_path / "reports"
    monkeypatch.setattr(compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    monkeypatch.setattr(m, "schedule", _schedule_ended_elsewhere(_end_locally(reports)))
    got = cli_exit(capsys, ["run", str(_two_scope_feature(tmp_path)), "--report-dir", str(reports), *flags])
    run_id = _FIXED_RUN_ID
    run_dir = reports / run_id
    assert got == Exit(1, "", _TWO_SCOPE_PLAN + _run_started_line(run_id)
                       + "[core a:event] scope_started\n[core b:event] scope_started\n"
                       + _ended_elsewhere_line(run_id, _SETTLED_RECORDED)
                       + f"判定明细: {(reports.resolve() / run_id / 'jobs').as_uri()}\n")
    # 记录是那次结束写的结果：a 是本次执行先写下的终态并点名了它的明细，b 是结束写记下的 skipped 与说明、不点名；b 判出的结果
    # 没有写进记录，也没有存明细：明细目录里只有 a 被点名的那一份
    state = LocalRunStore(reports).load_run_state(run_id)
    assert (state.status, state.message, state.ended_at) == (Status.ABORTED, _SETTLED.run_message, _ENDED_AT)
    assert {sid: (js.status, js.message) for sid, js in state.jobs.items()} == {
        "a": (Status.PASSED, None), "b": (Status.SKIPPED, _SETTLED.skipped_message)}
    assert state.jobs["a"].result_id is not None and state.jobs["b"].result_id is None
    assert _detail_files(run_dir) == [state.jobs["a"].result_id]
    _rs, result_store, _rp, _mk = compose.build_local_stores(report_dir=str(reports))
    assert result_store.load_job_result(run_id, state.jobs["a"].result_id).scope_id == "a"
    assert not (run_dir / "index.html").exists()


def _run_started_line(run_id: str, *, max_concurrency: int = 4) -> str:
    """前台 run 开始执行时的那一行进度（含行尾；并发上限缺省为 4，job 预算取缺省），整份标准错误逐字比时接在 plan 的进度行之后。"""
    return (f"run_id={run_id}  开始运行：启动 worker 建立AgentCore 云端浏览器会话（将产生 AWS 费用）  max_concurrency={max_concurrency} "
            "default_job_timeout=按目标缺省 ...\n")


# `_two_scope_feature` 写的 feature 在前台 run 开始执行之前输出的 plan 进度行
_TWO_SCOPE_PLAN = ("plan: 2 job(s)  (default_engine=novaact)\n"
                   "  - scope='a' engine=novaact target=desktop/web scenarios=1\n"
                   "  - scope='b' engine=novaact target=desktop/web scenarios=1\n")
# 前台 run 处理第一次使用方中断时的提示（假 worker 自报的停止宽限下限是 150 秒）
_FIRST_INTERRUPT_PROMPT = ("收到中断信号，正在停止 worker 并释放会话，给 worker 的释放宽限为 150 秒、到期强制结束后再收集结果；再发一次"
                           "中断（如再按一次 Ctrl-C）会立即结束 worker，会话可能来不及释放、继续计费\n")
# 前台 run 停下、没有生成报告时 run 目录里的全部条目：短锁的锁文件、事件库与两份记录，没有 index.html
_RUN_DIR_WITHOUT_REPORT = [".runstate.lock", "events.db", "run_meta.json", "run_state.json"]


# 别处以处置的结束写（「执行这个 run 的 gherkai 进程已退出」那一行）结束 run 之后，说明句末说记录里的状态与原因的那一段
_SETTLED_RECORDED = "记录里的状态为 aborted，原因：执行这个 run 的 gherkai 进程已退出（已记为已结束）。"


def _ended_elsewhere_line(run_id: str, recorded: str) -> str:
    """前台 run 得知这个 run 已被别处记为已结束时的那一句（含行尾），recorded 是句末说记录里的状态的那一段。"""
    return f"run {run_id} 在本次执行结束之前已被记为已结束，本次执行没有覆盖这条记录，也没有生成报告。{recorded}\n"


def test_run_wrap_up_on_a_run_ended_elsewhere_with_a_damaged_rest_says_it_was_ended_elsewhere(tmp_path, monkeypatch, capsys):
    """收尾之前这个 run 已被别处记为已结束、记录随后被改坏（run 级状态已是终态，其余部分解析不了）：收尾的结束写按已结束写不成、不改
    记录，重读按 run 级状态读出已结束（ADR 0054 决策六末条），照「已被别处结束」的出口结束：说明只给读出的状态，不说有什么没读出来，
    不按读写记录失败说明、不打回溯；标准输出为空，退出码 1，记录不变，没有报告。"""
    reports = tmp_path / "reports"
    damaged: list[bytes] = []

    def fake_schedule(run_meta, engines, sink, opts=None, on_job_complete=None, on_event=None):
        path = reports / run_meta.run_id / "run_state.json"
        d = json.loads(path.read_text(encoding="utf-8"))
        d["status"] = "aborted"
        d.pop("jobs")
        path.write_text(json.dumps(d), encoding="utf-8")
        damaged.append(path.read_bytes())
        return _execution(run_meta, [], stopped_by="deadline")  # 没有 job 判出结果：收尾要做结束写

    monkeypatch.setattr(compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    monkeypatch.setattr(m, "schedule", fake_schedule)
    got = cli_exit(capsys, ["run", str(_two_scope_feature(tmp_path)), "--report-dir", str(reports)])
    assert got == Exit(1, "", _TWO_SCOPE_PLAN + _run_started_line(_FIXED_RUN_ID)
                       + _ended_elsewhere_line(_FIXED_RUN_ID, "记录里的状态为 aborted。"))
    run_dir = reports / _FIXED_RUN_ID
    assert (run_dir / "run_state.json").read_bytes() == damaged[0]
    assert sorted(p.name for p in run_dir.iterdir()) == _RUN_DIR_WITHOUT_REPORT


def _end_by_settling(reports: Path, run_id: str) -> None:
    """别处以处置的结束写结束这个 run（带 run 级说明）。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore

    assert LocalRunStore(reports).end_run(run_id, _SETTLED, ended_at=_ENDED_AT) is True


def _end_by_the_last_commit(reports: Path, run_id: str) -> None:
    """别处以终态写记下每个 job，run 随最后一个 job 的终态成为终态（没有 run 级说明）。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore

    store = LocalRunStore(reports)
    jobs = store.load_run_state(run_id).jobs
    assert store.commit_job_states(run_id, [JobState(sid, Status.FAILED) for sid in jobs],
                                   ended_at=_ENDED_AT) is CommitOutcome.ENDED_RUN


@pytest.mark.parametrize("end_it, recorded", [
    (_end_by_settling, _SETTLED_RECORDED),
    (_end_by_the_last_commit, "记录里的状态为 failed。"),
], ids=["settled", "committed"])
def test_run_wrap_up_on_a_well_formed_run_ended_elsewhere_names_the_recorded_status_without_claiming_a_failed_read(
        end_it, recorded, tmp_path, monkeypatch, capsys):
    """收尾的结束写之前别处结束了这个 run（没有 job 判出结果、来路为到期），记录合乎约定：结束写写不成，判断出已结束，照「已被别处结束」
    的出口结束。说明给出记录里的状态与 run 级原因，不说有什么没有读出来；run 没有 run 级说明时（别处以终态写记下每个 job）不留空的
    「原因」。标准输出为空，退出码 1，记录是别处那次写之后的样子，没有报告。"""
    reports = tmp_path / "reports"
    ended: list[bytes] = []

    def fake_schedule(run_meta, engines, sink, opts=None, on_job_complete=None, on_event=None):
        end_it(reports, run_meta.run_id)
        ended.append((reports / run_meta.run_id / "run_state.json").read_bytes())
        return _execution(run_meta, [], stopped_by="deadline")  # 没有 job 判出结果：收尾要做结束写

    monkeypatch.setattr(compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    monkeypatch.setattr(m, "schedule", fake_schedule)
    got = cli_exit(capsys, ["run", str(_two_scope_feature(tmp_path)), "--report-dir", str(reports)])
    assert got == Exit(1, "", _TWO_SCOPE_PLAN + _run_started_line(_FIXED_RUN_ID) + _ended_elsewhere_line(_FIXED_RUN_ID, recorded))
    run_dir = reports / _FIXED_RUN_ID
    assert (run_dir / "run_state.json").read_bytes() == ended[0]
    assert sorted(p.name for p in run_dir.iterdir()) == _RUN_DIR_WITHOUT_REPORT


def test_run_ended_elsewhere_without_a_run_level_reason_names_only_the_recorded_status(tmp_path, monkeypatch, capsys):
    """执行中，别处使 run 成为终态的写没有带 run 级说明（a 判出结果之后，另一个写入方以终态写记下余下的 b，run 随最后一个 job 的终态成为
    终态）：说明里只给记录里的状态，不留一个空的「原因」；之后给出判定明细与 worker 日志（--quiet）的落点。标准输出为空，退出码 1。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore

    reports = tmp_path / "reports"

    def end_it(run_id: str) -> None:
        committed = LocalRunStore(reports).commit_job_states(run_id, [JobState("b", Status.FAILED)], ended_at=_ENDED_AT)
        assert committed == CommitOutcome.ENDED_RUN

    monkeypatch.setattr(compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    monkeypatch.setattr(m, "schedule", _schedule_ended_elsewhere(end_it))
    got = cli_exit(capsys, ["run", str(_two_scope_feature(tmp_path)), "--report-dir", str(reports), "--quiet"])
    run_dir = reports.resolve() / _FIXED_RUN_ID
    assert got == Exit(1, "", _TWO_SCOPE_PLAN + _run_started_line(_FIXED_RUN_ID)
                       + _ended_elsewhere_line(_FIXED_RUN_ID, "记录里的状态为 failed。")
                       + f"判定明细: {(run_dir / 'jobs').as_uri()}\nworker 日志: {(run_dir / 'worker.log').as_uri()}\n")


def test_run_ended_elsewhere_after_an_interrupt_exits_by_signal(tmp_path, monkeypatch, capsys):
    """处理过使用方中断、收尾时又发现 run 已被别处记为已结束：退出码仍按信号取（与中断的规则一致），说明照常给出。"""
    import signal as _signal

    reports = tmp_path / "reports"
    monkeypatch.setattr(compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    monkeypatch.setattr(m, "schedule", _schedule_ended_elsewhere(_end_locally(reports), signum=_signal.SIGTERM))
    got = cli_exit(capsys, ["run", str(_two_scope_feature(tmp_path)), "--report-dir", str(reports)])
    assert got == Exit(143, "", _TWO_SCOPE_PLAN + _run_started_line(_FIXED_RUN_ID) + _FIRST_INTERRUPT_PROMPT
                       + "[core a:event] scope_started\n[core b:event] scope_started\n"
                       + _ended_elsewhere_line(_FIXED_RUN_ID, _SETTLED_RECORDED)
                       + f"判定明细: {(reports.resolve() / _FIXED_RUN_ID / 'jobs').as_uri()}\n")


@pytest.mark.parametrize("run_status_read, recorded", [
    ("readable", "记录里的状态为 aborted。"),
    ("fails", "记录里的状态这一次没有读出来。"),
], ids=["readable", "fails"])
def test_run_ended_elsewhere_exits_by_signal_even_when_the_record_cannot_be_read_back(tmp_path, monkeypatch, capsys,
                                                                                     run_status_read, recorded):
    """处理过使用方中断（SIGTERM）、a 完成之后别处以处置的结束写结束这个 run，b 的执行中的写写不成，停手信号成立；此后读回完整的运行态
    又失败：仍走同一个出口，退出码按信号取 143，标准输出为空，判定明细的落点照常给出，不打回溯。读回失败之后再按 run 级状态读一次：读得
    出时说明只给记录里的状态（没有原因，原因在没有读回的其余部分里），不说有什么没读出来；这一次的读取也失败时写明记录里的状态这一次
    没有读出来。"""
    import signal as _signal

    from gherkai_core.adapters.run_store.local import LocalRunStore

    reports = tmp_path / "reports"
    end_locally = _end_locally(reports)

    def end_it(run_id: str) -> None:
        end_locally(run_id)

        def failing_read(self, rid):
            raise OSError("读取失败")

        monkeypatch.setattr(LocalRunStore, "load_run_state", failing_read)   # 之后的读回失败
        if run_status_read == "fails":
            monkeypatch.setattr(LocalRunStore, "load_run_state_unless_finished", failing_read)

    monkeypatch.setattr(compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    monkeypatch.setattr(m, "schedule", _schedule_ended_elsewhere(end_it, signum=_signal.SIGTERM))
    got = cli_exit(capsys, ["run", str(_two_scope_feature(tmp_path)), "--report-dir", str(reports)])
    jobs_dir = (reports.resolve() / _FIXED_RUN_ID / "jobs").as_uri()
    assert got == Exit(143, "", _TWO_SCOPE_PLAN + _run_started_line(_FIXED_RUN_ID) + _FIRST_INTERRUPT_PROMPT
                       + "[core a:event] scope_started\n[core b:event] scope_started\n"
                       + _ended_elsewhere_line(_FIXED_RUN_ID, recorded) + f"判定明细: {jobs_dir}\n")


def test_run_ended_elsewhere_before_any_job_result_names_no_detail_location(tmp_path, monkeypatch, capsys):
    """别处在第一个 job 开始执行之前结束了这个 run：每个 job 的执行中的写都写不成，前台由此得知 run 已结束，没有存下任何判定明细，
    判定明细的目录没有建出来。stderr 照常说明记录里的状态与原因，不给判定明细的落点（不指向不存在的位置）；stdout 什么都不输出，
    退出码 1。"""
    reports = tmp_path / "reports"
    end_locally = _end_locally(reports)
    inner = _fake_schedule_factory()

    def fake_schedule(run_meta, engines, sink, opts=None, on_job_complete=None, on_event=None):
        end_locally(run_meta.run_id)
        return inner(run_meta, engines, sink, opts, on_job_complete=on_job_complete, on_event=on_event)

    monkeypatch.setattr(compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    monkeypatch.setattr(m, "schedule", fake_schedule)
    got = cli_exit(capsys, ["run", str(_two_scope_feature(tmp_path)), "--report-dir", str(reports)])
    assert not (reports / _FIXED_RUN_ID / "jobs").exists()
    assert got == Exit(1, "", _TWO_SCOPE_PLAN + _run_started_line(_FIXED_RUN_ID)
                       + "[core a:event] scope_started\n[core b:event] scope_started\n"
                       + _ended_elsewhere_line(_FIXED_RUN_ID, _SETTLED_RECORDED))


@pytest.mark.parametrize("signum, expected", [(None, 1), ("SIGTERM", 143)], ids=["no-interrupt", "after-sigterm"])
def test_run_ended_elsewhere_exit_survives_a_failing_look_at_the_details_directory(tmp_path, monkeypatch, capsys, signum,
                                                                                    expected):
    """run 被别处结束的出口里，看判定明细的目录在不在的那一次探测失败（目录已不可访问）：只是少打「判定明细」一行，说明照常给出，
    不打回溯；退出码仍是 1，调度循环处理过 SIGTERM 时仍是 143。"""
    import signal as _signal

    reports = tmp_path / "reports"
    end_locally = _end_locally(reports)
    real_is_dir = Path.is_dir

    def failing_is_dir(self):
        if self.name == "jobs":
            raise PermissionError(13, "Permission denied")
        return real_is_dir(self)

    def end_it(run_id: str) -> None:
        end_locally(run_id)
        monkeypatch.setattr(Path, "is_dir", failing_is_dir)  # 之后对明细目录的探测失败

    monkeypatch.setattr(compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    monkeypatch.setattr(m, "schedule",
                        _schedule_ended_elsewhere(end_it, signum=getattr(_signal, signum) if signum else None))
    got = cli_exit(capsys, ["run", str(_two_scope_feature(tmp_path)), "--report-dir", str(reports)])
    prompt = _FIRST_INTERRUPT_PROMPT if signum else ""
    assert got == Exit(expected, "", _TWO_SCOPE_PLAN + _run_started_line(_FIXED_RUN_ID) + prompt
                       + "[core a:event] scope_started\n[core b:event] scope_started\n"
                       + _ended_elsewhere_line(_FIXED_RUN_ID, _SETTLED_RECORDED))


def test_interrupt_arriving_during_the_wrap_up_does_not_cut_the_output_short(tmp_path, monkeypatch, capsys):
    """`schedule` 返回之后、收尾期间才到的 SIGINT：只置标志的处理器仍在，这次中断不打断结束写、读回运行态、生成报告与输出；全部 job
    已完成，调度循环没有处置过中断，退出码按 run 的状态取。命令结束之后信号的处置恢复原状。"""
    import signal as _signal

    from gherkai_core.persist import RunPersistence

    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    real_finalize = RunPersistence.finalize

    def finalize_after_a_late_interrupt(self, execution):
        _signal.raise_signal(_signal.SIGINT)
        return real_finalize(self, execution)

    monkeypatch.setattr(RunPersistence, "finalize", finalize_after_a_late_interrupt)
    before = _signal.getsignal(_signal.SIGINT)
    reports = tmp_path / "reports"
    rc = m.main(["run", str(_two_scope_feature(tmp_path)), "--report-dir", str(reports), "--json"])
    cap = capsys.readouterr()
    assert rc == 0
    assert json.loads(cap.out)["status"] == "passed"
    [run_dir] = [d for d in reports.iterdir() if d.is_dir()]
    assert (run_dir / "index.html").exists()
    assert _signal.getsignal(_signal.SIGINT) is before


# ---- 前台执行遵守运行期限、服从记录：组合根的注入与到期结束的输出 ----
# 到期时被期限截断的 job 记 aborted，没有启动的 job 由结束写记 skipped 并带到期的说明，run 随之为 aborted（ADR 0054 决策二「各执行方
# 的落实」前台执行条）；run 被别处结束时服从记录（ADR 0054 决策五）。

def test_run_injects_the_wall_clock_and_the_record_into_schedule(tmp_path, monkeypatch, capsys):
    """前台 run 交给调度循环与落库服务的墙钟是组合根写时间戳的同一个读取点 `compose.now`；有记录时，认领、重试之前的读与停手信号由
    这次 run 的落库服务提供，`--no-report` 没有记录、只注入墙钟。"""
    from gherkai_core.persist import RunPersistence

    box = {}
    clocks = []

    def spy_persistence(*a, **kw):
        clocks.append(kw.get("clock"))
        return RunPersistence(*a, **kw)

    monkeypatch.setattr(m, "RunPersistence", spy_persistence)
    monkeypatch.setattr(m, "schedule", _capturing_schedule(Status.PASSED, box))
    assert m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(tmp_path / "reports")]) == 0
    assert box["opts"].wall_clock is compose.now and clocks == [compose.now]
    assert isinstance(box["opts"].record, RunPersistence)
    assert m.main(["run", str(_write_feature(tmp_path)), "--no-report"]) == 0
    assert box["opts"].wall_clock is compose.now and box["opts"].record is None


class _WallClock:
    """可拨的墙钟，替换组合根的 `compose.now`：建 run 的时刻（从而运行期限）、认领时刻与各次比较都取它。"""

    def __init__(self, start):
        self.t = start

    def __call__(self):
        return self.t


class _StopHandle:
    def __init__(self) -> None:
        import threading

        self.stopped = threading.Event()

    def stop(self, grace_period_s: float) -> None:
        self.stopped.set()


class _ScriptedEngine:
    """进程内的假引擎：scope_id → script(job, handle) 给出事件流。`started` 记下被起过的 scope；没有脚本的 scope 被起即抛
    KeyError（按起 worker 失败记 error），用例据此看出不该启动的 job 是否被启动了。"""

    def __init__(self, scripts) -> None:
        self.scripts = scripts
        self.started: list[str] = []

    def run_scope(self, job):
        self.started.append(job.scope_id)
        handle = _StopHandle()
        return handle, self.scripts[job.scope_id](job, handle)


def _real_schedule_with(monkeypatch, engine, *, before=None):
    """真 schedule、假引擎：两个引擎名都解析到 engine。before(run_meta) 在调度开始之前调用（拨墙钟或记下 run_id）。"""
    real = m.schedule
    monkeypatch.setattr(m.compose, "build_engines", lambda **kw: {"novaact": engine, "midscene": engine})

    def wrapped(run_meta, *a, **kw):
        if before is not None:
            before(run_meta)
        return real(run_meta, *a, **kw)

    monkeypatch.setattr(m, "schedule", wrapped)


_T0 = __import__("datetime").datetime(2026, 11, 15, tzinfo=__import__("datetime").timezone.utc)


def _deadline_mid_run(monkeypatch):
    """两个 scope（a、b）、并发 1，执行中途到达运行期限。期限是建 run 的时刻加 900 秒、再加两个 job 各自的预算 300 秒与尾段
    2 × 150 + 10 秒，即 T0 + 2120 秒（停止宽限取假 worker 自报的 150 秒）。调度开始时墙钟拨到 T0 + 1900：认领 a 的时刻加预算晚于期限，
    a 的截止时刻就是期限；a 起来之后墙钟越过期限，a 按超时停下，b 起 worker 之前已过停止启动的时刻（期限减 60 秒），不启动。
    返回（墙钟，引擎）。"""
    from datetime import timedelta

    from gherkai_core.model import ScenarioStarted, ScopeStarted

    clock = _WallClock(_T0)
    monkeypatch.setattr(m.compose, "now", clock)

    def script_a(job, handle):
        yield ScopeStarted(scope_id=job.scope_id)
        clock.t = _T0 + timedelta(seconds=2121)
        yield ScenarioStarted(scenario_id=job.scenarios[0].id)  # 越过期限之后的第一个事件：调度循环据此停下 a
        handle.stopped.wait(5)

    engine = _ScriptedEngine({"a": script_a})
    _real_schedule_with(monkeypatch, engine, before=lambda meta: setattr(clock, "t", _T0 + timedelta(seconds=1900)))
    return clock, engine


_PAST_DEADLINE = RUN_ENDINGS["deadline"]  # 执行方自己到期的结束写那一行


@pytest.mark.parametrize("flags", [[], ["--json"]], ids=["text", "json"])
def test_run_past_the_deadline_ends_as_aborted_with_the_run_message(tmp_path, monkeypatch, capsys, flags):
    """执行中途到达运行期限（真 schedule、真本机存储）：执行中的 a 被期限截断、记 aborted（说明是期限那一句、没有归因），排队的 b 不启动，
    由结束写记 skipped 并带到期的说明，run 随之为 aborted 并带 run 级说明；记录、报告与 stdout 都是这一份，退出码 1。b 没有判定明细；
    文本汇总与报告把它排在 a 之后、给出状态与说明，`--json` 的 jobs[] 按运行定义的次序列出两个 job。认领时刻随认领写下，之后两次 job
    状态写都保留它。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore
    from gherkai_core.project import DEADLINE_TIMEOUT_MESSAGE
    from gherkai_core.serialize import instant_to_iso
    from datetime import timedelta

    _clock, engine = _deadline_mid_run(monkeypatch)
    reports = tmp_path / "reports"
    rc = m.main(["run", str(_two_scope_feature(tmp_path)), "--report-dir", str(reports), "--max-concurrency", "1", *flags])
    cap = capsys.readouterr()
    assert rc == 1 and engine.started == ["a"], cap.err
    [run_dir] = [d for d in reports.iterdir() if d.is_dir()]
    state = LocalRunStore(reports).load_run_state(run_dir.name)
    assert (state.status, state.message) == (Status.ABORTED, _PAST_DEADLINE.run_message)
    assert {sid: (js.status, js.message) for sid, js in state.jobs.items()} == {
        "a": (Status.ABORTED, None), "b": (Status.SKIPPED, _PAST_DEADLINE.skipped_message)}
    assert state.jobs["a"].claimed_at == instant_to_iso(_T0 + timedelta(seconds=1900)) and state.jobs["b"].claimed_at is None
    assert state.claim_count == 1
    # a 的终态点名了它的明细，那也是明细目录里唯一的一份；b 由结束写结束，不点名
    assert state.jobs["b"].result_id is None and _detail_files(run_dir) == [state.jobs["a"].result_id]
    _rs, result_store, _rp, _mk = compose.build_local_stores(report_dir=str(reports))
    jr = result_store.load_job_result(run_dir.name, state.jobs["a"].result_id)
    assert (jr.scope_id, jr.status, jr.error_type, jr.message) == ("a", Status.ABORTED, None, DEADLINE_TIMEOUT_MESSAGE)
    page = (run_dir / "index.html").read_text(encoding="utf-8")
    assert f"说明: {_PAST_DEADLINE.run_message}" in page and "<code>b</code> <b>skipped</b>" in page
    assert _PAST_DEADLINE.skipped_message in page
    if flags:
        doc = json.loads(cap.out)
        assert (doc["status"], doc["message"]) == ("aborted", _PAST_DEADLINE.run_message)
        assert [(j["scope_id"], j["status"]) for j in doc["jobs"]] == [("a", "aborted"), ("b", "skipped")]
        assert doc["jobs"][1] == {"scope_id": "b", "status": "skipped", "message": _PAST_DEADLINE.skipped_message}
        assert doc["jobs"][0]["error_type"] is None and doc["jobs"][0]["message"] == DEADLINE_TIMEOUT_MESSAGE
        assert doc["run_meta"]["deadline_at"] == instant_to_iso(_T0 + timedelta(seconds=2120))
    else:
        assert "总状态: aborted" in cap.out and f"说明: {_PAST_DEADLINE.run_message}" in cap.out
        assert f"job 'a': aborted  ({DEADLINE_TIMEOUT_MESSAGE})" in cap.out
        assert f"job 'b': skipped  ({_PAST_DEADLINE.skipped_message})" in cap.out
    assert "报告: " in cap.err


def test_run_no_report_obeys_the_deadline_and_shows_it_only_in_the_result(tmp_path, monkeypatch, capsys):
    """`--no-report` 没有记录、没有认领：同样在期限停下执行中的 job、不启动排队的 job；结果按同一套规则在内存里算出（a aborted、
    b skipped 加到期的说明、run aborted 加 run 级说明），与有记录时相同，什么都不落盘，退出码 1。"""
    _clock, engine = _deadline_mid_run(monkeypatch)
    monkeypatch.setattr(m.compose, "build_local_stores", lambda **kw: pytest.fail("--no-report 不该装配任何 store"))
    reports = tmp_path / "reports"
    rc = m.main(["run", str(_two_scope_feature(tmp_path)), "--no-report", "--report-dir", str(reports),
                 "--max-concurrency", "1", "--json"])
    doc = json.loads(capsys.readouterr().out)
    assert rc == 1 and engine.started == ["a"] and not reports.exists()
    assert (doc["status"], doc["message"]) == ("aborted", _PAST_DEADLINE.run_message) and "artifacts" not in doc
    assert [(j["scope_id"], j["status"]) for j in doc["jobs"]] == [("a", "aborted"), ("b", "skipped")]
    assert doc["jobs"][0]["error_type"] is None
    assert doc["jobs"][1] == {"scope_id": "b", "status": "skipped", "message": _PAST_DEADLINE.skipped_message}


def test_run_past_the_deadline_after_an_interrupt_exits_by_signal(tmp_path, monkeypatch, capsys):
    """到期之后又处理过使用方中断：没有启动的 job 由到期那一行的结束写记下（来路取最先登记的那一条），记录与输出都是这一份，
    退出码按信号取。"""
    import signal as _signal

    from gherkai_core.adapters.run_store.local import LocalRunStore

    def fake_schedule(run_meta, engines, sink, opts=None, on_job_complete=None, on_event=None):
        _signal.raise_signal(_signal.SIGINT)
        assert opts.interrupt() == 1
        opts.on_interrupt(1)
        first = JobResult(job=run_meta.jobs[0], status=Status.ERROR, error_type="timeout", message="job 超时")
        on_job_complete(first)
        return _execution(run_meta, [first], stopped_by="deadline")

    monkeypatch.setattr(m, "schedule", fake_schedule)
    reports = tmp_path / "reports"
    assert m.main(["run", str(_two_scope_feature(tmp_path)), "--report-dir", str(reports)]) == 130
    out = capsys.readouterr().out
    assert f"说明: {_PAST_DEADLINE.run_message}" in out and f"job 'b': skipped  ({_PAST_DEADLINE.skipped_message})" in out
    [run_dir] = [d for d in reports.iterdir() if d.is_dir()]
    state = LocalRunStore(reports).load_run_state(run_dir.name)
    assert (state.status, state.message, state.jobs["b"].status) == (Status.ERROR, _PAST_DEADLINE.run_message, Status.SKIPPED)


def test_run_stops_when_another_writer_ends_the_run_mid_execution(tmp_path, monkeypatch, capsys):
    """真 schedule、真本机存储：a 执行中另一个写入方以结束写结束了这个 run（a 记 aborted、b 记 skipped，各带处置那一行的说明）。
    a 的下一次 job 状态写得知 run 已结束，调度循环停下 a、b 不启动；a 停下之后的结果不存明细、不写终态，记录保持那次结束写的结果；
    收尾不覆盖记录、不生成报告，stdout 为空，退出码 1。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore
    from gherkai_core.model import ScopeStarted

    reports = tmp_path / "reports"
    box = {}

    def script_a(job, handle):
        assert LocalRunStore(reports).end_run(box["run_id"], _SETTLED, ended_at=_ENDED_AT) is True
        yield ScopeStarted(scope_id=job.scope_id)  # 这次 job 状态写落在 run 已结束之后
        handle.stopped.wait(5)

    engine = _ScriptedEngine({"a": script_a})
    monkeypatch.setattr(compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    _real_schedule_with(monkeypatch, engine, before=lambda meta: box.update(run_id=meta.run_id))
    got = cli_exit(capsys, ["run", str(_two_scope_feature(tmp_path)), "--report-dir", str(reports), "--max-concurrency", "1",
                            "--json"])
    assert got == Exit(1, "", _TWO_SCOPE_PLAN + _run_started_line(_FIXED_RUN_ID, max_concurrency=1)
                       + "[core a:event] scope_started\n"
                       + _ended_elsewhere_line(_FIXED_RUN_ID, _SETTLED_RECORDED))
    assert engine.started == ["a"]
    state = LocalRunStore(reports).load_run_state(box["run_id"])
    assert (state.status, state.message, state.ended_at) == (Status.ABORTED, _SETTLED.run_message, _ENDED_AT)
    assert {sid: (js.status, js.message) for sid, js in state.jobs.items()} == {
        "a": (Status.ABORTED, _SETTLED.aborted_message), "b": (Status.SKIPPED, _SETTLED.skipped_message)}
    assert all(js.result_id is None for js in state.jobs.values()) and _detail_files(reports / box["run_id"]) == []
    assert not (reports / box["run_id"] / "index.html").exists()


def _three_scope_feature(tmp_path: Path) -> Path:
    feat = tmp_path / "three.feature"
    feat.write_text(
        "Feature: F\n"
        "  @scope:a\n  Scenario: sa\n    When \"x\"\n"
        "  @scope:b\n  Scenario: sb\n    When \"y\"\n"
        "  @scope:c\n  Scenario: sc\n    When \"z\"\n",
        encoding="utf-8",
    )
    return feat


def test_run_json_lists_every_job_in_definition_order_after_fail_fast(tmp_path, monkeypatch, capsys):
    """真 schedule、真本机存储，fail-fast、并发 1：a 起 worker 失败记 error，b、c 没有启动，由 fail-fast 那一行的结束写记 skipped；
    `--json` 的 jobs[] 按运行定义的次序列出全部 job（ADR 0041 决策三），没有判定明细的项只有 scope_id、status 与 message；
    判定明细只有 a 一份，退出码 1。"""
    fail_fast = RUN_ENDINGS["fail-fast"]
    engine = _ScriptedEngine({})  # 没有脚本：每个被起的 scope 都按起 worker 失败记 error
    _real_schedule_with(monkeypatch, engine)
    reports = tmp_path / "reports"
    rc = m.main(["run", str(_three_scope_feature(tmp_path)), "--report-dir", str(reports), "--max-concurrency", "1",
                 "--fail-fast", "--json"])
    cap = capsys.readouterr()
    assert rc == 1 and engine.started == ["a"], cap.err
    doc = json.loads(cap.out)
    assert (doc["status"], doc["message"]) == ("error", fail_fast.run_message)
    assert [(j["scope_id"], j["status"]) for j in doc["jobs"]] == [("a", "error"), ("b", "skipped"), ("c", "skipped")]
    assert doc["jobs"][1:] == [{"scope_id": sid, "status": "skipped", "message": fail_fast.skipped_message} for sid in ("b", "c")]
    from gherkai_core.adapters.run_store.local import LocalRunStore
    [run_dir] = [d for d in reports.iterdir() if d.is_dir()]
    state = LocalRunStore(reports).load_run_state(run_dir.name)
    assert [sid for sid, js in state.jobs.items() if js.result_id is not None] == ["a"]
    assert _detail_files(run_dir) == [state.jobs["a"].result_id]


def test_run_exit_code_and_output_take_the_run_status_from_the_record(tmp_path, monkeypatch, capsys):
    """退出码与输出里的 run 状态取自记录（ADR 0031 决定五「数据源」）：判出结果的 job 全部通过，而另一个 job 因到期没有启动、由结束写
    记 skipped，记录里的 run 为 aborted，退出码 1。`--no-report` 没有记录，按同一套规则在内存里算出，JSON 里 run 与各 job 的状态、
    说明与有记录时相同。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore

    def fake_schedule(run_meta, engines, sink, opts=None, on_job_complete=None, on_event=None):
        first = JobResult(job=run_meta.jobs[0], status=Status.PASSED)
        if on_job_complete is not None:
            on_job_complete(first)
        return _execution(run_meta, [first], stopped_by="deadline")

    monkeypatch.setattr(m, "schedule", fake_schedule)
    feat = str(_two_scope_feature(tmp_path))
    reports = tmp_path / "reports"
    assert m.main(["run", feat, "--report-dir", str(reports), "--json"]) == 1
    recorded = json.loads(capsys.readouterr().out)
    [run_dir] = [d for d in reports.iterdir() if d.is_dir()]
    assert recorded["status"] == LocalRunStore(reports).load_run_state(run_dir.name).status.value == "aborted"
    assert m.main(["run", feat, "--no-report", "--json"]) == 1
    in_memory = json.loads(capsys.readouterr().out)

    def outcome(doc):
        return doc["status"], doc["message"], [(j["scope_id"], j["status"], j.get("message")) for j in doc["jobs"]]

    assert outcome(in_memory) == outcome(recorded) == (
        "aborted", _PAST_DEADLINE.run_message, [("a", "passed", None), ("b", "skipped", _PAST_DEADLINE.skipped_message)])


def _disk_full(*_a, **_kw):
    raise OSError(28, "No space left on device")


def _no_wait_save_retry(monkeypatch) -> list[float]:
    """本机推进器的判定存储照组合根的装配（本机文件存储外面套保存失败的退避重试），只把等待换成不真等待、记下秒数；返回记下的等待。
    磁盘写不进的用例因此不必真等 1、2、4 秒。"""
    from gherkai_core.adapters.result_store.local import LocalResultStore
    from gherkai_core.adapters.result_store.retrying import RetryingResultStore

    waits: list[float] = []
    monkeypatch.setattr(m.compose, "local_result_store",
                        lambda root: RetryingResultStore(LocalResultStore(root), sleep=waits.append))
    return waits


def test_run_storage_failure_mid_run_gives_one_sentence_and_exits_nonzero(tmp_path, monkeypatch, capsys):
    """运行期落库失败（保存判定明细时磁盘一直写不进，ADR 0030 决定七）：保存按 1、2、4 秒退避重试，四次都用同一个标识，仍失败才放弃；
    不打回溯，stderr 一句说明（发生了什么、记录在哪里、怎么办），stdout 为空（`--json` 也是），退出码 1；这个 job 在记录里留在
    running、不点名，没有存下任何明细，不生成报告。"""
    from gherkai_core.adapters.result_store.local import LocalResultStore
    from gherkai_core.adapters.run_store.local import LocalRunStore

    waits = _no_wait_save_retry(monkeypatch)
    attempts: list[str] = []

    def disk_full(self, run_id, result_id, job):
        attempts.append(result_id)
        _disk_full()

    monkeypatch.setattr(LocalResultStore, "save_job_result", disk_full)
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    reports = tmp_path / "reports"
    rc = m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(reports), "--json"])
    cap = capsys.readouterr()
    assert rc == 1 and cap.out == "" and "Traceback" not in cap.err
    assert waits == [1.0, 2.0, 4.0] and len(attempts) == 4 and len(set(attempts)) == 1
    [run_dir] = [d for d in reports.iterdir() if d.is_dir()]
    run_id = run_dir.name
    assert f"run {run_id} 读写本机的运行记录失败，执行已停止，没有输出汇总：" in cap.err and "No space left on device" in cap.err
    assert f"记录在 {run_dir.resolve()}" in cap.err and f"gherkai status {run_id} --backend local --report-dir {reports}" in cap.err
    assert "磁盘的剩余空间与读写权限" in cap.err and "然后重新执行" in cap.err and "不必重新执行" not in cap.err
    state = LocalRunStore(reports).load_run_state(run_id)
    assert state.status == Status.RUNNING and [(js.status, js.result_id) for js in state.jobs.values()] == [(Status.RUNNING, None)]
    assert _detail_files(run_dir) == [] and not (run_dir / "index.html").exists()


def test_run_records_the_job_after_one_failed_save_and_names_the_retried_detail(tmp_path, monkeypatch, capsys, caplog):
    """保存判定明细失败一次（磁盘一时写不进）：留一条警告，等 1 秒后用同一个标识再存一次即成，run 照常通过、退出码 0；终态点名的
    就是重试所用的标识，明细目录里只有这一份，`--json` 的结果出自读回的那一份。"""
    import logging

    from gherkai_core.adapters.result_store.local import LocalResultStore
    from gherkai_core.adapters.run_store.local import LocalRunStore

    waits = _no_wait_save_retry(monkeypatch)
    attempts: list[str] = []
    real_save = LocalResultStore.save_job_result

    def fail_once(self, run_id, result_id, job):
        attempts.append(result_id)
        if len(attempts) == 1:
            _disk_full()
        real_save(self, run_id, result_id, job)

    monkeypatch.setattr(LocalResultStore, "save_job_result", fail_once)
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    reports = tmp_path / "reports"
    with caplog.at_level(logging.WARNING):
        rc = m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(reports), "--json"])
    cap = capsys.readouterr()
    assert rc == 0 and json.loads(cap.out)["status"] == "passed", cap.err
    assert waits == [1.0] and len(attempts) == 2 and attempts[0] == attempts[1]
    assert [r.levelno for r in caplog.records if r.name.endswith("result_store.retrying")] == [logging.WARNING]
    [run_dir] = [d for d in reports.iterdir() if d.is_dir()]
    [js] = LocalRunStore(reports).load_run_state(run_dir.name).jobs.values()
    assert (js.status, js.result_id) == (Status.PASSED, attempts[0])
    assert _detail_files(run_dir) == [attempts[0]]


def test_run_storage_failure_after_an_interrupt_exits_by_signal(tmp_path, monkeypatch, capsys):
    """处理过使用方中断之后遇到运行期落库失败：说明照常给出，退出码仍按信号取（SIGTERM 为 143）。"""
    import signal as _signal

    from gherkai_core.adapters.result_store.local import LocalResultStore

    inner = _fake_schedule_factory()

    def fake_schedule(run_meta, engines, sink, opts=None, on_job_complete=None, on_event=None):
        _signal.raise_signal(_signal.SIGTERM)
        opts.on_interrupt(1)
        return inner(run_meta, engines, sink, opts, on_job_complete=on_job_complete, on_event=on_event)

    waits = _no_wait_save_retry(monkeypatch)
    monkeypatch.setattr(LocalResultStore, "save_job_result", _disk_full)
    monkeypatch.setattr(m, "schedule", fake_schedule)
    rc = m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(tmp_path / "reports")])
    cap = capsys.readouterr()
    assert rc == 143 and cap.out == "" and "读写本机的运行记录失败" in cap.err and "Traceback" not in cap.err
    assert waits == [1.0, 2.0, 4.0]  # 处理过中断也照常重试完（处理器只记标志）


def test_run_interrupt_during_a_save_retry_that_fails_exits_by_the_storage_failure(tmp_path, monkeypatch, capsys):
    """保存明细的退避重试期间收到中断、重试仍用尽：调度循环没有机会处置这次中断（存储异常从落库回调冒出 schedule，这一点由 core
    的 schedule 测试核对），CLI 不打中断提示，退出码按运行期落库失败取 1、不按信号取（ADR 0030 决定三「前台在锁内重试」条的代价）。
    先后由构造固定：信号在第一次保存尝试里发出。"""
    import signal as _signal

    from gherkai_core.adapters.result_store.local import LocalResultStore

    attempts: list[str] = []

    def signal_then_disk_full(self, run_id, result_id, job):
        attempts.append(result_id)
        if len(attempts) == 1:
            _signal.raise_signal(_signal.SIGINT)
        _disk_full()

    waits = _no_wait_save_retry(monkeypatch)
    monkeypatch.setattr(LocalResultStore, "save_job_result", signal_then_disk_full)
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())  # 像真 schedule 一样：落库回调抛出时不调 on_interrupt
    rc = m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(tmp_path / "reports")])
    cap = capsys.readouterr()
    assert rc == 1 and cap.out == "" and "Traceback" not in cap.err
    assert "读写本机的运行记录失败" in cap.err and "收到中断信号" not in cap.err
    assert waits == [1.0, 2.0, 4.0] and len(attempts) == 4  # 中断不打断重试（处理器只记标志）


def test_run_named_detail_missing_at_wrap_up_takes_the_storage_failure_exit(tmp_path, monkeypatch, capsys):
    """本进程的终态写使 run 成为终态之后，收尾按运行态点名的标识读回明细，那一份却读不到（存放处被外部删改）：按记录残缺处理，与读回
    运行态失败同一出口（一句说明、不打回溯、stdout 为空、退出码 1），说明里写明是哪个 job 的明细读不到、记录已是最终状态、不必重新
    执行；不把这个 job 当作没有明细来输出汇总，也不生成报告。"""
    from gherkai_core.adapters.result_store.local import LocalResultStore
    from gherkai_core.adapters.run_store.local import LocalRunStore

    monkeypatch.setattr(LocalResultStore, "load_job_result", lambda self, run_id, result_id: None)
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    reports = tmp_path / "reports"
    rc = m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(reports), "--json"])
    cap = capsys.readouterr()
    assert rc == 1 and cap.out == "" and "Traceback" not in cap.err
    [run_dir] = [d for d in reports.iterdir() if d.is_dir()]
    run_id = run_dir.name
    [js] = LocalRunStore(reports).load_run_state(run_id).jobs.values()
    assert js.status == Status.PASSED and js.result_id is not None
    assert f"run {run_id} 已结束，结果已写进本机的运行记录，但读回运行记录失败" in cap.err
    assert f"job {js.scope_id} 的判定明细读不到" in cap.err and "不必重新执行" in cap.err
    assert not (run_dir / "index.html").exists()


def test_run_read_back_failure_after_the_run_ended_takes_the_storage_failure_exit(tmp_path, monkeypatch, capsys):
    """本进程的终态写使 run 成为终态之后，为组装汇总而读运行态失败：这次读不在报告的失败隔离之内，与运行期落库失败同一出口
    （一句说明、不打回溯、stdout 为空、退出码 1），不生成报告；记录已是终态。说明与执行中途的失败不同：写明记录已是最终状态、
    用 status 查看、不必重新执行，不说执行中的 job 仍为 running。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore

    real_read = LocalRunStore.load_run_state
    monkeypatch.setattr(LocalRunStore, "load_run_state", _disk_full)
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    reports = tmp_path / "reports"
    rc = m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(reports)])
    cap = capsys.readouterr()
    assert rc == 1 and cap.out == "" and "Traceback" not in cap.err
    [run_dir] = [d for d in reports.iterdir() if d.is_dir()]
    run_id = run_dir.name
    assert f"run {run_id} 已结束，结果已写进本机的运行记录，但读回运行记录失败，没有输出汇总，也没有生成报告：" in cap.err
    assert "No space left on device" in cap.err and f"记录在 {run_dir.resolve()}，已是这个 run 的最终状态" in cap.err
    assert f"gherkai status {run_id} --backend local --report-dir {reports}" in cap.err and "不必重新执行" in cap.err
    assert "仍为 running" not in cap.err and "然后重新执行" not in cap.err
    assert real_read(LocalRunStore(reports), run_id).status == Status.PASSED
    assert not (run_dir / "index.html").exists()


def test_no_report_skips_persistence_entirely(tmp_path, monkeypatch, capsys):
    # --no-report：persistence=None，store 装配一次都不该被调（零落盘运行路径）
    constructed = {"n": 0}
    def boom(**kwargs):
        constructed["n"] += 1
        raise AssertionError("--no-report 不该装配任何 store")
    monkeypatch.setattr(m.compose, "build_local_stores", boom)
    monkeypatch.setattr(m.compose, "build_cloud_stores", boom)
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    rc = m.main(["run", str(_write_feature(tmp_path)), "--no-report"])
    assert rc == 0
    assert constructed["n"] == 0


def test_run_state_shows_running_then_final(tmp_path, monkeypatch, capsys):
    # 实时写真效果（用真 LocalRunStore）：ScopeStarted 刷 RUNNING + 血缘随首事件落。
    # fake schedule 先发 ScopeStarted（带 session_id）→ persistence 刷 RUNNING；再 on_job_complete 刷终态。
    from gherkai_core.model import ScopeStarted
    from gherkai_core.adapters.run_store.local import LocalRunStore

    def fake_schedule(run_meta, engines, sink, opts=None, on_job_complete=None, on_event=None):
        results = []
        for j in run_meta.jobs:
            ev = ScopeStarted(scope_id=j.scope_id, session_id="sess-xyz")
            sink(j, ev)
            if on_event:
                on_event(j, ev)  # 旁路观察者：persistence 刷 RUNNING + 血缘
            jr = JobResult(job=j, status=Status.PASSED, session_id="sess-xyz")
            results.append(jr)
            if on_job_complete:
                on_job_complete(jr)
        return _execution(run_meta, results)

    monkeypatch.setattr(m, "schedule", fake_schedule)
    report_dir = tmp_path / "r"
    rc = m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(report_dir), "--quiet"])
    assert rc == 0
    # 落库后读 run_state：终态 passed，血缘已落（首事件即捕获）
    run_dir = next((report_dir).iterdir())
    state = LocalRunStore(report_dir).load_run_state(run_dir.name)
    assert state is not None and state.status == Status.PASSED
    js = next(iter(state.jobs.values()))
    assert js.status == Status.PASSED and js.session_id == "sess-xyz"


def test_run_wires_artifact_dirs_to_build_engines(tmp_path, monkeypatch, capsys):
    # fail-fast 护栏（ADR 0027 产物归位）：固定住 __main__ 把两引擎产物落点算成 <report_dir>/<run_id>/<engine-dir>
    # 并传给 build_engines。防止将来改坏 __main__ 那几行接线（否则产物落错地方，只有在真实 AWS 上运行才发现）。
    box = {}
    real_build = m.compose.build_engines

    def spy_build(**kwargs):
        box["kwargs"] = kwargs
        return real_build(run_id=kwargs["run_id"], cli_version=kwargs["cli_version"])  # 只转发必给的 run id、不带落点：拿真 engines（cmd 正确），落点断言看 box

    monkeypatch.setattr(m.compose, "build_engines", spy_build)
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    report_dir = tmp_path / "reports"
    rc = m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(report_dir)])
    assert rc == 0

    nova = box["kwargs"]["nova_logs_dir"]
    mid = box["kwargs"]["midscene_run_dir"]
    # 落点是 <report_dir 绝对化>/<run_id>/<engine 子目录>，两引擎对称、run_id 一致
    assert nova is not None and mid is not None
    assert str(nova).endswith("/nova-trajectories") and str(mid).endswith("/midscene-run")
    assert Path(nova).parent == Path(mid).parent          # 同一 <report_dir>/<run_id> 下
    assert Path(mid).parent.parent == report_dir.resolve()  # 绝对化的 report_dir（避 worker cwd 歧义）
    # 本 run 的 id 一并交给 build_engines（经 env RUN_ID 注给 worker，编码会话名的 run 段，ADR 0024「run_id + scope_id 注入
    # worker」条）：与落点目录名同一个值。缺了它两个 worker 都在建会话前以 1 退出，本机后端的每个 run 都失败。
    assert box["kwargs"]["run_id"] == Path(mid).parent.name


def test_no_report_disables_artifacts_instead_of_tempdir(tmp_path, monkeypatch):
    """`--no-report` 即真不生成（ADR 0037 决策 3）：不注入任何落点、并以 no_artifacts 告知 worker 不产生/不上报
    引擎原生产物——而不是「落系统临时目录」（曾如此、被否）。"""
    box = {}
    real_build = m.compose.build_engines

    def spy_build(**kwargs):
        box.update(kwargs)
        return real_build(run_id=kwargs["run_id"], cli_version=kwargs["cli_version"])

    monkeypatch.setattr(m.compose, "build_engines", spy_build)
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    m.main(["run", str(_write_feature(tmp_path)), "--no-report"])
    assert box["nova_logs_dir"] is None and box["midscene_run_dir"] is None
    assert box["no_artifacts"] is True
    assert box["run_id"]  # 不落库也照传 run id：会话名的 run 段与是否生成报告无关


def test_report_run_passes_absolute_artifact_dirs_and_no_flag(tmp_path, monkeypatch):
    """对照：默认归集方式落 <report_dir>/<run_id>/ 下的绝对路径、no_artifacts=False。"""
    box = {}
    real_build = m.compose.build_engines

    def spy_build(**kwargs):
        box.update(kwargs)
        return real_build(run_id=kwargs["run_id"], cli_version=kwargs["cli_version"])

    monkeypatch.setattr(m.compose, "build_engines", spy_build)
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(tmp_path / "reports")])
    nova, mid = Path(box["nova_logs_dir"]), Path(box["midscene_run_dir"])
    assert nova.is_absolute() and nova.parent == mid.parent and nova.parent.parent == (tmp_path / "reports").resolve()
    assert box["no_artifacts"] is False


# ---- _render_status：local/cloud 共享的渲染+提示+退出码（两路一致）----
def _mk_state(status):
    from gherkai_core.model import RunState, JobState
    return RunState(run_id="r", status=status,
                    jobs={"a": JobState("a", status)}, high_water_mark=0)


def _args(wait=False, json_=False):
    from types import SimpleNamespace
    return SimpleNamespace(wait=wait, json=json_, run_id="r")


_LOCS = {"report_index": "file:///tmp/x/r/index.html", "run_meta": "file:///tmp/x/r/run_meta.json",
         "run_state": "file:///tmp/x/r/run_state.json", "jobs_dir": "file:///tmp/x/r/jobs"}


def test_render_status_prints_the_given_hint_only_without_wait_and_json(capsys):
    """调用方算好的提示只在不带 --wait、不是 --json 时打到 stderr；它不改变 stdout 与退出码。不给提示时什么都不打。"""
    hint = "提示：这是调用方算好的一句"
    rc = m._render_status(_mk_state(Status.PENDING), _args(), hint=hint, locations=_LOCS)
    cap = capsys.readouterr()
    assert rc == 0 and cap.err.splitlines() == [hint] and cap.out.splitlines()[0] == "run r: pending"
    for args in (_args(wait=True), _args(json_=True)):
        assert m._render_status(_mk_state(Status.PENDING), args, hint=hint, locations=_LOCS) == 0
        assert hint not in capsys.readouterr().err
    assert m._render_status(_mk_state(Status.PENDING), _args(), locations=_LOCS) == 0
    assert capsys.readouterr().err == ""


def test_render_status_running_no_hint(capsys):
    """running、不给提示 → stderr 为空（未结束不打产物位置）。退出码 0。"""
    rc = m._render_status(_mk_state(Status.RUNNING), _args(), locations=_LOCS)
    assert capsys.readouterr().err == ""
    assert rc == 0


def test_render_status_terminal_no_hint_and_exitcode(capsys):
    """终态：passed→0、其余终态→1（含派生终态 skipped/aborted）。"""
    assert m._render_status(_mk_state(Status.PASSED), _args(), locations=_LOCS) == 0
    assert m._render_status(_mk_state(Status.FAILED), _args(), locations=_LOCS) == 1
    assert m._render_status(_mk_state(Status.ERROR), _args(), locations=_LOCS) == 1
    assert m._render_status(_mk_state(Status.SKIPPED), _args(), locations=_LOCS) == 1
    assert m._render_status(_mk_state(Status.ABORTED), _args(), locations=_LOCS) == 1
    assert "提示" not in capsys.readouterr().err


def test_terminal_status_consumers_use_core_single_source():
    """终态真源不漂移（ADR 0031 决定一·补末条）：消费方全引 `gherkai_core.model.TERMINAL_STATUSES`、不各写白名单。隧道守护进程
    的轮询不自己判终态，按 core 的读法（`RunStore.load_run_state_unless_finished`）读出的 `RunStateRead.finished` 判断，那里用的
    同是这一份。

    跨 core/cli/gherkai 三栈的结构性护栏（cli 是唯一同时看得见三者的层）——曾有两份逐字副本，
    新增终态漏改哪份、那份就永远判不到终态（`status --wait` 无限轮询 / 隧道守护进程要等到期限加 300 秒才关闭隧道）。
    """
    from pathlib import Path

    from gherkai_core.model import TERMINAL_STATUSES
    from gherkai_runtime import tunnel_host

    assert m.TERMINAL_STATUSES is TERMINAL_STATUSES
    for mod in (m, tunnel_host):
        src = Path(mod.__file__).read_text(encoding="utf-8")
        # 白名单副本的字面特征（正列终态集）——出现即回归
        assert "Status.PASSED, Status.FAILED" not in src, f"{mod.__name__} 又正列了一份终态白名单"


def test_render_status_shows_run_level_message_in_text_and_json(capsys):
    """run 级消息（ADR 0037 决策 7）：文本在状态行下多一行、--json 多一个键；没有消息时两处都没有。退出码不变（error 仍 1）。"""
    from gherkai_core.model import RunState
    from gherkai_core.run_status import DEFINITION_CONTRACT_REASON
    told = RunState(run_id="r", status=Status.ERROR, jobs={}, message=DEFINITION_CONTRACT_REASON)
    assert m._render_status(told, _args(), locations=_LOCS) == 1
    out = capsys.readouterr().out
    assert out.splitlines()[0] == "run r: error" and f"message={DEFINITION_CONTRACT_REASON}" in out
    assert m._render_status(told, _args(json_=True), locations=_LOCS) == 1
    assert json.loads(capsys.readouterr().out)["message"] == told.message
    assert m._render_status(_mk_state(Status.ERROR), _args(json_=True), locations=_LOCS) == 1
    assert "message" not in json.loads(capsys.readouterr().out)


def test_render_status_json_no_hint(capsys):
    """--json（机读）：给了提示也不打，stderr 为空，stdout 是可解析 JSON。"""
    m._render_status(_mk_state(Status.PENDING), _args(json_=True), hint="提示：x", locations=_LOCS)
    cap = capsys.readouterr()
    assert cap.err == ""
    json.loads(cap.out)  # stdout 是纯 JSON


# ---- list-deterministic（ADR 0036）：按引擎查询确定性能力清单 ----

def test_list_deterministic_text_and_json(monkeypatch, capsys):
    """清单取自能力自述对象的 deterministic_steps 键（ADR 0036「5.」「加键不加入口」），文本与 --json 的形状
    逐字不变——自述对象的其它键（下限/身份位）**不得**漏进输出。"""
    entries = [{"pattern": 'p "(?P<x>[^"]+)"', "description": "断言某事", "example": 'Then p "v"'},
               {"pattern": "^nav$", "description": "只在动作关键字下", "example": "Given nav", "keywords": ["Given", "When"]},
               {"pattern": "^all$", "description": "三个关键字都声明", "example": "Then all", "keywords": ["Given", "When", "Then"]}]
    calls = []
    monkeypatch.setattr(m.compose, "query_capabilities",
                        lambda engine, *, cli_version, steps_dir=None, timeout_s=60.0: calls.append(engine) or
                        {"schema_version": 2, "engine": engine, "min_grace_s": 150.0, "model_id": "qwen.qwen3-vl-235b-a22b",
                         "targets": [{"device": "desktop", "ui_kinds": ["web"]}], "deterministic_steps": entries})
    assert m.main(["list-deterministic", "--engine", "midscene"]) == 0
    out = capsys.readouterr().out
    assert "断言某事" in out and 'Then p "v"' in out and calls == ["midscene"]
    assert "关键字" in out and "任意" in out  # 条目没有 keywords 声明（旧 worker）→ 显示接受任意关键字
    assert "Given / When" in out  # 声明了子集的条目按声明显示
    assert out.count("任意") == 2  # 没声明的与三个全声明的都显示「任意」
    assert "目标" in out and out.count("桌面网页") == 3  # 条目都没声明 targets → step 级按缺键语义为桌面网页，与 worker 声明的桌面网页取交集后都是桌面网页（ADR 0049 决策 2、3）
    assert "^nav$" in out  # 模式列是复制源、不折行（ADR 0047 标识列）
    assert m.main(["list-deterministic", "--json"]) == 0  # 默认 novaact（对齐 run 缺省）
    doc = json.loads(capsys.readouterr().out)
    desktop = [{"device": "desktop", "ui_kinds": ["web"]}]
    # 每项是 worker 原样条目加 CLI 算出的 available_targets（ADR 0049 决策 6）；不带 min_grace_s 等自述项
    assert doc == {"engine": "novaact", "deterministic_steps": [dict(e, available_targets=desktop) for e in entries]}


def test_list_deterministic_targets_column_intersection_and_unsupported_note(monkeypatch, capsys):
    """目标列（ADR 0049 决策 3、6）：列交集目标、带前提的条目附前提；声明了但该引擎不支持的目标单独注明——那条句柄永远不会被
    这个引擎调用，测试开发要看见；--json 同时保留 worker 原样的 targets 与 CLI 算出的 available_targets，两者分开。"""
    entries = [{"pattern": "a", "description": "跨目标核对", "example": "Then a", "targets": [
                   {"device": "desktop", "ui_kinds": ["web"]},
                   {"device": "android", "ui_kinds": ["web", "app"], "requires": ["web_context"]},
                   {"device": "ios", "ui_kinds": ["app"]}]},
               {"pattern": "b", "description": "只有设备", "example": "Then b", "targets": [{"device": "ios", "ui_kinds": ["web"], "requires": ["foo"]}]}]
    monkeypatch.setattr(m.compose, "query_capabilities",
                        lambda engine, *, cli_version, steps_dir=None, timeout_s=60.0: {
                            "schema_version": 2, "engine": engine, "min_grace_s": 31.0, "model_id": "m",
                            "targets": [{"device": "desktop", "ui_kinds": ["web"]}, {"device": "android", "ui_kinds": ["web"], "max_session_s": 8880}],
                            "deterministic_steps": entries})
    assert m.main(["list-deterministic", "--engine", "midscene"]) == 0
    out = capsys.readouterr().out
    assert "桌面网页、Android 网页（需要网页上下文）" in out
    assert "声明了「Android 应用（需要网页上下文）、iOS 应用」，此引擎不支持" in out  # 不支持的目标同样带前提
    assert "（此引擎上无可用目标）；声明了「iOS 网页（需要 foo）」，此引擎不支持" in out  # 未知前提原样显示（ADR 0049 决策 1）
    assert m.main(["list-deterministic", "--engine", "midscene", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["deterministic_steps"][0]["targets"] == entries[0]["targets"]  # 原样
    assert doc["deterministic_steps"][0]["available_targets"] == [
        {"device": "desktop", "ui_kinds": ["web"]}, {"device": "android", "ui_kinds": ["web"], "requires": ["web_context"]}]
    assert doc["deterministic_steps"][1]["available_targets"] == []


# ---- plan 派发标注（ADR 0036 决策 4）----

def _det_feature(tmp_path):
    f = tmp_path / "det.feature"
    f.write_text('Feature: d\n  Scenario: s\n    When "做点啥"\n    Then 页面地址匹配 "x"\n', encoding="utf-8")
    return f


def test_plan_annotates_deterministic_hits(tmp_path, monkeypatch, capsys):
    """plan 标注：worker 自述命中 → 行尾「← 确定性:」；AI step 不标（噪声控制）。"""
    def fake_match(engine, items, *, cli_version, steps_dir=None):
        assert all(set(it) == {"keyword", "text"} for it in items), items  # 探针每项带关键字与裸文本（ADR 0036 / 0050 决策 1）
        return [({"pattern": "p", "description": "URL 断言"} if "页面地址" in it["text"] else None) for it in items]

    monkeypatch.setattr(m.compose, "match_deterministic", fake_match)
    assert m.main(["plan", str(_det_feature(tmp_path))]) == 0
    out = capsys.readouterr().out
    assert "← 确定性: URL 断言" in out
    assert out.count("← 确定性") == 1  # AI step 不标


def test_plan_conflict_annotated_and_warned(tmp_path, monkeypatch, capsys):
    """冲突预检（实际运行将 error 的注册表配置错）：行内 ⚠ 标注 + stderr 警告；plan 本体仍 0。"""
    monkeypatch.setattr(m.compose, "match_deterministic",
                        lambda engine, items, *, cli_version, steps_dir=None: [{"conflict": ["p1", "p2"]} for _ in items])
    assert m.main(["plan", str(_det_feature(tmp_path))]) == 0
    captured = capsys.readouterr()
    assert "⚠ 命中多条确定性模式" in captured.out
    assert "收紧注册表里的匹配模式" in captured.err


def test_plan_keyword_mismatch_annotated_and_warned(tmp_path, monkeypatch, capsys):
    """命中但关键字不符（ADR 0050 决策 1，典型是 Then 后只写一个地址）：行内 ⚠ 标出接受的关键字 + stderr 警告；plan 本体仍 0。"""
    f = tmp_path / "kw.feature"
    f.write_text('Feature: k\n  Scenario: s\n    Given "https://x"\n    Then "https://x"\n', encoding="utf-8")

    def fake_match(engine, items, *, cli_version, steps_dir=None):
        return [({"pattern": "nav", "description": "内建导航"} if it["keyword"] != "Then"
                 else {"keyword_mismatch": "nav", "keywords": ["Given", "When"]}) for it in items]

    monkeypatch.setattr(m.compose, "match_deterministic", fake_match)
    assert m.main(["plan", str(f)]) == 0
    captured = capsys.readouterr()
    assert "← 确定性: 内建导航" in captured.out
    assert "⚠ 写法与关键字不符：这条 step 只在 Given / When 下有意义" in captured.out
    assert "写法与关键字不符" in captured.err
    assert m.main(["plan", str(f), "--json"]) == 0
    steps = json.loads(capsys.readouterr().out)["jobs"][0]["scenarios"][0]["steps"]
    assert steps[1]["deterministic"] == {"keyword_mismatch": "nav", "keywords": ["Given", "When"]}


def test_plan_annotation_degrades_gracefully(tmp_path, monkeypatch, capsys):
    """标注 best-effort：查询取不到结果 → 无标注 + stderr 警告，plan 核心输出不受影响。标准输出解析出的整棵树与整个标准错误逐字比：
    警告写明取不到的是哪个引擎的哪一步、后果（该引擎的 step 没有标注）与取不到的原因。经真实 worker 子进程走到这一路的情形见
    test_engine_availability.py。"""
    def boom(engine, items, *, cli_version, steps_dir=None):
        raise compose.WorkerUnavailableError(engine, "worker 起不来")

    monkeypatch.setattr(m.compose, "match_deterministic", boom)
    feat = _det_feature(tmp_path)
    got = cli_exit(capsys, ["plan", str(feat)])
    tree = Tree([(0, "plan（用例预检，未执行）  1 job(scope)  ·  1 scenario  ·  远程访问会话 0  ·  default_engine=novaact"),
                 (1, f"job scope='{feat}:2' (name='s') engine=novaact target=desktop/web"), (2, f"scenario '{feat}:2'  (2 step)"),
                 (3, '[0] When "做点啥"'), (3, '[1] Then 页面地址匹配 "x"')])
    assert (got.code, parse_output(got.out), got.err) == (
        0, [tree], "（标注降级）引擎 novaact 的确定性命中查询失败，该引擎 step 无派发标注：worker 起不来\n")


def test_plan_json_carries_deterministic_field(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(m.compose, "match_deterministic",
                        lambda engine, items, *, cli_version, steps_dir=None: [({"pattern": "p", "description": "d"}
                                                                if "页面地址" in it["text"] else None) for it in items])
    assert m.main(["plan", str(_det_feature(tmp_path)), "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    steps = doc["jobs"][0]["scenarios"][0]["steps"]
    assert steps[0]["deterministic"] is None
    assert steps[1]["deterministic"] == {"pattern": "p", "description": "d"}


# ---- 引擎名预检（plan 层拦配置错，防延迟到 run 起 job 时才报错）----

def test_unknown_engine_tag_rejected_at_plan(tmp_path, capsys):
    f = tmp_path / "bad.feature"
    f.write_text('Feature: t\n  @engine:midsence\n  Scenario: s\n    When "x"\n', encoding="utf-8")
    assert m.main(["plan", str(f)]) == 2
    err = capsys.readouterr().err
    assert "midsence" in err and "可用" in err


def test_default_engine_flag_has_choices():
    # --default-engine 拼错被 argparse 拦（SystemExit 2，最早拦截点 + 报错自带合法值清单）
    import pytest
    with pytest.raises(SystemExit) as ei:
        m.main(["plan", "x.feature", "--default-engine", "midsence"])
    assert ei.value.code == 2


# ---- max_concurrency 随 definition 走（ADR 0034 机制四）----

def test_submit_local_writes_max_concurrency_into_definition(tmp_path, monkeypatch, inline_children, advanced):
    """submit 把 --max-concurrency 落进 definition（推进器读 meta，不靠 flag 通道）。

    后台推进进程的启动命令里没有这个选项：值随经标准输入交出的输入走，写进后台推进进程生成的运行定义，它推进用的也是这一份。
    推进器与提交进程可能分离（云端后端在 Lambda，本机是另一个后台进程），它们只能从运行定义取到这个值。
    """
    reports = tmp_path / "reports"
    assert m.main(["submit", str(_write_feature(tmp_path)), "--report-dir", str(reports),
                   "--max-concurrency", "3"]) == 0
    inline_children.settle()
    meta = json.loads((_submitted_run_dir(reports) / "run_meta.json").read_text(encoding="utf-8"))
    assert meta["max_concurrency"] == 3
    assert "--max-concurrency" not in inline_children.only().argv
    assert [mt.max_concurrency for mt in advanced] == [3]


def test_version_flag_prints_the_installed_release(capsys):
    """--version 打印「gherkai <发行版本>」并以退出码 0 结束——版本真源是包元数据（git tag → uv-dynamic-versioning），
    代码内不复制版本号（ADR 0037 决策 2b）。"""
    with pytest.raises(SystemExit) as ei:
        m.main(["--version"])
    assert ei.value.code == 0
    assert capsys.readouterr().out.strip() == f"gherkai {m._installed_version()}"


def _not_installed(monkeypatch) -> None:
    """包元数据里没有 gherkai（从源码直接执行）：取发行版本的那一步得到 PackageNotFoundError。"""
    from importlib import metadata

    def _missing(name):
        raise metadata.PackageNotFoundError(name)
    monkeypatch.setattr(metadata, "version", _missing)


def test_version_flag_and_doctor_show_unknown_when_gherkai_is_not_installed(monkeypatch, capsys):
    """未装成包时 `--version` 与 doctor 的 `cli.version` 都显示「未知」，不显示占位串（ADR 0037 决策 7 开头一段）。"""
    _not_installed(monkeypatch)
    with pytest.raises(SystemExit) as ei:
        m.main(["--version"])
    assert ei.value.code == 0
    assert capsys.readouterr().out.strip() == "gherkai 未知"
    _fake_locator(monkeypatch)
    _no_provider(monkeypatch)
    assert m.main(["doctor", "--json"]) == 0
    row = {(c["section"], c["name"]): c for c in json.loads(capsys.readouterr().out)["checks"]}[("cli", "version")]
    assert row["detail"].startswith("gherkai 未知，Python ") and row["ok"] is True and row["required"] is False


# ---- worker 定位链的 miss 语义**按调用点分叉**（ADR 0037 决策 3）----

def _miss(engine: str = "novaact"):
    """定位链全 miss 的结构化异常（带该引擎安装指引），仿 compose.resolve_worker_cmd 的抛出物。"""
    hint = {"novaact": "装法：uv tool install 'gherkai[local]'",
            "midscene": "装法：npm i -g @gherkai/worker-midscene"}[engine]
    return compose.WorkerNotFoundError(engine, f"引擎 {engine} 的 worker 运行时未找到。{hint}")


@pytest.mark.parametrize("command", ["run", "submit"])
def test_run_and_local_submit_exit_2_before_spawn_when_worker_runtime_missing(tmp_path, monkeypatch, capsys, command):
    """run 与本机 submit 的分叉：定位链四级都不命中 → 以退出码 2 结束，**且在 spawn/落库之前**——不进 job 级 engine_error（「运行时
    没装」属「没开始执行就被拒」层；否则用户拿到一批 error 的 job 结果而非一句能照做的指引；submit 的后台推进进程在本机启动 worker，
    「提交成功」之后每个 job 都 engine_error，用户要去翻 reconcile.log 才知道是没装 worker）。标准输出为空，标准错误是 plan 的进度行
    之后接「引擎运行时缺失，拒绝运行：」与安装指引，两条命令同一句；一个子进程也没有起（没有拉起 worker，submit 没有起后台推进
    进程）；--report-dir 指向的目录没有建出（拒在 persistence.begin 之前，不留半成品 run）。"""
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    feat = _write_feature(project)
    _no_worker_found(monkeypatch)
    spawned = _record_spawns(monkeypatch)
    got = cli_exit(capsys, [command, str(feat), "--report-dir", "reports"])
    assert (got, spawned) == (Exit(2, "", f"{_plan_progress(feat, command)}引擎运行时缺失，拒绝运行：{_NOVAACT_NOT_FOUND}\n"), [])
    assert not (project / "reports").exists()


def test_run_unused_engine_miss_does_not_block(tmp_path, monkeypatch, capsys):
    """miss 只影响**用到它**的 run：novaact-only 的 run 在 midscene 未装（dev 常态）下照常运行并以退出码 0 结束。

    preflight 只查本次 plan 用到的引擎；未用到的那个引擎即便 miss 也只是「一用即报错」。
    """
    real = m.compose.resolve_worker_cmd
    asked = []

    def spy(engine, **kw):
        asked.append(engine)
        if engine == "midscene":
            raise _miss("midscene")
        return real(engine, **kw)

    monkeypatch.setattr(m.compose, "resolve_worker_cmd", spy)
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    rc = m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(tmp_path / "r"), "--quiet"])
    assert rc == 0 and "novaact" in asked


def test_list_deterministic_worker_not_found_exits_2(monkeypatch, capsys):
    """list-deterministic 的分叉：定位链四级都不命中 → 以退出码 2 结束、标准输出为空，标准错误恰是一行「list-deterministic 失败：」接
    安装指引（自述查不了就是查不了，无降级余地）；一个子进程也没有起。"""
    _no_worker_found(monkeypatch)
    spawned = _record_spawns(monkeypatch)
    got = cli_exit(capsys, ["list-deterministic"])
    assert (got, spawned) == (Exit(2, "", f"list-deterministic 失败：{_NOVAACT_NOT_FOUND}\n"), [])


def test_plan_degrades_when_worker_runtime_missing(tmp_path, monkeypatch, capsys):
    """plan 的分叉与 run/submit **相反**（ADR 0037 决策 3 明示 + ADR 0036 决策 4）：定位链四级都不命中时保持 best-effort 降级——
    只丢该引擎的派发标注 + stderr 警告，plan 本体照出、以退出码 0 结束（feature 作者没装引擎运行时也该能预检写法）。标准输出解析出的
    整棵树里两步都不带标注；标准错误恰是匹配查询取不到的那一句降级警告接安装指引（能力自述同样取不到，这个 feature 只有桌面 job，
    不另出目标核对降级那一句）；一个子进程也没有起。"""
    _no_worker_found(monkeypatch)
    feat = _det_feature(tmp_path)
    spawned = _record_spawns(monkeypatch)
    got = cli_exit(capsys, ["plan", str(feat)])
    tree = Tree([(0, "plan（用例预检，未执行）  1 job(scope)  ·  1 scenario  ·  远程访问会话 0  ·  default_engine=novaact"),
                 (1, f"job scope='{feat}:2' (name='s') engine=novaact target=desktop/web"), (2, f"scenario '{feat}:2'  (2 step)"),
                 (3, '[0] When "做点啥"'), (3, '[1] Then 页面地址匹配 "x"')])
    assert (got.code, parse_output(got.out), got.err, spawned) == (
        0, [tree], f"（标注降级）引擎 novaact 的确定性命中查询失败，该引擎 step 无派发标注：{_NOVAACT_NOT_FOUND}\n", [])


# ---- steps/ 定制面（ADR 0037 决策 4）：解析在组合根、随 definition 持久化、worker 只认 env ----

def _spy_build_engines(monkeypatch):
    """记录 build_engines 收到的 kwargs（仍调真实实现，保 cmd/env 接线真实）。

    每次调用都断言带了 run id：同步 run 不传它，worker 拿不到 RUN_ID、在建会话前以 1 退出（ADR 0024「run_id + scope_id 注入
    worker」条）；放在共用的 spy 里，经它的每条用例都兜住这一条。"""
    box = {}
    real = m.compose.build_engines

    def spy(**kwargs):
        assert kwargs.get("run_id"), "同步 run 须把本 run 的 id 传给 build_engines"
        box.update(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(m.compose, "build_engines", spy)
    return box


def _spy_run_meta(monkeypatch):
    """记录 definition 构造入参（RunMeta 落库前的真值，云端后端不落本地文件也验得到）。"""
    box = {}
    real = m.RunMeta

    def spy(**kwargs):
        box.update(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(m, "RunMeta", spy)
    return box


def test_run_steps_dir_flag_resolves_absolute_and_persists(tmp_path, monkeypatch):
    """`--steps-dir` → ①绝对化后注给 worker（build_engines 的 steps_dir → env GHERKAI_STEPS_DIR）
    ②写进 definition（`RunMeta.steps_dir`）。

    绝对化：worker 是 cwd 与 CLI 不同的子进程；随 definition 走：本机后台推进进程的 CWD 与提交进程
    可以不同，只有用同一个值，各宿主才用同一套确定性 step、判定才可复现。
    """
    steps = tmp_path / "mysteps"
    steps.mkdir()
    box = _spy_build_engines(monkeypatch)
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    monkeypatch.delenv("GHERKAI_STEPS_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    reports = tmp_path / "reports"
    assert m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(reports),
                   "--steps-dir", "mysteps", "--quiet"]) == 0  # 相对给的 flag
    assert box["steps_dir"] == str(steps.resolve())            # 组合根侧已绝对化
    meta = json.loads(next(reports.iterdir()).joinpath("run_meta.json").read_text(encoding="utf-8"))
    assert meta["steps_dir"] == str(steps.resolve())


def test_run_steps_dir_env_and_flag_precedence(tmp_path, monkeypatch):
    # 解析顺序：--steps-dir > env GHERKAI_STEPS_DIR（两者都是显式意图，flag 更近）
    (tmp_path / "from-env").mkdir()
    (tmp_path / "from-flag").mkdir()
    monkeypatch.setenv("GHERKAI_STEPS_DIR", str(tmp_path / "from-env"))
    box = _spy_build_engines(monkeypatch)
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    assert m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(tmp_path / "r1"), "--quiet"]) == 0
    assert box["steps_dir"] == str(tmp_path / "from-env")      # 无 flag → 用 env
    assert m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(tmp_path / "r2"),
                   "--steps-dir", str(tmp_path / "from-flag"), "--quiet"]) == 0
    assert box["steps_dir"] == str(tmp_path / "from-flag")     # flag 压 env


def test_run_default_steps_dir_used_only_when_it_exists(tmp_path, monkeypatch):
    """末级默认 `./steps`（相对**提交时** CWD）：存在才用、不存在则 None（「没这个目录」是多数项目的常态）。

    None 时 definition 该键为 null——worker 只有内建脚手架注册。
    """
    box = _spy_build_engines(monkeypatch)
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    monkeypatch.delenv("GHERKAI_STEPS_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    reports = tmp_path / "r1"
    assert m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(reports), "--quiet"]) == 0
    assert box["steps_dir"] is None
    meta = json.loads(next(reports.iterdir()).joinpath("run_meta.json").read_text(encoding="utf-8"))
    assert meta["steps_dir"] is None
    (tmp_path / "steps").mkdir()  # 同一 CWD 下建出约定目录 → 下一次 run 自动用上
    assert m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(tmp_path / "r2"), "--quiet"]) == 0
    assert box["steps_dir"] == str((tmp_path / "steps").resolve())


def test_steps_dir_explicit_but_missing_exits_2(tmp_path, monkeypatch, capsys):
    """显式给的（flag/env）不是目录 → 以退出码 2 结束，**不静默忽略**：忽略等于把该目录里的确定性 step 悄悄换成
    AI 判定、run 还可能「通过」（假绿），是本项目最忌的静默降级（ADR 0037 决策 4 fail-loud 同源）。"""
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    monkeypatch.delenv("GHERKAI_STEPS_DIR", raising=False)
    feat = str(_write_feature(tmp_path))
    assert m.main(["run", feat, "--report-dir", str(tmp_path / "r"), "--steps-dir", str(tmp_path / "nope")]) == 2
    assert "--steps-dir" in capsys.readouterr().err
    monkeypatch.setenv("GHERKAI_STEPS_DIR", str(tmp_path / "nope"))
    assert m.main(["plan", feat]) == 2
    assert "GHERKAI_STEPS_DIR" in capsys.readouterr().err
    assert m.main(["list-deterministic"]) == 2


def test_submit_local_persists_steps_dir_into_definition(tmp_path, monkeypatch, inline_children, advanced):
    """submit 侧同 run：提交进程解析一次，经交给后台推进进程的输入写进 definition——后台推进进程用这一份推进（启动命令里**没有**
    这个选项，后台推进进程也不按自己的工作目录重解析 `./steps`），各宿主才一致。"""
    # 提交侧运行前检查会问一次能力自述（ADR 0037 决策 4）；本测只验持久化通道，那一跳由 conftest 的 autouse
    # 假替身盖住（不 spawn 真 worker）。
    steps = tmp_path / "steps"
    steps.mkdir()
    monkeypatch.delenv("GHERKAI_STEPS_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    reports = tmp_path / "reports"
    assert m.main(["submit", str(_write_feature(tmp_path)), "--report-dir", str(reports)]) == 0
    inline_children.settle()
    meta = json.loads((_submitted_run_dir(reports) / "run_meta.json").read_text(encoding="utf-8"))
    assert meta["steps_dir"] == str(steps.resolve())
    assert "--steps-dir" not in inline_children.only().argv  # 启动命令不带它：值只经 definition 传（单一通道）
    assert [mt.steps_dir for mt in advanced] == [str(steps.resolve())]


def test_plan_and_list_deterministic_pass_steps_dir_to_worker(tmp_path, monkeypatch, capsys):
    """两个非 job 入口同样加载 steps 目录（ADR 0037 决策 4）→ plan 标注与 list-deterministic 清单反映定制 step。每一次询问在调用边界上
    连同发起它的入口记下，后一个入口的询问不覆盖前一个的。"""
    steps = tmp_path / "steps"
    steps.mkdir()
    monkeypatch.delenv("GHERKAI_STEPS_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    seen: list[tuple[str, str, object]] = []
    entry = {"name": None}
    monkeypatch.setattr(m.compose, "match_deterministic",
                        lambda engine, texts, *, cli_version, steps_dir=None:
                        seen.append((entry["name"], "match", steps_dir)) or [None] * len(texts))
    monkeypatch.setattr(m.compose, "query_capabilities",
                        lambda engine, *, cli_version, steps_dir=None, timeout_s=60.0: seen.append((entry["name"], "query", steps_dir)) or
                        {"schema_version": 2, "engine": engine, "min_grace_s": 150.0, "deterministic_steps": [], "model_id": "nova-act-v1.0",
                         "targets": [{"device": "desktop", "ui_kinds": ["web"]}]})
    for name, argv in (("plan", ["plan", str(_det_feature(tmp_path))]), ("list-deterministic", ["list-deterministic"])):
        entry["name"] = name
        assert m.main(argv) == 0, name
    resolved = str(steps.resolve())
    assert set(seen) == {("plan", "query", resolved), ("plan", "match", resolved), ("list-deterministic", "query", resolved)}


def _steps_dir_with_file(tmp_path: Path) -> Path:
    d = tmp_path / "steps"
    d.mkdir()
    (d / "demo.py").write_text("# placeholder\n", encoding="utf-8")
    return d


# 匹配查询那一步 worker 以非零退出时 plan 停下的那一句在 worker 的报错之前的部分
_MATCH_QUERY_REFUSED = ("向引擎 worker 查询确定性 step 失败，plan 拒绝出结果（否则标注静默缺失，即定制 step 被悄悄换成 AI）："
                        "引擎 novaact 的确定性 step 查询失败（退出码 2）：")


def test_plan_exits_2_when_user_steps_fail_to_load(tmp_path, monkeypatch, capsys):
    """能力自述合约定，替身 worker 的 --match-steps 向标准错误写「demo.py：SyntaxError」加一个换行、以 2 退出（steps 文件加载失败）：
    plan 以退出码 2 结束、不降级成「无标注」（ADR 0037 决策 4 提交侧前置）。标准输出为空，标准错误恰是一行：停下的那一句原样转述
    worker 的报错（不带它末尾的换行）；能力自述此前已通过，不接自述入口的成因提示。起的子进程整份是 --capabilities、--match-steps
    各一次。"""
    import sys

    feat = tmp_path / "t.feature"
    feat.write_text('Feature: t\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
    steps = _steps_dir_with_file(tmp_path)
    script = _capabilities_stub(tmp_path, monkeypatch, [_PROTOCOL_2_CAPABILITIES], match_steps=("", "demo.py：SyntaxError\n", 2))
    spawned = _record_spawns(monkeypatch)
    got = cli_exit(capsys, ["plan", str(feat), "--steps-dir", str(steps)])
    assert (got, spawned) == (Exit(2, "", f"{_MATCH_QUERY_REFUSED}demo.py：SyntaxError\n"),
                              [[sys.executable, str(script), "--capabilities"], [sys.executable, str(script), "--match-steps"]])


def test_plan_exits_2_and_relays_worker_sentence_when_match_input_rejected(tmp_path, monkeypatch, capsys):
    """能力自述合约定，替身 worker 拒绝 match 查询的输入形状（ADR 0036 决策 4）：向标准错误写一句「worker: 匹配查询的输入不合……」加
    一个换行、以 2 退出。plan 以退出码 2 结束并转述 worker 的那一句，不降级成「无标注」；worker 的这次非零退出与 steps 加载失败同属
    一类，CLI 不另设分支，停下的那一句同一种写法。标准输出为空，标准错误恰是一行；起的子进程整份是 --capabilities、--match-steps
    各一次。"""
    import sys

    feat = tmp_path / "t.feature"
    feat.write_text('Feature: t\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
    sentence = "worker: 匹配查询的输入不合这个 worker 的 worker 协议版本 2 的形态，没有回答。"
    script = _capabilities_stub(tmp_path, monkeypatch, [_PROTOCOL_2_CAPABILITIES], match_steps=("", f"{sentence}\n", 2))
    spawned = _record_spawns(monkeypatch)
    got = cli_exit(capsys, ["plan", str(feat)])
    assert (got, spawned) == (Exit(2, "", f"{_MATCH_QUERY_REFUSED}{sentence}\n"),
                              [[sys.executable, str(script), "--capabilities"], [sys.executable, str(script), "--match-steps"]])


def _plan_progress(feat: Path, command: str) -> str:
    """`_write_feature` 写的 feature（一个 scope、缺省引擎）在命令停下之前输出的 plan 进度行，整份输出逐字比时拼在说明之前：run 与
    submit（本机与云端）都有计数行，run 另列出每个 job；plan 与 list-deterministic 不输出进度行。"""
    if command not in ("run", "submit"):
        return ""
    jobs = f"  - scope='{feat}:2' engine=novaact target=desktop/web scenarios=1\n" if command == "run" else ""
    return f"plan: 1 job(s)  (default_engine=novaact)\n{jobs}"


def test_incompatible_self_description_is_relayed_without_worker_cause_hint(tmp_path, monkeypatch, capsys):
    """自述取到了、协议版本相同而其余部分不合约定：run、list-deterministic 以退出码 2 结束，原样输出 compose 给的那一句，不加「自述失败」
    的前缀、不接「以 worker 自己的报错为准」的成因提示——这句诊断出自命令行工具自己的契约核对，不是 worker 的报错（ADR 0036「5.」末段：
    消费者按异常类区分）。doctor 把这个引擎记为不可用，引擎行在定位结果之后写同一个原因、不带「没有用它执行。」（ADR 0041 决策四）。"""
    reason = "引擎 novaact 的 worker 的能力自述不合 worker 协议版本 2 的约定：缺 targets（支持的测试目标）"
    sentence = f"{reason}。没有用它执行。"
    _fake_locator(monkeypatch)
    _no_provider(monkeypatch)
    monkeypatch.delenv("GHERKAI_STEPS_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(m.compose, "query_capabilities", lambda engine, **kw: (_ for _ in ()).throw(
        compose.WorkerIncompatibleError(engine, reason, reported_protocol_version=compose.WORKER_PROTOCOL_VERSION)))
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("自述不兼容时不应起 job"))
    feat = _write_feature(tmp_path)
    assert m.main(["run", str(feat), "--no-report"]) == 2
    ran = capsys.readouterr()
    assert m.main(["list-deterministic"]) == 2
    listed = capsys.readouterr()
    # 整份输出逐字比：run 在 plan 的进度行之后、list-deterministic 直接给出那一句，都不加前缀、不接成因提示
    assert (ran.out, ran.err) == ("", f"{_plan_progress(feat, 'run')}{sentence}\n")
    assert (listed.out, listed.err) == ("", f"{sentence}\n")
    assert m.main(["doctor", "--json"]) == 2  # 唯一定位到的引擎不可用：本机后端的聚合项失败
    by = {(c["section"], c["name"]): c for c in json.loads(capsys.readouterr().out)["checks"]}
    row = by[("engines", "novaact")]
    assert (row["ok"], row["required"], row["skipped"]) == (False, False, False)
    assert row["detail"] == f"python -m gherkai_worker_novaact（同 venv 模块 gherkai_worker_novaact）；{reason}"
    assert ("steps", "load.novaact") not in by


def _mismatch(engine: str, *, worker: int = 1, cli_version: "str | None" = "1.5.0") -> compose.WorkerProtocolMismatchError:
    return compose.WorkerProtocolMismatchError(engine, worker_cmd=["python", "-m", f"gherkai_worker_{engine}"],
                                               reported_protocol_version=worker,
                                               cli_protocol_version=compose.WORKER_PROTOCOL_VERSION, cli_version=cli_version)


# 协议版本为 1 的能力自述（带 targets）与缺 targets 的同一份：两份都只报出协议版本不同那一句（协议版本比在其余各键之前）
_PROTOCOL_1_CAPABILITIES = {"schema_version": 1, "engine": "novaact", "targets": [{"device": "desktop", "ui_kinds": ["web"]}],
                            "min_grace_s": 31, "deterministic_steps": [], "model_id": "m"}
_PROTOCOL_1_WITHOUT_TARGETS = {k: v for k, v in _PROTOCOL_1_CAPABILITIES.items() if k != "targets"}


# 协议版本 2、合约定的能力自述（桌面网页、没有确定性 step）
_PROTOCOL_2_CAPABILITIES = {**_PROTOCOL_1_CAPABILITIES, "schema_version": 2}

# 替身 worker 一次回答的原样：标准输出、标准错误（各按 UTF-8 写出）与退出码
_Raw = tuple[str, str, int]


def _capabilities_stub(tmp_path: Path, monkeypatch, answers: "list[dict | list | _Raw]", *, match_steps: "_Raw | None" = None) -> Path:
    """真起子进程的替身 novaact worker（经定位链第一级的 env 覆写）：第 n 次以 --capabilities 拉起时答 answers 的第 n 项、用完之后一直答
    最后一项（字典与列表写成一行 JSON、以 0 退出，`_Raw` 照原样写出）；以 --match-steps 拉起时读完标准输入，照 match_steps 回答，没有
    给时逐条答作走 AI；以别的参数拉起（job 模式）时什么也不写。真契约校验参与。返回替身脚本的路径，拉起命令是 `<解释器> <脚本>`。"""
    import shlex
    import sys

    def spec(answer):
        return {"raw": list(answer)} if isinstance(answer, tuple) else {"json": answer}

    stub = tmp_path / "stub"
    stub.mkdir()
    (stub / "answers.json").write_text(json.dumps({"capabilities": [spec(a) for a in answers],
                                                   "match_steps": None if match_steps is None else spec(match_steps)}), encoding="utf-8")
    script = stub / "worker.py"
    script.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "here = Path(sys.argv[0]).resolve().parent\n"
        "spec = json.loads((here / 'answers.json').read_text(encoding='utf-8'))\n"
        "if sys.argv[1:] == ['--capabilities']:\n"
        "    asked = here / 'asked'\n"
        "    n = len(asked.read_text()) if asked.exists() else 0\n"
        "    asked.write_text('x' * (n + 1))\n"
        "    answer = spec['capabilities'][min(n, len(spec['capabilities']) - 1)]\n"
        "elif sys.argv[1:] == ['--match-steps']:\n"
        "    items = json.load(sys.stdin)\n"
        "    answer = spec['match_steps'] or {'json': [None for _ in items]}\n"
        "else:\n"
        "    sys.exit(0)\n"
        "if 'json' in answer:\n"
        "    print(json.dumps(answer['json']))\n"
        "    sys.exit(0)\n"
        "out, err, code = answer['raw']\n"
        "sys.stdout.buffer.write(out.encode('utf-8'))\n"
        "sys.stderr.buffer.write(err.encode('utf-8'))\n"
        "sys.exit(code)\n", encoding="utf-8")
    monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CMD", f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}")
    monkeypatch.delenv("GHERKAI_WORKER_NOVAACT_CWD", raising=False)
    monkeypatch.setattr(compose, "query_capabilities", _REAL_QUERY_CAPABILITIES)
    return script


def _record_spawns(monkeypatch) -> list[list[str]]:
    """从这一刻起按先后记下测试进程经 subprocess.Popen 起的每个子进程的命令行，子进程照常起：拉起 worker（能力自述、匹配查询、job
    模式）与本机 submit 的后台推进进程都经过这里。"""
    import subprocess

    spawned: list[list[str]] = []
    real = subprocess.Popen

    def popen(args, *rest, **kwargs):
        spawned.append([args] if isinstance(args, str) else [str(a) for a in args])
        return real(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", popen)
    return spawned


def _tree(root: Path) -> list[str]:
    """root 之下的整份清单（相对路径，含目录）。"""
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


# 停下的入口转述 worker 非零退出之后另起一行写的两种成因（ADR 0036「5.」末段）。照现文手写，期望不取自生产代码
_CAUSES_LINE = ("（以 worker 自己的报错为准；若它只报了一句解析错误、没说原因，常见成因是 steps/ 目录里的文件加载失败，"
                "或这个 worker 不认能力自述这个入口）")
# 定位链四级都没有命中时 novaact 的处置指引：安装的命令，与用环境变量显式指向 worker 的办法。照现文手写
_NOVAACT_NOT_FOUND = ("引擎 novaact 的 worker 运行时未找到。装法：uv tool install 'gherkai[local]'（worker 与 CLI 同一个 venv，离线可用）；"
                      "或用 env GHERKAI_WORKER_NOVAACT_CMD（+ 可选 GHERKAI_WORKER_NOVAACT_CWD）显式指向自建/仓库内 worker")


def _no_worker_found(monkeypatch) -> None:
    """定位链四级都不命中：没有显式覆写，同一个 venv 里找不到 worker 模块，PATH 上既没有 worker 也没有兜底拉起所用的工具。能力自述与
    匹配查询都照真实现走定位链。"""
    for engine in ("NOVAACT", "MIDSCENE"):
        monkeypatch.delenv(f"GHERKAI_WORKER_{engine}_CMD", raising=False)
        monkeypatch.delenv(f"GHERKAI_WORKER_{engine}_CWD", raising=False)
    monkeypatch.setattr(compose, "_find_worker_spec", lambda module: False)
    monkeypatch.setattr(compose.shutil, "which", lambda name: None)
    monkeypatch.setattr(compose, "query_capabilities", _REAL_QUERY_CAPABILITIES)


@pytest.mark.parametrize("answer, argv", [
    (_PROTOCOL_1_CAPABILITIES, ["run", "<feature>", "--report-dir", "reports"]),
    (_PROTOCOL_1_CAPABILITIES, ["submit", "<feature>", "--report-dir", "reports"]),
    (_PROTOCOL_1_CAPABILITIES, ["plan", "<feature>"]),
    (_PROTOCOL_1_CAPABILITIES, ["list-deterministic"]),
    (_PROTOCOL_1_CAPABILITIES, ["run", "<feature>", "--report-dir", "reports", "--json"]),
    (_PROTOCOL_1_CAPABILITIES, ["plan", "<feature>", "--json"]),
    (_PROTOCOL_1_CAPABILITIES, ["list-deterministic", "--json"]),
    (_PROTOCOL_1_WITHOUT_TARGETS, ["run", "<feature>", "--report-dir", "reports"]),
    (_PROTOCOL_1_WITHOUT_TARGETS, ["submit", "<feature>", "--report-dir", "reports"]),
    (_PROTOCOL_1_WITHOUT_TARGETS, ["plan", "<feature>"]),
    (_PROTOCOL_1_WITHOUT_TARGETS, ["list-deterministic"]),
], ids=["run", "submit", "plan", "list_deterministic", "run_json", "plan_json", "list_deterministic_json",
        "run_without_targets", "submit_without_targets", "plan_without_targets", "list_deterministic_without_targets"])
def test_worker_reporting_protocol_version_1_stops_each_local_entry_after_one_self_description(tmp_path, monkeypatch, capsys, answer, argv):
    """替身 worker 的能力自述报出协议版本 1（1.4 的能力自述用的就是 1，不另设分支；带不带 targets 都一样），本机发行版本 1.5.0：本机
    run、submit、plan、list-deterministic（含 --json）都以退出码 2 结束，标准输出为空；标准错误是 plan 的进度行（run 与 submit 才有）之后
    接那一句，点名引擎、worker 的拉起命令、两边的协议版本与本机的发行版本，末尾是固定话，不加「worker 自述失败」一类前缀（ADR 0037
    决策 7「各入口比什么」、ADR 0036 决策 4）。每条命令起的子进程整份只有那一次 --capabilities：plan 没有发匹配查询，run 与 submit 没有
    以 job 模式拉起 worker，submit 没有起后台推进进程；--report-dir 指向的目录没有建出，工作目录前后的整份清单相同。"""
    import sys

    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    feat = _write_feature(project)
    script = _capabilities_stub(tmp_path, monkeypatch, [answer])
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")
    before = _tree(project)
    spawned = _record_spawns(monkeypatch)
    got = cli_exit(capsys, [str(feat) if a == "<feature>" else a for a in argv])
    sentence = (f"引擎 novaact 的 worker（{sys.executable} {script}）报出的 worker 协议版本是 1，本机 gherkai 1.5.0 是 2，没有用它执行。"
                "数据版本相同的两方才能一起使用。")
    assert (got, spawned, _tree(project)) == (Exit(2, "", f"{_plan_progress(feat, argv[0])}{sentence}\n"),
                                              [[sys.executable, str(script), "--capabilities"]], before)


# 本机执行之前问能力自述的四个命令；<feature> 换成用例写下的 feature 文件
_SELF_DESCRIBING_LOCAL_COMMANDS = {
    "run": ["run", "<feature>", "--report-dir", "reports"],
    "submit": ["submit", "<feature>", "--report-dir", "reports"],
    "plan": ["plan", "<feature>"],
    "list_deterministic": ["list-deterministic"],
}

# 协议版本 2、自称 midscene 而且缺 targets 的能力自述：身份位不符时只给路径指错那一句，缺 targets 这一项不列出
_WRONG_ENGINE_WITHOUT_TARGETS = {"schema_version": 2, "engine": "midscene", "min_grace_s": 31, "deterministic_steps": [], "model_id": "m"}


@pytest.mark.parametrize("command", list(_SELF_DESCRIBING_LOCAL_COMMANDS))
@pytest.mark.parametrize("answer, sentence", [
    ([1], "引擎 novaact 的 worker 的能力自述输出不是 JSON 对象，读不出它的 worker 协议版本。没有用它执行。"),
    (_WRONG_ENGINE_WITHOUT_TARGETS,
     "要问的是引擎 novaact 的 worker，回答的却自称 'midscene'——这个引擎的 worker 路径指错了？（检查 GHERKAI_WORKER_*_CMD）"),
], ids=["not_an_object", "wrong_engine_without_targets"])
def test_incompatible_self_description_stops_each_local_entry_with_its_sentence_as_is(tmp_path, monkeypatch, capsys, answer, sentence,
                                                                                     command):
    """替身 worker 的能力自述取到了而不兼容，本机发行版本 1.5.0：输出 [1]（不是 JSON 对象，读不出协议版本），或协议版本 2、自称 midscene
    而且缺 targets（只给路径指错那一句，缺 targets 这一项不列出）。本机 run、submit、plan、list-deterministic 都以退出码 2 结束，标准输出
    为空；标准错误是 plan 的进度行（run 与 submit 才有）之后接 query_capabilities 给的那一句，不带固定话与发行版本，不接 worker 报错的
    成因提示（ADR 0037 决策 7「说明的要点」表「本机 worker 的自述不合约定」一行、ADR 0036「5.」）。每条命令起的子进程整份只有那一次
    --capabilities：plan 不降级、不发匹配查询，run 与 submit 没有以 job 模式拉起 worker，submit 没有起后台推进进程；工作目录前后的整份
    清单相同。"""
    import sys

    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    feat = _write_feature(project)
    script = _capabilities_stub(tmp_path, monkeypatch, [answer])
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")
    before = _tree(project)
    spawned = _record_spawns(monkeypatch)
    argv = [str(feat) if a == "<feature>" else a for a in _SELF_DESCRIBING_LOCAL_COMMANDS[command]]
    got = cli_exit(capsys, argv)
    assert (got, spawned, _tree(project)) == (Exit(2, "", f"{_plan_progress(feat, argv[0])}{sentence}\n"),
                                              [[sys.executable, str(script), "--capabilities"]], before)


@pytest.mark.parametrize("command", list(_SELF_DESCRIBING_LOCAL_COMMANDS))
def test_nova_worker_answering_the_capabilities_query_in_job_mode_stops_each_local_entry_without_the_cause_hint(
        tmp_path, monkeypatch, capsys, command):
    """GHERKAI_WORKER_NOVAACT_CMD 拉起本仓库的 Nova worker，但丢掉命令行工具追加的 --capabilities：worker 掉进 job 模式，在 DEVNULL 上读到
    空的 job 行，输出一条 scopeId 为 unknown 的 scope_done 拒绝事件、以 0 退出。本机 run、submit、plan、list-deterministic 都以退出码 2
    结束，标准输出为空；标准错误是 plan 的进度行（run 与 submit 才有）之后接 schema_version 缺席那一句，不接「以 worker 自己的报错为准……
    不认能力自述这个入口」的成因提示（它只接在 worker 非零退出之后，ADR 0036「5.」末段、ADR 0037 决策 7「说明的要点」表）。每条命令起的
    子进程整份只有那一次拉起。"""
    import shlex
    import sys

    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    feat = _write_feature(project)
    inner = f"exec {shlex.quote(sys.executable)} -m gherkai_worker_novaact"
    monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CMD", f"sh -c {shlex.quote(inner)} sh")
    monkeypatch.delenv("GHERKAI_WORKER_NOVAACT_CWD", raising=False)
    monkeypatch.setattr(compose, "query_capabilities", _REAL_QUERY_CAPABILITIES)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")
    before = _tree(project)
    spawned = _record_spawns(monkeypatch)
    argv = [str(feat) if a == "<feature>" else a for a in _SELF_DESCRIBING_LOCAL_COMMANDS[command]]
    got = cli_exit(capsys, argv)
    sentence = "引擎 novaact 的 worker 的能力自述里的 schema_version 缺席，读不出它的 worker 协议版本。没有用它执行。"
    assert (got, spawned, _tree(project)) == (Exit(2, "", f"{_plan_progress(feat, argv[0])}{sentence}\n"),
                                              [["sh", "-c", inner, "sh", "--capabilities"]], before)


def test_doctor_engine_row_reports_protocol_mismatch_as_unavailable(tmp_path, monkeypatch, capsys):
    """doctor 的本机引擎行：定位到了、自述报出的协议版本与本机不同 → 这个引擎不可用（可选项），定位结果之后的原因陈述两边的值、不加
    「没有用它执行。」与固定话（ADR 0037 决策 7「各入口比什么」的 doctor 一段、0041 决策四）；不出它的模型、目标与加载行（下游各行只对
    可用的引擎）。另一个引擎可用时聚合项通过；两个都不同时聚合项（本机后端必修）失败，退出码 2。"""
    _fake_locator(monkeypatch, available=("novaact", "midscene"))
    _no_provider(monkeypatch)
    monkeypatch.delenv("GHERKAI_STEPS_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")
    real = m.compose.query_capabilities

    def caps(engine, **kw):
        if engine == "novaact":
            raise _mismatch(engine)
        return real(engine, **kw)

    monkeypatch.setattr(m.compose, "query_capabilities", caps)
    assert m.main(["doctor", "--json"]) == 0
    by = {(c["section"], c["name"]): c for c in json.loads(capsys.readouterr().out)["checks"]}
    row = by[("engines", "novaact")]
    assert (row["ok"], row["required"], row["skipped"]) == (False, False, False)
    assert row["detail"] == ("python -m gherkai_worker_novaact（同 venv 模块 gherkai_worker_novaact）；引擎 novaact 的 worker"
                             "（python -m gherkai_worker_novaact）报出的 worker 协议版本是 1，"
                             f"本机 gherkai 1.5.0 是 {compose.WORKER_PROTOCOL_VERSION}")
    assert "数据版本相同的两方才能一起使用" not in json.dumps(list(by.values()), ensure_ascii=False)
    assert by[("engines", "midscene")]["ok"] and by[("engines", "any")]["ok"]
    for name in (("engines", "model.novaact"), ("engines", "targets.novaact"), ("steps", "load.novaact")):
        assert name not in by, name
    assert ("steps", "load.midscene") in by

    monkeypatch.setattr(m.compose, "query_capabilities", lambda engine, **kw: (_ for _ in ()).throw(_mismatch(engine, worker=3)))
    assert m.main(["doctor", "--json"]) == 2
    by = {(c["section"], c["name"]): c for c in json.loads(capsys.readouterr().out)["checks"]}
    assert not by[("engines", "novaact")]["ok"] and not by[("engines", "midscene")]["ok"]
    assert (by[("engines", "any")]["ok"], by[("engines", "any")]["required"]) == (False, True)
    assert "（见上两行）" in by[("engines", "any")]["detail"]


def test_doctor_engine_whose_self_description_fails_or_has_no_protocol_version_is_unavailable(tmp_path, monkeypatch, capsys):
    """问到能力自述而失败（以非零退出）或读不出它的协议版本的引擎不可用：引擎行 ok=false、可选，定位结果之后写原因；它不出模型、目标
    与加载各行；两个都不可用时本机后端的聚合项失败。steps 目录有误时不问自述，定位到的引擎行与聚合项记未查（ADR 0041 决策四）。"""
    _fake_locator(monkeypatch, available=("novaact", "midscene"))
    _no_provider(monkeypatch)
    monkeypatch.delenv("GHERKAI_STEPS_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    failures = {"novaact": compose.WorkerSelfDescribeError("novaact", 2, "boom", "能力自述"),
                "midscene": compose.WorkerIncompatibleError(
                    "midscene", "引擎 midscene 的 worker 的能力自述输出不是 JSON 对象，读不出它的 worker 协议版本",
                    reported_protocol_version=None)}
    monkeypatch.setattr(m.compose, "query_capabilities", lambda engine, **kw: (_ for _ in ()).throw(failures[engine]))
    assert m.main(["doctor", "--json"]) == 2
    by = {(c["section"], c["name"]): c for c in json.loads(capsys.readouterr().out)["checks"]}
    located = {e: f"python -m gherkai_worker_{e}（同 venv 模块 gherkai_worker_{e}）" for e in failures}
    assert by[("engines", "novaact")]["detail"] == (f"{located['novaact']}；引擎 novaact 的能力自述失败（退出码 2）：boom"
                                                    f"{_CAUSES_LINE}")
    assert by[("engines", "midscene")]["detail"] == (f"{located['midscene']}；引擎 midscene 的 worker 的能力自述输出不是 JSON 对象，"
                                                     "读不出它的 worker 协议版本")
    for engine in failures:
        assert (by[("engines", engine)]["ok"], by[("engines", engine)]["required"], by[("engines", engine)]["skipped"]) == (
            False, False, False), engine
        for name in (("engines", f"model.{engine}"), ("engines", f"targets.{engine}"), ("steps", f"load.{engine}")):
            assert name not in by, name
    any_row = by[("engines", "any")]
    assert (any_row["ok"], any_row["required"], any_row["skipped"]) == (False, True, False)
    assert m.main(["doctor", "--json", "--steps-dir", str(tmp_path / "missing")]) == 2  # steps 目录有误：没有问自述
    by = {(c["section"], c["name"]): c for c in json.loads(capsys.readouterr().out)["checks"]}
    for engine in failures:
        row = by[("engines", engine)]
        assert (row["ok"], row["required"], row["skipped"]) == (True, False, True), engine
        assert row["detail"].startswith(located[engine] + "；未查"), engine
    assert (by[("engines", "any")]["ok"], by[("engines", "any")]["skipped"]) == (True, True)
    assert not by[("steps", "dir")]["ok"] and by[("steps", "dir")]["required"]


def test_plan_rejects_a_directory_as_feature(tmp_path, capsys):
    """给了目录 / 读不了的路径 → 以退出码 2 结束并报「读 feature 失败」，不是 IsADirectoryError traceback（退出码分层见 ADR 0030 决定七）。
    读 feature 的失败面不止 FileNotFoundError：目录、权限、非 UTF-8 都属输入问题，同类处置。"""
    rc = m.main(["plan", str(tmp_path)])
    assert rc == 2
    assert "读 feature 失败" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["plan", "link/cut.feature"], ["run", "link/cut.feature", "--no-report"]], ids=["plan", "run"])
def test_feature_that_is_not_utf8_is_named_with_the_first_byte_that_cannot_be_decoded(argv, tmp_path, monkeypatch, capsys):
    """feature 文件里有一个被截断的汉字：「中」的 UTF-8 编码（e4 b8 ad）只留前两个字节、后面紧接 ASCII 的引号，不是 UTF-8；文件经指向它
    所在目录的符号链接、以相对路径给出。plan 与 run 都以退出码 2 结束、标准输出为空，标准错误恰是一句：点名这个文件（解析之后的绝对路径：
    符号链接解析到它指向的目录，不回显相对路径，也不只补成绝对路径）、说它不是 UTF-8 编码的文本、第一个无法解码的字节是第几个（从 1 数起：
    无法解码的那一段有两个字节，取它的第一个字节，即第 36 个），不带解码器的原话。"""
    real = tmp_path / "real"
    real.mkdir()
    (real / "cut.feature").write_bytes(b'Feature: f\n  Scenario: s\n    When "' + b"\xe4\xb8" + b'"\n')
    (tmp_path / "link").symlink_to(real, target_is_directory=True)
    monkeypatch.chdir(tmp_path)
    assert cli_exit(capsys, argv) == Exit(
        2, "", f"读 feature 失败：{tmp_path.resolve() / 'real' / 'cut.feature'} 不是 UTF-8 编码的文本，第 36 个字节无法按 UTF-8 解码\n")


def test_same_feature_given_twice_is_deduped_not_rejected(tmp_path, capsys):
    """同一个 .feature 传两遍：CLI 按一次算 + 打一行提示，不再撞 core 窄腰的 uri 互异违约而以退出码 2 结束
    （收集去重是调用方的责任，ADR 0025）。"""
    feat = _write_feature(tmp_path)
    rc = m.main(["plan", str(feat), str(feat), "--json"])
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert len(doc["jobs"]) == 1 and sum(len(j["scenarios"]) for j in doc["jobs"]) == 1


def test_differently_written_same_file_is_deduped_with_a_hint(tmp_path, monkeypatch, capsys):
    """写法不同、归一后是同一个文件（`demo.feature` 与 `sub/../demo.feature`）→ 同样按一次算：
    去重键必须取 load_feature 算出的 uri（路径归一后），不是原始路径字符串——glob + 显式并列常撞出这种混写。
    提示点名被忽略的那个写法（可能是打错了文件名）。

    注：`./x.feature` 不足以守住这条——argparse 的 `type=Path` 已把 `./` 折掉，两个入参到这里已是同一字符串。
    """
    _write_feature(tmp_path)
    (tmp_path / "sub").mkdir()
    monkeypatch.chdir(tmp_path)
    rc = m.main(["plan", "demo.feature", "sub/../demo.feature", "--json"])
    cap = capsys.readouterr()
    assert rc == 0, cap.err
    assert len(json.loads(cap.out)["jobs"]) == 1
    assert "忽略 1 个重复路径" in cap.err and "sub/../demo.feature" in cap.err


def test_render_status_terminal_prints_artifact_locations(capsys):
    """终态时对标 `run` 结束的三行：报告 / 运行元信息 / 判定明细（S3 或本地路径可直接复制）；未终态不打（报告还没生成）。"""
    m._render_status(_mk_state(Status.PASSED), _args(), locations=_LOCS)
    err = capsys.readouterr().err
    assert "报告: file:///tmp/x/r/index.html" in err and "判定明细: file:///tmp/x/r/jobs" in err
    assert "运行元信息: file:///tmp/x/r/run_meta.json、file:///tmp/x/r/run_state.json" in err
    m._render_status(_mk_state(Status.RUNNING), _args(), locations=_LOCS)
    assert "报告:" not in capsys.readouterr().err
    # --json 形状不变：stdout 纯 RunState JSON，stderr 不掺位置行
    m._render_status(_mk_state(Status.PASSED), _args(json_=True), locations=_LOCS)
    cap = capsys.readouterr()
    json.loads(cap.out)
    assert "报告:" not in cap.err


def test_render_status_without_a_report_drops_only_the_report_line(capsys):
    """本命令处置了这个 run 而报告没有生成时（report_written=False），人读方式只少报告那一行，另两行照旧、开头的空行留在第一行上；
    --json 的 artifacts 照样给出报告的约定落点（它不表达那里有没有内容）。"""
    m._render_status(_mk_state(Status.ABORTED), _args(), locations=_LOCS, report_written=False)
    assert capsys.readouterr().err.splitlines() == [
        "", "运行元信息: file:///tmp/x/r/run_meta.json、file:///tmp/x/r/run_state.json", "判定明细: file:///tmp/x/r/jobs"]
    m._render_status(_mk_state(Status.ABORTED), _args(json_=True), locations=_LOCS, report_written=False)
    assert json.loads(capsys.readouterr().out)["artifacts"] == _LOCS


def test_run_terminal_prints_the_same_three_artifact_lines(tmp_path, monkeypatch, capsys):
    """`run` 结束打的三行与 `status` 终态**同一份**（`_print_artifact_lines`）：报告 / 运行元信息 / 判定明细，
    值取本次 run 的落点（file:// 可直接复制）。两处曾各抄一份，文案或键名一改就分叉。"""
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    reports = tmp_path / "reports"
    assert m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(reports)]) == 0
    err = capsys.readouterr().err
    run_dir = next(d for d in reports.iterdir() if d.is_dir())
    assert f"报告: {(run_dir / 'index.html').as_uri()}" in err
    assert (f"运行元信息: {(run_dir / 'run_meta.json').as_uri()}、"
            f"{(run_dir / 'run_state.json').as_uri()}") in err
    assert f"判定明细: {(run_dir / 'jobs').as_uri()}" in err


def test_artifact_lines_report_write_failure_falls_back_to_a_note(capsys):
    """报告写入被隔离（落点表里没有 report_index 键，ADR 0030 决定三）→ 报告那行给「写失败」提示，
    既不打裸 None、也不掩盖另两行仍然有效。"""
    m._print_artifact_lines({k: v for k, v in _LOCS.items() if k != "report_index"})
    err = capsys.readouterr().err
    assert "报告: <报告写入失败" in err and "None" not in err
    assert "判定明细: file:///tmp/x/r/jobs" in err  # 判定结果照旧落库、位置照打


def test_run_lists_each_job_but_submit_only_prints_the_count(tmp_path, monkeypatch, capsys, inline_children, advanced):
    """run 与 submit 共享同一段前置（plan → steps 目录 → 本机后端 worker 检查），唯一的输出差别是逐 job 明细：
    run 打（本机批量运行要看得见分组），submit 不打（提交完就走、进度看 status）。计数行两处相同。"""
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    assert m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(tmp_path / "r")]) == 0
    err = capsys.readouterr().err
    assert "plan: 1 job(s)" in err and "- scope=" in err

    assert m.main(["submit", str(_write_feature(tmp_path)), "--report-dir", str(tmp_path / "s")]) == 0
    inline_children.settle()
    err = capsys.readouterr().err
    assert "plan: 1 job(s)" in err and "- scope=" not in err


def test_run_and_submit_share_one_steps_dir_help_text(capsys):
    """`--steps-dir` 的 help 在 run/submit 两处共用同一段措辞：run 的一段在公共段后加「值随提交记录走」，submit 的一段在 run 的一段
    之后再加本机后台推进进程照它执行与云端后端不生效两句（run 只有本机后端，不写云端那句）；共有的部分只写一处，改一处即两处生效。
    `plan`、`doctor` 等不产提交记录的子命令用不加补充的公共段（`doctor` 同样带 `--backend`，判据不是它）。
    """
    import argparse

    sub = next(a for a in m._build_parser()._actions if isinstance(a, argparse._SubParsersAction))

    def steps_dir_help(command: str) -> str:
        return next(a.help for a in sub.choices[command]._actions if "--steps-dir" in a.option_strings)

    assert steps_dir_help("run") == m._STEPS_DIR_HELP_RUN and steps_dir_help("submit") == m._STEPS_DIR_HELP_SUBMIT
    assert m._STEPS_DIR_HELP_SUBMIT.startswith(m._STEPS_DIR_HELP_RUN) and m._STEPS_DIR_HELP_RUN.startswith(m._STEPS_DIR_HELP)
    assert "--backend cloud" not in steps_dir_help("run") and "--backend cloud" in steps_dir_help("submit")
    assert steps_dir_help("plan").startswith(m._STEPS_DIR_HELP)
    assert steps_dir_help("plan") != m._STEPS_DIR_HELP_RUN
    # doctor 也带 --backend，却只查环境、不产提交记录 → 恒用不加补充的公共段（守住「判据不是 --backend」）
    assert steps_dir_help("doctor") == m._STEPS_DIR_HELP


# ---- --tags / --scenario 筛选（ADR 0041 决策一）：run/plan/submit 同一解析 ----
def _tagged_feature(tmp_path):
    p = tmp_path / "sel.feature"
    p.write_text("Feature: F\n"
                 "  @smoke\n  Scenario: 登录成功\n    When \"a\"\n"
                 "  @slow\n  Scenario: 结账\n    When \"b\"\n"
                 "  @smoke @slow\n  Scenario: 搜索\n    When \"c\"\n", encoding="utf-8")
    return p


def _plan_names(capsys, *extra):
    out = json.loads(capsys.readouterr().out)
    return sorted(sc["name"] for j in out["jobs"] for sc in j["scenarios"])


def test_plan_tags_any_within_value_and_all_across_flags(tmp_path, capsys):
    """一个 --tags 值内逗号表示任一命中；重复 --tags 表示都要命中；@ 可省。"""
    feat = _tagged_feature(tmp_path)
    assert m.main(["plan", str(feat), "--json", "--tags", "smoke"]) == 0
    assert _plan_names(capsys) == ["搜索", "登录成功"]
    assert m.main(["plan", str(feat), "--json", "--tags", "@smoke,@slow"]) == 0
    assert _plan_names(capsys) == ["搜索", "登录成功", "结账"]  # sorted() 按码点
    assert m.main(["plan", str(feat), "--json", "--tags", "smoke", "--tags", "slow"]) == 0
    assert _plan_names(capsys) == ["搜索"]


def test_plan_scenario_by_id_line_or_title_substring(tmp_path, capsys):
    """--scenario：<uri>:<行> / 行号 / :行号 / 标题子串；多个为或；与 --tags 同给为且。"""
    feat = _tagged_feature(tmp_path)
    assert m.main(["plan", str(feat), "--json", "--scenario", "结账"]) == 0
    assert _plan_names(capsys) == ["结账"]
    assert m.main(["plan", str(feat), "--json", "--scenario", "3", "--scenario", ":9"]) == 0  # 行 3 是登录成功，行 9 是搜索
    assert _plan_names(capsys) == ["搜索", "登录成功"]
    assert m.main(["plan", str(feat), "--json", "--scenario", f"{feat}:6"]) == 0
    assert _plan_names(capsys) == ["结账"]
    assert m.main(["plan", str(feat), "--json", "--tags", "slow", "--scenario", "搜"]) == 0
    assert _plan_names(capsys) == ["搜索"]


def test_plan_empty_selection_exits_2_and_lists_candidates(tmp_path, capsys):
    """筛空 → 以退出码 2 结束并列出全部候选（id  标题），别静默运行空批。"""
    feat = _tagged_feature(tmp_path)
    assert m.main(["plan", str(feat), "--json", "--tags", "nope"]) == 2
    err = capsys.readouterr().err
    assert "没有 scenario 匹配 --tags nope" in err and "登录成功" in err and "结账" in err and "搜索" in err
    assert "@smoke @slow" in err  # 候选行带 tags，方便改 --tags


def test_run_tags_narrow_the_definition_and_report_selection(tmp_path, monkeypatch, capsys):
    """run 与 plan 同一解析：筛后的 job 集就是 definition（schedule 只收到被选中的），stderr 打「筛选：N/M」。"""
    feat = _tagged_feature(tmp_path)
    box = {}
    monkeypatch.setattr(m, "schedule", _capturing_schedule(Status.PASSED, box))
    rc = m.main(["run", str(feat), "--no-report", "--tags", "slow"])
    assert rc == 0
    assert sorted(sc.name for j in box["run_meta"].jobs for sc in j.scenarios) == ["搜索", "结账"]
    assert "筛选：2/3 scenario" in capsys.readouterr().err


def test_run_quiet_writes_worker_log_and_reports_its_location(tmp_path, monkeypatch, capsys):
    """--quiet（ADR 0041 决策二）：worker 日志落 <run_dir>/worker.log（--no-report 落临时目录），结束只打一行位置；
    --json 的 artifacts 带 worker_log。schedule 被 fake、不起真 worker，这里验的是装配与输出面。"""
    box = {}
    monkeypatch.setattr(m, "schedule", _capturing_schedule(Status.PASSED, box))
    rc = m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(tmp_path / "r"), "--quiet"])
    assert rc == 0
    err = capsys.readouterr().err
    assert "worker 日志: file://" in err and "/worker.log" in err
    assert list((tmp_path / "r").glob("*/worker.log"))
    rc = m.main(["run", str(_write_feature(tmp_path)), "--no-report", "--quiet", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["artifacts"]["worker_log"].startswith("file://") and out["artifacts"]["worker_log"].endswith(".log")
    assert "run_meta" not in out["artifacts"]  # --no-report 没落库，只剩 worker_log


# ---- list-engines --json / doctor（ADR 0041 决策三、四）----
def _fake_locator(monkeypatch, available=("novaact",)):
    """把定位链换成假的：available 里的引擎命中「同 venv 模块」，其余 miss（带安装指引）。"""
    def fake(name, *, version):
        if name in available:
            return compose.WorkerCmd(cmd=["python", "-m", f"gherkai_worker_{name}"], cwd=None, source=f"同 venv 模块 gherkai_worker_{name}")
        raise compose.WorkerNotFoundError(name, f"引擎 {name} 的 worker 运行时未找到。装法略")
    monkeypatch.setattr(m.compose, "resolve_worker_cmd", fake)


def _no_provider(monkeypatch):
    monkeypatch.setattr(m._deploy, "provider_entry_points", lambda: [])
    monkeypatch.setattr(m._deploy, "resolve_provider", lambda name, *, accepts_provider_option: (None, None, "没有可用的部署 provider：装 `gherkai[deploy-aws]`"))


def _stub_device_farm(monkeypatch, *, arn=None, sessions=(), list_error=None, read_error=None):
    """doctor 云端段末尾的设备支持两行（`backend.devices.project` / `backend.devices.sessions`）的替身：项目 ARN 的 SSM 读与会话列举都不连真 AWS。

    缺省摆成「部署未启用设备支持」（SSM 没有项目 ARN）、且断言此时不去列举会话；返回记录调用的字典，供用例核对读 SSM 用的
    prefix / 后端区域与列举用的项目 ARN / profile。凡走到 `aws.identity` 通过的 doctor 云端用例都要摆它，否则会去读真 SSM。
    """
    from gherkai_runtime import devicefarm

    calls: dict = {"read": [], "list": []}

    def read(**kw):
        calls["read"].append(kw)
        if read_error is not None:
            raise read_error
        return arn

    def list_open(project_arn, *, profile):
        calls["list"].append((project_arn, profile))
        if arn is None:
            raise AssertionError("SSM 里没有项目 ARN 时不该列举会话")
        if list_error is not None:
            raise list_error
        return list(sessions)

    monkeypatch.setattr(m.compose, "read_device_farm_project", read)
    monkeypatch.setattr(devicefarm, "list_open_sessions", list_open)
    return calls


def test_list_engines_json_shape(monkeypatch, capsys):
    _fake_locator(monkeypatch)
    assert m.main(["list-engines", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    by = {r["engine"]: r for r in rows}
    assert set(by) == {"midscene", "novaact"}
    assert by["novaact"]["available"] is True and by["novaact"]["cmd"][-1] == "gherkai_worker_novaact" and by["novaact"]["hint"] is None
    assert by["midscene"]["available"] is False and by["midscene"]["cmd"] is None and "未找到" in by["midscene"]["hint"]


def test_local_entries_launch_the_worker_of_the_cli_release_when_only_the_fourth_level_finds_it(tmp_path, monkeypatch, capsys):
    """novaact 只能经定位链第四级（uvx 按命令行工具的发行版本取 worker 包）拉起时，各本机入口用的都是与命令行工具同一发行版本的
    worker 包（ADR 0037 决策 3；发行版本由调用点传入，决策 7 开头一段）：run 的运行前检查与能力自述、list-engines、doctor 的引擎行与
    能力自述、plan 的能力自述与匹配查询。契约核对照真的走，只替换起子进程的那一步；每个命令之前清掉进程内的自述缓存，各自真去问。"""
    import subprocess

    pinned = ["uvx", "gherkai-worker-novaact==1.5.3"]
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.3")
    monkeypatch.delenv("GHERKAI_WORKER_NOVAACT_CMD", raising=False)
    monkeypatch.delenv("GHERKAI_STEPS_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(compose, "_find_worker_spec", lambda mod: False)
    monkeypatch.setattr(compose.shutil, "which", lambda n: f"/bin/{n}" if n == "uvx" else None)
    monkeypatch.setattr(compose, "query_capabilities", _REAL_QUERY_CAPABILITIES)
    caps = {"schema_version": compose.WORKER_PROTOCOL_VERSION, "engine": "novaact", "min_grace_s": 150,
            "targets": [{"device": "desktop", "ui_kinds": ["web"]}], "deterministic_steps": [], "model_id": "nova-act-v1.0"}
    spawned: list[list[str]] = []
    real_run = subprocess.run

    def fake_run(cmd, **kw):
        if cmd[0] != "uvx":
            return real_run(cmd, **kw)
        spawned.append(cmd)
        out = caps if cmd[-1] == "--capabilities" else [None] * len(json.loads(kw["input"]))
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(out).encode(), stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    _no_provider(monkeypatch)
    feat = _write_feature(tmp_path)

    assert m.main(["run", str(feat), "--no-report"]) == 0
    capsys.readouterr()
    compose._CAPABILITIES_CACHE.clear()
    assert m.main(["list-engines", "--json"]) == 0
    assert {r["engine"]: r["cmd"] for r in json.loads(capsys.readouterr().out)}["novaact"] == pinned
    compose._CAPABILITIES_CACHE.clear()
    assert m.main(["doctor", "--json"]) == 0
    by = {(c["section"], c["name"]): c for c in json.loads(capsys.readouterr().out)["checks"]}
    assert by[("engines", "novaact")]["detail"].startswith(" ".join(pinned)) and by[("steps", "load.novaact")]["ok"]
    compose._CAPABILITIES_CACHE.clear()
    assert m.main(["plan", str(feat)]) == 0
    assert "标注降级" not in capsys.readouterr().err
    # list-engines 判引擎可用也问一次能力自述（ADR 0041 决策三），与 run、doctor、plan 各一次
    assert spawned == [pinned + [flag] for flag in ("--capabilities",) * 4 + ("--match-steps",)]


def test_doctor_local_json_checks_and_exit_codes(tmp_path, monkeypatch, capsys):
    """查本机：引擎（一缺一在→聚合项通过）、steps 目录加载与 aws.region；必修项全过 → 0；唯一定位到的引擎带着 steps 目录问自述失败 →
    它不可用、聚合项失败 → 2（agent 据退出码分流），说明末尾指向查云端的 doctor。查本机没有 backend 与 provider 两组，不发 AWS 请求：
    本机后端即使配置了项目 ARN，也不读 SSM、不列会话（ADR 0051 决策 10 被拒方案的护栏）。"""
    _fake_locator(monkeypatch)
    _no_provider(monkeypatch)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    steps = tmp_path / "steps"; steps.mkdir()
    monkeypatch.setattr(m.compose, "query_capabilities", lambda engine, *, cli_version, steps_dir=None, timeout_s=60.0: {
        "schema_version": 2, "engine": engine, "min_grace_s": 150.0, "model_id": "nova-act-v1.0",
        "targets": [{"device": "desktop", "ui_kinds": ["web"]}],
        "deterministic_steps": [{"pattern": "a"}, {"pattern": "b"}]})  # 计数取自述对象的清单键（ADR 0036「5.」）
    from gherkai_runtime import devicefarm
    monkeypatch.setenv("GHERKAI_DEVICE_FARM_PROJECT_ARN", _DF_PROJECT)
    monkeypatch.setattr(m.compose, "read_device_farm_project", lambda **kw: pytest.fail("查本机的 doctor 不该读 SSM"))
    monkeypatch.setattr(devicefarm, "list_open_sessions", lambda *a, **kw: pytest.fail("查本机的 doctor 不该列举会话"))
    requests = aws_requests(monkeypatch)
    head = [("✓", "cli.version", False, f"gherkai 1.5.0，Python {sys.version.split()[0]}"),
            ("✓", "config.file", False, "未使用配置文件（按 --config、环境变量 GHERKAI_CONFIG、当前目录的 gherkai.toml 查找）"),
            ("-", "engines.midscene", False, "引擎 midscene 的 worker 运行时未找到。装法略")]
    region = ("✓", "aws.region", True, "us-east-1（取自环境变量 AWS_REGION）")
    rows = [*head,
            ("✓", "engines.novaact", False, "python -m gherkai_worker_novaact（同 venv 模块 gherkai_worker_novaact）"),
            ("✓", "engines.any", True, "至少一个引擎可用"),
            ("✓", "engines.model.novaact", False, "模型 nova-act-v1.0（本机 worker 自报）"),
            ("✓", "engines.targets.novaact", False, "支持的测试目标：桌面网页（本机 worker 自报）"),
            ("✓", "steps.dir", False, str(steps.resolve())),
            ("✓", "steps.load.novaact", False, "2 条确定性 step（含内建）"),
            region]
    got = cli_exit(capsys, ["doctor", "--json", "--steps-dir", str(steps)])
    assert (got.code, json.loads(got.out), got.err) == (0, _doctor_doc(rows, True), "")
    got = cli_exit(capsys, ["doctor", "--steps-dir", str(steps)])
    assert (got.code, parse_output(got.out), got.err) == (0, _doctor_human(rows, "自检通过"), "")

    def boom(engine, *, cli_version, steps_dir=None, timeout_s=60.0):
        raise RuntimeError("worker 自述以退出码 1 结束：steps/login.py 第 3 行 SyntaxError")  # doctor 对任何加载异常都原样转述
    monkeypatch.setattr(m.compose, "query_capabilities", boom)
    # 唯一定位到的引擎带着 steps 目录问自述失败：它不可用、原因在引擎行，聚合项因此失败
    rows = [*head,
            ("-", "engines.novaact", False, "python -m gherkai_worker_novaact（同 venv 模块 gherkai_worker_novaact）；"
                                            "worker 自述以退出码 1 结束：steps/login.py 第 3 行 SyntaxError"),
            ("✗", "engines.any", True, "两个引擎都不可用（见上两行），用到它们的 run 与本机后端的 submit 在执行之前同样会被拒绝："
                                        "本机后端一个 job 也起不来；只用云端后端时，用 gherkai doctor --backend cloud --prefix <前缀> "
                                        "--region us-east-1 查云端"),
            ("✓", "steps.dir", False, str(steps.resolve())),
            region]
    got = cli_exit(capsys, ["doctor", "--json", "--steps-dir", str(steps)])
    assert (got.code, json.loads(got.out), got.err) == (2, _doctor_doc(rows, False), "")
    assert requests == []


def test_cloud_doctor_lists_no_engines_group_and_passes_without_local_engines(monkeypatch, capsys):
    """本机一个引擎都没有：查本机时聚合项必修失败（见上一条用例）；查云端不出 engines 组，本机没有引擎不影响退出码，云端各项通过即为 0。
    资源行不探测产物桶（ADR 0041 决策四、ADR 0033 preflight 节「preflight 探哪些资源」条）：交给提交前检查的参数里没有桶。"""
    _fake_locator(monkeypatch, available=())
    _cloud_backend_ok(monkeypatch)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")
    preflights: list[dict] = []
    monkeypatch.setattr(m.compose, "preflight_cloud_resources", lambda **kw: preflights.append(kw))
    _stub_stop_timeout(monkeypatch, 120)
    got = cli_exit(capsys, ["doctor", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--json"])
    assert (got.code, json.loads(got.out), got.err) == (0, _doctor_doc(_cloud_ok_rows(_GRACE_NO_LOCAL_WORKER), True), "")
    assert preflights == [{"prefix": "vfy-", "events_table": "vfy-events", "cluster": "vfy-cluster", "runs_table": "vfy-runs",
                           "task_defs": ["vfy-midscene-worker", "vfy-novaact-worker"],
                           "lambda_fns": ["vfy-kicker", "vfy-reconciler", "vfy-exit-observer"], "report_dir": "reports",
                           "region": "us-east-1", "profile": None}]


def test_doctor_cloud_reports_backend_failures_and_exits_2(monkeypatch, capsys):
    """数据版本通过之后，资源、默认 variant 两组的失败各自照报，前一组失败不拦后一组。"""
    _fake_locator(monkeypatch)
    _no_provider(monkeypatch)
    monkeypatch.setattr(m.compose, "probe_aws_identity", lambda *, region, profile: {"account": "x", "arn": "arn", "region": region})
    stub_backend_data_versions(monkeypatch)
    monkeypatch.setattr(m.compose, "preflight_cloud_resources", lambda **kw: "events 表 vfy-events 不存在——prefix 配错或后端未部署")
    monkeypatch.setattr(m.compose, "read_worker_default", lambda **kw: "base")
    monkeypatch.setattr(m.compose, "resolve_worker_variant", lambda **kw: (_ for _ in ()).throw(compose.WorkerVariantError("没有映射", engine=kw["engines"][0])))
    _stub_device_farm(monkeypatch)
    assert m.main(["doctor", "--prefix", "vfy-", "--region", "us-east-1", "--json"]) == 2  # 给了 --prefix 即查云端
    doc = json.loads(capsys.readouterr().out)
    by = {(c["section"], c["name"]): c for c in doc["checks"]}
    assert by[("backend", "data_versions")]["ok"]
    assert not by[("backend", "resources")]["ok"] and "vfy-events" in by[("backend", "resources")]["detail"]
    assert not by[("backend", "worker.novaact")]["ok"] and not by[("backend", "worker.midscene")]["ok"]
    assert not by[("backend", "worker.any")]["ok"] and by[("backend", "worker.any")]["required"] is True  # 两引擎都解析不到才算必修失败
    # 一个 revision 都没解析到 → 停止宽限无从比对：整行记未查（不去 describe 任何 task-def，也不冒充「查过了」）
    grace = by[("backend", "worker.grace")]
    assert grace["skipped"] is True and grace["ok"] is True and grace["required"] is False
    assert "没有解析到镜像的引擎" in grace["detail"]
    # 查过而没通过的行不记未查
    assert by[("backend", "resources")]["skipped"] is False and by[("backend", "worker.any")]["skipped"] is False


# ---- doctor --backend cloud 的停止宽限比对（ADR 0024「引擎自报下限」× ADR 0032 真容器校准结论 4）----

def _cloud_backend_ok(monkeypatch):
    """把 cloud doctor 里 worker.grace 之前的每一项摆成 ok，只留停止宽限那行做变量。"""
    _no_provider(monkeypatch)
    monkeypatch.setattr(m.compose, "probe_aws_identity",
                        lambda *, region, profile: {"account": "x", "arn": "arn", "region": region})
    stub_backend_data_versions(monkeypatch)
    monkeypatch.setattr(m.compose, "preflight_cloud_resources", lambda **kw: None)
    monkeypatch.setattr(m.compose, "read_worker_default", lambda **kw: "base")
    monkeypatch.setattr(m.compose, "resolve_worker_variant", lambda **kw: {
        e: _resolution(e, kw["variant"])
        for e in kw["engines"]})
    _stub_device_farm(monkeypatch)


def _stub_stop_timeout(monkeypatch, value, asked=None):
    def fake(revision_arn, *, engine, region=None, profile=None, ecs=None):
        if asked is not None:
            asked.append((engine, revision_arn))
        return value(engine) if callable(value) else value
    monkeypatch.setattr(m.compose, "read_task_def_stop_timeout", fake)


def _doctor_cloud_json(capsys, expect_rc=0):
    assert m.main(["doctor", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--json"]) == expect_rc
    return {(c["section"], c["name"]): c for c in json.loads(capsys.readouterr().out)["checks"]}


_DOCTOR_DV = {"run_record_format": 2, "worker_protocol": 2, "backend_interface": 1}


def _cloud_ok_rows(grace, *, config_file=None, devices=None, provider=None) -> list:
    """`_cloud_backend_ok` 摆好的查云端（前缀 vfy-、--region us-east-1、本机发行版本 1.5.0）在 doctor 里出的各行：grace 是停止宽限
    一行，给 None 时只取到身份之前；config_file 是加载的项目配置文件路径，缺省是没有使用配置文件；devices 缺省是部署未启用设备支持的
    那一行；provider 缺省是没装部署 provider 的那一行。"""
    rows = [("✓", "cli.version", False, f"gherkai 1.5.0，Python {sys.version.split()[0]}"),
            ("✓", "config.file", False,
             config_file or "未使用配置文件（按 --config、环境变量 GHERKAI_CONFIG、当前目录的 gherkai.toml 查找）"),
            ("✓", "aws.region", True, "us-east-1（取自 --region）")]
    if grace is None:
        return rows
    return [*rows,
            ("✓", "aws.identity", True, "身份 arn"),
            ("✓", "backend.data_versions", True,
             "本机与后端的数据版本都相同。run 记录格式版本 后端 2、本机 2；worker 协议版本 后端 2、本机 2；云端后端接口版本 后端 1、"
             "本机 1（后端记下的发行版本：1.5.0；本机 gherkai 1.5.0）", {"data_versions": {"cli": _DOCTOR_DV, "backend": _DOCTOR_DV}}),
            ("✓", "backend.resources", True, "运行状态表、events 表、cluster、两引擎 task-def、三个 Lambda 都在；报告前缀与 --report-dir 一致"),
            ("✓", "backend.worker.default", False, "默认 variant base"),
            ("✓", "backend.worker.midscene", False, "variant base → arn:midscene:7（镜像的 worker 协议版本 2）"),
            ("✓", "backend.worker.novaact", False, "variant base → arn:novaact:7（镜像的 worker 协议版本 2）"),
            ("✓", "backend.worker.any", True, "至少一个引擎的默认 variant 镜像可用"),
            grace,
            *(devices if devices is not None else [(
                "-", "backend.devices.project", False,
                "部署未启用设备支持：这个后端部署时没有建立 Device Farm 项目（部署方没有 Device Farm 权限时如此），带设备目标的云端 run "
                "会在提交前被拒。需要时请部署方用有 Device Farm 权限的凭证重新执行 gherkai deploy --provider aws --prefix vfy- --region "
                "us-east-1 …")]),
            *(provider if provider is not None else [("·", "provider.deploy-aws", False, "未装 [deploy-aws] extra（只有部署方需要）")])]


# 本机两个引擎的 worker 都没有定位到时的停止宽限一行：一项比对都没做，记未查
_GRACE_NO_LOCAL_WORKER = ("·", "backend.worker.grace", False,
                          "未查：midscene: 没有比，本机取不到它的最短收尾宽限：本机没有定位到它的 worker；novaact: 没有比，本机取不到它的"
                          "最短收尾宽限：本机没有定位到它的 worker。只提交、不在本机执行时不需要本机 worker")

# 本机只有 midscene 的 worker、云端停止宽限 120 秒时的停止宽限一行
_GRACE_MIDSCENE_ONLY = ("✓", "backend.worker.grace", False,
                        "midscene: 收尾需 31s ≤ 云端停止宽限 120s；novaact: 没有比，本机取不到它的最短收尾宽限：本机没有定位到它的 "
                        "worker。只提交、不在本机执行时不需要本机 worker")


def test_doctor_cloud_variant_resolution_passes_no_release_version(monkeypatch, capsys):
    """doctor 逐引擎解析默认 variant 时与 submit 一样不取发行版本（variant 名与记录键都不带它，ADR 0038「概念模型」节）：
    交给解析的只有前缀、variant、这一个引擎与 region/profile，每个引擎各问一次；前缀与 region 传的是已解析值。"""
    _fake_locator(monkeypatch, available=())
    _cloud_backend_ok(monkeypatch)
    asked: list[dict] = []

    def resolve(**kw):
        asked.append(kw)
        return {e: _resolution(e, kw["variant"])
                for e in kw["engines"]}
    monkeypatch.setattr(m.compose, "resolve_worker_variant", resolve)
    _stub_stop_timeout(monkeypatch, 120)
    _doctor_cloud_json(capsys)
    assert [kw["engines"] for kw in asked] == [["midscene"], ["novaact"]]
    for kw in asked:
        assert set(kw) == {"prefix", "variant", "engines", "region", "profile"}, kw
        assert (kw["prefix"], kw["variant"], kw["region"]) == ("vfy-", "base", "us-east-1")


def test_doctor_cloud_worker_grace_hands_the_cli_release_to_the_lookup(monkeypatch, capsys):
    """停止宽限比对问本机 worker 的下限时交出命令行工具自己的发行版本（ADR 0037 决策 7 开头一段）：缓存没命中（例如 steps 目录有误、
    engines 段没有问自述）时它真去问，定位链第四级按它取 worker 包。"""
    _fake_locator(monkeypatch, available=("novaact", "midscene"))
    _cloud_backend_ok(monkeypatch)
    _stub_stop_timeout(monkeypatch, 600)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.3")
    graced: list = []
    real_grace = m.compose.engine_min_grace
    monkeypatch.setattr(m.compose, "engine_min_grace", lambda engine, **kw: graced.append((engine, kw)) or real_grace(engine, **kw))
    assert _doctor_cloud_json(capsys)[("backend", "worker.grace")]["ok"]
    assert graced == [("midscene", {"cli_version": "1.5.3"}), ("novaact", {"cli_version": "1.5.3"})]


def test_doctor_cloud_worker_grace_ok_and_skips_engine_without_local_worker(monkeypatch, capsys):
    """两态一测：本机装了的引擎（midscene）下限 ≤ 云端停止宽限 → ✓；本机没装的（novaact）不比，说明写原因。

    不比而非失败：下限是 worker 自报的，本机没这个 worker 就取不到——只提交、不在本机执行的人不该为这一行装运行时。
    比对只对**已解析到 revision** 的引擎做一次 describe（不去猜没解析到的那个引擎）。
    """
    _fake_locator(monkeypatch, available=("midscene",))
    _cloud_backend_ok(monkeypatch)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")
    asked: list[tuple] = []
    _stub_stop_timeout(monkeypatch, 120, asked)
    grace = ("✓", "backend.worker.grace", False, "midscene: 收尾需 31s ≤ 云端停止宽限 120s；novaact: 没有比，本机取不到它的最短收尾"
             "宽限：本机没有定位到它的 worker。只提交、不在本机执行时不需要本机 worker")
    got = cli_exit(capsys, ["doctor", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--json"])
    assert (got.code, json.loads(got.out), got.err) == (0, _doctor_doc(_cloud_ok_rows(grace), True), "")
    assert asked == [("midscene", "arn:midscene:7")]  # 不比的引擎不 describe


def test_doctor_cloud_worker_grace_skips_engine_whose_local_worker_has_another_protocol_version(monkeypatch, capsys):
    """本机 worker 的协议版本与本机不同：它自报的停止宽限下限不按本版本解读，这个引擎不比；查云端不列 engines 组，原因写在这一行，写两边
    的值、不加固定话。"""
    _fake_locator(monkeypatch, available=("novaact", "midscene"))
    _cloud_backend_ok(monkeypatch)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")
    real = m.compose.query_capabilities

    def caps(engine, **kw):
        if engine == "novaact":
            raise _mismatch(engine)
        return real(engine, **kw)

    monkeypatch.setattr(m.compose, "query_capabilities", caps)
    asked: list[tuple] = []
    _stub_stop_timeout(monkeypatch, 120, asked)
    grace = ("✓", "backend.worker.grace", False,
             "midscene: 收尾需 31s ≤ 云端停止宽限 120s；novaact: 没有比，本机取不到它的最短收尾宽限：它的 worker 协议版本不同（引擎 "
             "novaact 的 worker（python -m gherkai_worker_novaact）报出的 worker 协议版本是 1，本机 gherkai 1.5.0 是 2）。"
             "只提交、不在本机执行时不需要本机 worker")
    got = cli_exit(capsys, ["doctor", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--json"])
    assert (got.code, json.loads(got.out), got.err) == (0, _doctor_doc(_cloud_ok_rows(grace), True), "")
    assert asked == [("midscene", "arn:midscene:7")]


def test_doctor_cloud_worker_grace_without_any_local_worker_is_unchecked(monkeypatch, capsys):
    """两个引擎都解析到了镜像、但本机一个对应的 worker 都没有 → 一项比对都没做，整行记未查（ADR 0041 决策四），
    不以 ok=true 的「跳过」冒充查过；说明列逐个引擎写原因，也不去 describe 任何 task-def。人读结果列为 ·。"""
    _fake_locator(monkeypatch, available=())
    _cloud_backend_ok(monkeypatch)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")
    asked: list[tuple] = []
    _stub_stop_timeout(monkeypatch, 120, asked)
    grace = ("·", "backend.worker.grace", False, "未查：midscene: 没有比，本机取不到它的最短收尾宽限：本机没有定位到它的 worker；"
             "novaact: 没有比，本机取不到它的最短收尾宽限：本机没有定位到它的 worker。只提交、不在本机执行时不需要本机 worker")
    rows = _cloud_ok_rows(grace)
    got = cli_exit(capsys, ["doctor", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--json"])
    assert (got.code, json.loads(got.out), got.err) == (0, _doctor_doc(rows, True), "")
    got = cli_exit(capsys, ["doctor", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1"])
    assert (got.code, parse_output(got.out), got.err) == (0, _doctor_human(rows, "自检通过（· 为未查，原因见说明列）"), "")
    assert asked == []


def test_doctor_cloud_worker_grace_single_revision_without_its_local_worker_is_unchecked(monkeypatch, capsys):
    """只解析到 midscene 的镜像、本机只有 novaact 的 worker 时，解析到的引擎本机都取不到：一项比对都没做，整行记未查。
    判据是「解析到的引擎」而不是全部引擎：本机有另一个引擎的 worker 不算做了比对，也不去读任何 task definition。"""
    _fake_locator(monkeypatch, available=("novaact",))
    _cloud_backend_ok(monkeypatch)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")

    def resolve(**kw):
        eng = kw["engines"][0]
        if eng != "midscene":
            raise compose.WorkerVariantError("没有映射", engine=eng)
        return {eng: _resolution(eng, kw["variant"])}
    monkeypatch.setattr(m.compose, "resolve_worker_variant", resolve)
    asked: list[tuple] = []
    _stub_stop_timeout(monkeypatch, 120, asked)
    grace = ("·", "backend.worker.grace", False,
             "未查：midscene: 没有比，本机取不到它的最短收尾宽限：本机没有定位到它的 worker。只提交、不在本机执行时不需要本机 worker")
    rows = [("-", "backend.worker.novaact", False, "没有映射") if key == "backend.worker.novaact" else row
            for row in _cloud_ok_rows(grace) for key in (row[1],)]
    got = cli_exit(capsys, ["doctor", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--json"])
    assert (got.code, json.loads(got.out), got.err) == (0, _doctor_doc(rows, True), "")
    assert asked == []


def test_doctor_cloud_worker_grace_probe_error_with_other_engine_skipped_is_a_result(monkeypatch, capsys):
    """一个引擎读 task-def 出错、另一个本机没有 worker：读 task-def 出错是检查失败、不是未查，整行按已做的部分给结果（可选项失败、
    skipped=false），不比的引擎写原因。"""
    _fake_locator(monkeypatch, available=("midscene",))
    _cloud_backend_ok(monkeypatch)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")
    _stub_stop_timeout(monkeypatch, lambda engine: (_ for _ in ()).throw(RuntimeError("ThrottlingException")))
    grace = ("-", "backend.worker.grace", False, "midscene: 读不到云端为它设的停止宽限（ThrottlingException）；novaact: 没有比，本机取"
             "不到它的最短收尾宽限：本机没有定位到它的 worker。只提交、不在本机执行时不需要本机 worker")
    got = cli_exit(capsys, ["doctor", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--json"])
    assert (got.code, json.loads(got.out), got.err) == (0, _doctor_doc(_cloud_ok_rows(grace), True), "")


def test_doctor_cloud_worker_grace_shortfall_is_optional_gap_not_failure(monkeypatch, capsys):
    """下限 > 云端停止宽限 → `-`（可选能力缺失）、退出码仍 0：这是 ADR 0032 真容器校准结论 4 的既定接受
    （Fargate stopTimeout 有平台上限、Nova 的下限更大），不挡任何一次正常的批量运行，只让它看得见 + 给出抬高的办法。
    处置分两支：未顶到平台上限可抬、顶满即「已知并接受」——部署缺省就是平台硬顶，Nova 在正常后端上恒落这一格，
    只给「抬高」会让用户追一个已接受的残余。"""
    _fake_locator(monkeypatch, available=("novaact", "midscene"))
    _cloud_backend_ok(monkeypatch)
    _stub_stop_timeout(monkeypatch, 120)
    by = _doctor_cloud_json(capsys)
    row = by[("backend", "worker.grace")]
    assert row["ok"] is False and row["required"] is False  # 可选缺失：退出码 0（上面的 expect_rc）
    assert f"novaact: 收尾需 {FAKE_MIN_GRACE_S['novaact']:g}s > 云端停止宽限 120s" in row["detail"]
    # 请部署方执行的命令带 doctor 解析出的前缀与 region（ADR 0041 决策六「照抄的部署命令」一条）
    assert "gherkai deploy --provider aws --prefix vfy- --region us-east-1 --stop-timeout <秒数> … 提高超时配置" in row["detail"]
    assert "已知并接受" in row["detail"]  # 顶满平台上限的那支处置也在（Nova 在部署缺省下恒落此格）
    assert f"midscene: 收尾需 {FAKE_MIN_GRACE_S['midscene']:g}s ≤" in row["detail"]  # 另一个引擎照过
    # 人读形态：- 标可选缺失（同 provider 段可选项）
    _stub_stop_timeout(monkeypatch, 120)
    assert m.main(["doctor", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1"]) == 0
    assert re.search(r"-\s*│\s*backend\.worker\.grace", capsys.readouterr().out)   # 表格：结果列 - 与检查项同行


def test_doctor_cloud_worker_grace_shortfall_consequence_follows_engine(monkeypatch, capsys):
    """缺口的后果按引擎的下限构成分写：Nova 的下限是单个 AI 操作的上界加收尾余量，后果写「停止落在长操作早期」那一种
    极端情形；Midscene 的下限是收尾各段预算之和，与 AI 操作时长无关，不能套 Nova 的推导，只写收尾较慢时可能截断。"""
    _fake_locator(monkeypatch, available=("novaact", "midscene"))
    _cloud_backend_ok(monkeypatch)
    _stub_stop_timeout(monkeypatch, 20)  # 两个引擎的下限都大于它
    detail = _doctor_cloud_json(capsys)[("backend", "worker.grace")]["detail"]
    nova, mids = (next(p for p in detail.split("；") if p.startswith(f"{e}:")) for e in ("novaact", "midscene"))
    assert "AI 操作" in nova and "云端会话超时回收" in nova
    assert "AI 操作" not in mids and "浏览器会话" not in mids
    assert "可能在释放会话或保存产物之前被强制终止" in mids
    assert "gherkai deploy --provider aws --prefix vfy- --region us-east-1 --stop-timeout <秒数> …" in mids  # 处置照给


def test_doctor_cloud_worker_grace_unset_stop_timeout_is_reported(monkeypatch, capsys):
    """云端没为该 container 设 stopTimeout（读回 None）→ 报「无从判断」，不当成 ✓（也不猜平台默认值）。"""
    _fake_locator(monkeypatch, available=("midscene",))
    _cloud_backend_ok(monkeypatch)
    _stub_stop_timeout(monkeypatch, None)
    row = _doctor_cloud_json(capsys)[("backend", "worker.grace")]
    assert row["ok"] is False and "云端没为它设停止宽限" in row["detail"]


def test_doctor_cloud_worker_grace_skips_an_engine_whose_local_worker_is_unavailable(monkeypatch, capsys):
    """取不到本机 worker 的下限（worker 不认能力自述这个入口 / 起不来）：这个引擎不比、说明写原因（与引擎行同一句），不按「够用」放过、
    也不去 describe；解析到的引擎本机都取不到时整行记未查。doctor 是只读自检，一行报到底，不像 run 那样以退出码 2 结束。"""
    _fake_locator(monkeypatch, available=("midscene",))
    _cloud_backend_ok(monkeypatch)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")

    def caps(engine, *, cli_version, **kw):
        m.compose.resolve_worker_cmd(engine, version=cli_version)  # 同真实的查询：先定位，没有定位到即抛出
        raise compose.WorkerSelfDescribeError(engine, 2, "unrecognized arguments: --capabilities", "能力自述")

    monkeypatch.setattr(m.compose, "query_capabilities", caps)
    monkeypatch.setattr(m.compose, "read_task_def_stop_timeout",
                        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("下限都没取到，不该去 describe")))
    grace = ("·", "backend.worker.grace", False,
             "未查：midscene: 没有比，本机取不到它的最短收尾宽限：它的 worker 不可用（引擎 midscene 的能力自述失败（退出码 2）："
             "unrecognized arguments: --capabilities（以 worker 自己的报错为准；若它只报了一句解析错误、没说原因，常见成因是 steps/ "
             "目录里的文件加载失败，或这个 worker 不认能力自述这个入口））；novaact: 没有比，本机取不到它的最短收尾宽限：本机没有定位到"
             "它的 worker。只提交、不在本机执行时不需要本机 worker")
    got = cli_exit(capsys, ["doctor", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--json"])
    assert (got.code, json.loads(got.out), got.err) == (0, _doctor_doc(_cloud_ok_rows(grace), True), "")


# ---- doctor 的必修行 backend.data_versions（ADR 0041 决策四、ADR 0037 决策 7「各入口比什么」的 doctor 一段）----

_LOCAL_DV = m._data_versions.local_data_versions()
# 数据版本没有通过时其后各组的头一行：记为未查，三组之下的行不出现
_AFTER_DATA_VERSIONS = {("backend", "resources"), ("backend", "worker.default"), ("backend", "devices.project")}
_BELOW_THE_GROUPS = {("backend", f"worker.{e}") for e in ("novaact", "midscene")} | {
    ("backend", "worker.any"), ("backend", "worker.grace"), ("backend", "devices.sessions")}


_DV_LABELS = {"run_record_format": "run 记录格式版本", "worker_protocol": "worker 协议版本",
              "backend_interface": "云端后端接口版本"}


def _dv_pairs(backend_side: dict) -> str:
    """说明里逐号列出的「<号名> <后端一半>、本机 <值>」。"""
    return "；".join(f"{_DV_LABELS[f]} {backend_side[f]}、本机 {_LOCAL_DV[f]}" for f in _LOCAL_DV)


def _assert_later_cloud_rows_unchecked(by: dict) -> None:
    for key in _AFTER_DATA_VERSIONS:
        row = by[key]
        assert row["skipped"] is True and row["ok"] is True and row["required"] is False, key
        assert row["detail"] == "未查：后端的数据版本检查未通过", key
    assert not (_BELOW_THE_GROUPS & set(by)), _BELOW_THE_GROUPS & set(by)


def test_doctor_cloud_data_versions_pass_lists_the_three_pairs_and_both_releases(monkeypatch, capsys):
    """三个值都与后端相同：查过且通过；说明逐号列出后端与本机的值、两边的发行版本（另读一次版本戳），结构化字段带两边的三个值。
    这一行排在身份一行之后，其后各组照常检查。"""
    _fake_locator(monkeypatch, available=("novaact", "midscene"))
    _cloud_backend_ok(monkeypatch)
    _stub_stop_timeout(monkeypatch, 10_000)
    reads: list = []
    stub_backend_data_versions(monkeypatch, reads=reads)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.1")
    assert m.main(["doctor", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--json"]) == 0
    checks = json.loads(capsys.readouterr().out)["checks"]
    keys = [(c["section"], c["name"]) for c in checks]
    assert keys.index(("backend", "data_versions")) == keys.index(("aws", "identity")) + 1
    row = checks[keys.index(("backend", "data_versions"))]
    assert row["ok"] is True and row["required"] is True and row["skipped"] is False
    assert row["detail"] == (f"本机与后端的数据版本都相同。{_dv_pairs({f: f'后端 {v}' for f, v in _LOCAL_DV.items()})}"
                             "（后端记下的发行版本：1.5.0；本机 gherkai 1.5.1）")
    assert row["data_versions"] == {"cli": _LOCAL_DV, "backend": _LOCAL_DV}
    assert reads == [("data-versions", "vfy-", "us-east-1", None), ("version", "vfy-", "us-east-1", None)]
    assert not any(c["skipped"] for c in checks if c["section"] == "backend")
    assert all("data_versions" not in c for c in checks if c["name"] != "data_versions")  # 结构化字段只在这一行


def _later_cloud_reads_fail(monkeypatch) -> None:
    """数据版本一行没有通过时，其后各组的读一次都不该发生。"""
    for name in ("preflight_cloud_resources", "read_worker_default", "resolve_worker_variant", "read_device_farm_project"):
        monkeypatch.setattr(m.compose, name, lambda *a, **k: pytest.fail("数据版本没有通过时不该读其后的云端资源"))


@pytest.mark.parametrize("field", list(_DV_LABELS))
def test_doctor_cloud_data_versions_one_number_differs_fails_and_marks_later_cloud_rows_unchecked(monkeypatch, capsys,
                                                                                                    field):
    """后端记下的三个号里任一个与本 CLI 的不同（三对都相同才通过）：必修项未通过（查过，不是未查），退出码 2；说明先点名那个号、只
    陈述事实、不加固定话；其后各组的头一行记为未查、不读，三组之下的行不出现。人读形态：这一行 ✗，其后三行 ·。"""
    _fake_locator(monkeypatch, available=("novaact", "midscene"))
    _cloud_backend_ok(monkeypatch)
    _stub_stop_timeout(monkeypatch, 10_000)
    backend = {**_LOCAL_DV, field: _LOCAL_DV[field] + 1}
    stub_backend_data_versions(monkeypatch, values=backend)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.1")
    _later_cloud_reads_fail(monkeypatch)
    by = _doctor_cloud_json(capsys, expect_rc=2)
    row = by[("backend", "data_versions")]
    assert row["ok"] is False and row["required"] is True and row["skipped"] is False
    assert row["detail"] == (f"{_DV_LABELS[field]}与后端不同。{_dv_pairs({f: f'后端 {v}' for f, v in backend.items()})}"
                             "（后端记下的发行版本：1.5.0；本机 gherkai 1.5.1）")
    assert row["data_versions"] == {"cli": _LOCAL_DV, "backend": backend}
    _assert_later_cloud_rows_unchecked(by)
    assert m.main(["doctor", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1"]) == 2
    out = capsys.readouterr().out
    assert re.search(r"✗\s*│\s*backend\.data_versions\s", out)
    for row_name in ("backend.resources", "backend.worker.default", "backend.devices.project"):
        assert re.search(r"·\s*│\s*" + re.escape(row_name) + r"\s", out), row_name


@pytest.mark.parametrize("found, excerpt, lead", [
    (False, None, "在区域 us-east-1 的 /vfy-backend/data-versions 读不到这个后端记下的数据版本。"),
    (True, "v1", "/vfy-backend/data-versions 的内容读不懂：v1。"),
], ids=["not-recorded", "unreadable"])
def test_doctor_cloud_data_versions_without_backend_values_is_checked_and_not_passed(monkeypatch, capsys, found, excerpt,
                                                                                     lead):
    """参数不存在或内容读不懂：查过、未通过（必修项失败），后端一侧没有值，结构化字段的 backend 为 null；其后各组记为未查。"""
    _fake_locator(monkeypatch, available=("novaact", "midscene"))
    _cloud_backend_ok(monkeypatch)
    stub_backend_data_versions(monkeypatch, found=found, excerpt=excerpt,
                               release=m._data_versions.BackendRelease(m._data_versions.ReleaseRecord.NOT_RECORDED))
    monkeypatch.setattr(m, "_installed_version", lambda: None)
    by = _doctor_cloud_json(capsys, expect_rc=2)
    row = by[("backend", "data_versions")]
    assert row["ok"] is False and row["required"] is True and row["skipped"] is False
    side = "后端未记下" if not found else "后端读不懂"
    clause = "这个前缀与区域下也没有记下发行版本" if not found else "后端没有记下发行版本"
    assert row["detail"] == f"{lead}{_dv_pairs({f: side for f in _LOCAL_DV})}（{clause}；本机 gherkai 未知）"
    assert row["data_versions"] == {"cli": _LOCAL_DV, "backend": None}
    _assert_later_cloud_rows_unchecked(by)


def test_doctor_cloud_data_versions_read_error_is_a_failure_not_unchecked(monkeypatch, capsys):
    """读数据版本参数本身出错（权限、网络）：检查失败而不是未查——ok=false、skipped=false，必修项失败以退出码 2 结束；说明点名参数、
    区域与原错误。读函数是真的，只把建 ssm client 的钩子换成抛权限错误的 client。其后各组记为未查。"""
    from botocore.exceptions import ClientError

    class _DeniedSsm:
        def get_parameter(self, Name):
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "not authorized"}}, "GetParameter")

    _fake_locator(monkeypatch, available=("novaact", "midscene"))
    _cloud_backend_ok(monkeypatch)
    monkeypatch.setattr(m._data_versions, "read_backend_data_versions", _REAL_READ_BACKEND_DATA_VERSIONS)
    monkeypatch.setattr(m.compose, "_make_ssm_client", lambda **kw: _DeniedSsm())
    _later_cloud_reads_fail(monkeypatch)
    by = _doctor_cloud_json(capsys, expect_rc=2)
    row = by[("backend", "data_versions")]
    assert row["ok"] is False and row["skipped"] is False and row["required"] is True
    assert "/vfy-backend/data-versions" in row["detail"] and "us-east-1" in row["detail"]
    assert "AccessDeniedException" in row["detail"]
    assert row["data_versions"] == {"cli": _LOCAL_DV, "backend": None}
    _assert_later_cloud_rows_unchecked(by)


_REAL_READ_BACKEND_DATA_VERSIONS = m._data_versions.read_backend_data_versions  # 导入本模块时取真函数：用例里可能已换成替身


def test_doctor_cloud_data_versions_unexpected_error_is_a_failure_without_a_traceback(monkeypatch, capsys):
    """读的一步抛出 AWS 错误之外的异常（如缺 boto3）：这一行同样是检查失败，说明点名参数与原错误，doctor 照常输出各行、不打回溯。"""
    _fake_locator(monkeypatch, available=("novaact", "midscene"))
    _cloud_backend_ok(monkeypatch)

    def _no_boto3(**kw):
        raise ImportError("No module named 'boto3'")
    monkeypatch.setattr(m._data_versions, "read_backend_data_versions", _no_boto3)
    _later_cloud_reads_fail(monkeypatch)
    by = _doctor_cloud_json(capsys, expect_rc=2)
    row = by[("backend", "data_versions")]
    assert row["ok"] is False and row["skipped"] is False and row["required"] is True
    assert row["detail"] == "读取 /vfy-backend/data-versions（这个后端记下的数据版本）出错：No module named 'boto3'"
    assert row["data_versions"] == {"cli": _LOCAL_DV, "backend": None}
    _assert_later_cloud_rows_unchecked(by)


def test_doctor_and_cloud_commands_read_the_same_result_but_doctor_has_its_own_sentences(monkeypatch, capsys, tmp_path):
    """给普通云端命令与 doctor 注入同一份读取结果：参数不存在时两边都点名非缺省前缀的完整路径与实际所用的区域；参数可读而协议版本
    不同时，云端提交以带固定话的那一句结束，doctor 各行都不带固定话，`backend.data_versions` 的说明仍列三对值与两边的发行版本。"""
    from gherkai_core.data_versions import DATA_VERSIONS_MUST_MATCH

    _fake_locator(monkeypatch, available=("novaact", "midscene"))
    _cloud_backend_ok(monkeypatch)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.1")
    nothing = m._data_versions.BackendRelease(m._data_versions.ReleaseRecord.NOT_RECORDED)
    stub_backend_data_versions(monkeypatch, found=False, release=nothing)
    where = "在区域 eu-west-1 的 /acme-backend/data-versions 读不到这个后端记下的数据版本"
    assert m.main(["status", "r1", "--backend", "cloud", "--prefix", "acme-", "--region", "eu-west-1"]) == 2
    assert where in capsys.readouterr().err
    assert m.main(["doctor", "--backend", "cloud", "--prefix", "acme-", "--region", "eu-west-1", "--json"]) == 2
    checks = json.loads(capsys.readouterr().out)["checks"]
    by = {(c["section"], c["name"]): c for c in checks}
    assert by[("backend", "data_versions")]["detail"].startswith(where)
    assert not any(DATA_VERSIONS_MUST_MATCH in c["detail"] for c in checks)

    backend = {**_LOCAL_DV, "worker_protocol": _LOCAL_DV["worker_protocol"] + 1}
    stub_backend_data_versions(monkeypatch, values=backend)
    assert m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud", "--prefix", "acme-",
                   "--region", "eu-west-1"]) == 2
    assert capsys.readouterr().err.rstrip().endswith(DATA_VERSIONS_MUST_MATCH)
    assert m.main(["doctor", "--backend", "cloud", "--prefix", "acme-", "--region", "eu-west-1", "--json"]) == 2
    checks = json.loads(capsys.readouterr().out)["checks"]
    assert not any(DATA_VERSIONS_MUST_MATCH in c["detail"] for c in checks)
    detail = {(c["section"], c["name"]): c for c in checks}[("backend", "data_versions")]["detail"]
    assert _dv_pairs({f: f"后端 {v}" for f, v in backend.items()}) in detail
    assert detail.endswith("（后端记下的发行版本：1.5.0；本机 gherkai 1.5.1）")


def test_doctor_provider_section_comes_from_provider_doctor(monkeypatch, capsys):
    """查云端、装了 deploy-aws extra → 经 provider 接缝调它的 doctor(args)，provider 报的必修项失败让整体以退出码 2 结束；人读尾行单独
    点出部署工具链有缺口。"""
    _fake_locator(monkeypatch, available=("midscene",))
    _cloud_backend_ok(monkeypatch)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")
    _stub_stop_timeout(monkeypatch, 120)
    _provider_with_doctor(monkeypatch, [
        {"name": "node", "ok": False, "required": True, "detail": "找不到 node：需要 Node ≥ 22"},
        {"name": "container-engine", "ok": False, "required": False, "detail": "docker 未装"}])
    rows = _cloud_ok_rows(_GRACE_MIDSCENE_ONLY, provider=[("✗", "provider.node", True, "找不到 node：需要 Node ≥ 22"),
                                                          ("-", "provider.container-engine", False, "docker 未装")])
    got = cli_exit(capsys, ["doctor", "--prefix", "vfy-", "--region", "us-east-1", "--json"])
    assert (got.code, json.loads(got.out), got.err) == (2, _doctor_doc(rows, False), "")  # provider 不给 skipped 即 false
    got = cli_exit(capsys, ["doctor", "--prefix", "vfy-", "--region", "us-east-1"])
    assert (got.code, parse_output(got.out), got.err) == (2, _doctor_human(
        rows, "部署工具链有缺口（provider 段）：只影响 gherkai deploy / push-worker，不影响提交与本机运行",
        "自检有失败项（✗ 为必修；- 为可选能力缺失）"), "")


def _provider_with_doctor(monkeypatch, checks):
    class _Prov:
        name = "aws"

        def doctor(self, args):
            return checks
    monkeypatch.setattr(m._deploy, "provider_entry_points", lambda: [object()])
    monkeypatch.setattr(m._deploy, "resolve_provider", lambda name, *, accepts_provider_option: (_Prov(), "aws", None))


def test_doctor_provider_reported_skipped_is_kept_but_never_masks_a_failure(monkeypatch, capsys):
    """provider 自检项可带可选的 skipped（ADR 0037 决策 6 的契约）：给 true 且 ok=true 的记未查（required 一并落为 false）；
    同时给 skipped=true 与 ok=false 的按它报告的问题输出——skipped 记 false，ok 与 required 照它给的，免得标记盖住失败。"""
    _fake_locator(monkeypatch, available=("midscene",))
    _cloud_backend_ok(monkeypatch)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")
    _stub_stop_timeout(monkeypatch, 120)
    _provider_with_doctor(monkeypatch, [
        {"name": "node", "ok": True, "required": True, "skipped": True, "detail": "未查：本机不部署"},
        {"name": "cdk", "ok": False, "required": True, "skipped": True, "detail": "找不到 cdk"},
        {"name": "container-engine", "ok": True, "detail": "docker 可用"}])
    rows = _cloud_ok_rows(_GRACE_MIDSCENE_ONLY, provider=[("·", "provider.node", False, "未查：本机不部署"),
                                                          ("✗", "provider.cdk", True, "找不到 cdk"),
                                                          ("✓", "provider.container-engine", False, "docker 可用")])
    got = cli_exit(capsys, ["doctor", "--prefix", "vfy-", "--region", "us-east-1", "--json"])
    assert (got.code, json.loads(got.out), got.err) == (2, _doctor_doc(rows, False), "")  # cdk 那行仍是必修失败
    got = cli_exit(capsys, ["doctor", "--prefix", "vfy-", "--region", "us-east-1"])
    assert (got.code, parse_output(got.out), got.err) == (2, _doctor_human(
        rows, "部署工具链有缺口（provider 段）：只影响 gherkai deploy / push-worker，不影响提交与本机运行", FAILED_TAIL), "")


def test_doctor_provider_without_self_check_is_unchecked(monkeypatch, capsys):
    """查云端、装上的 provider 不提供自检 → 以 provider 名作项名的一行记未查（有没有装已查到，未查的是部署工具链自检）；
    自检本身抛错则是检查失败（可选）、不是未查。"""
    _fake_locator(monkeypatch, available=("midscene",))
    _cloud_backend_ok(monkeypatch)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")
    _stub_stop_timeout(monkeypatch, 120)

    class _NoDoctor:
        name = "aws"
    monkeypatch.setattr(m._deploy, "provider_entry_points", lambda: [object()])
    monkeypatch.setattr(m._deploy, "resolve_provider", lambda name, *, accepts_provider_option: (_NoDoctor(), "aws", None))
    got = cli_exit(capsys, ["doctor", "--prefix", "vfy-", "--region", "us-east-1", "--json"])
    rows = _cloud_ok_rows(_GRACE_MIDSCENE_ONLY, provider=[("·", "provider.aws", False, "provider 未提供自检")])
    assert (got.code, json.loads(got.out), got.err) == (0, _doctor_doc(rows, True), "")

    class _Boom:
        name = "aws"

        def doctor(self, args):
            raise RuntimeError("node 版本解析失败")
    monkeypatch.setattr(m._deploy, "resolve_provider", lambda name, *, accepts_provider_option: (_Boom(), "aws", None))
    got = cli_exit(capsys, ["doctor", "--prefix", "vfy-", "--region", "us-east-1", "--json"])
    rows = _cloud_ok_rows(_GRACE_MIDSCENE_ONLY, provider=[("-", "provider.aws", False, "provider 自检出错：node 版本解析失败")])
    assert (got.code, json.loads(got.out), got.err) == (0, _doctor_doc(rows, True), "")


def _every_row_checked(monkeypatch):
    """云端各项查过、provider 自检三项都给了结果、停止宽限比到了：整张表没有未查的行。"""
    _fake_locator(monkeypatch, available=("novaact", "midscene"))
    _cloud_backend_ok(monkeypatch)
    _stub_stop_timeout(monkeypatch, 10_000)
    _provider_with_doctor(monkeypatch, [{"name": n, "ok": True, "detail": "可用"} for n in ("node", "cdk", "container-engine")])


def test_doctor_tail_line_explains_unchecked_mark_only_when_present(monkeypatch, capsys):
    """尾行只在有未查行时点明 ·：表里没有未查的行时既没有 · 也不出这句。"""
    _every_row_checked(monkeypatch)
    by = _doctor_cloud_json(capsys)
    assert not any(c["skipped"] for c in by.values())
    assert m.main(["doctor", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1"]) == 0
    out = capsys.readouterr().out
    assert "·" not in out and out.rstrip().endswith("自检通过")


def test_doctor_tail_line_on_failure_without_unchecked_rows_omits_unchecked_mark(monkeypatch, capsys):
    """必修项失败、但表里没有未查的行：退出码 2，尾行只注 ✗ 与 -，不出 · 的说明——这句跟着未查的行出现，不跟着失败出现。"""
    _every_row_checked(monkeypatch)
    monkeypatch.setattr(m.compose, "preflight_cloud_resources", lambda **kw: "events 表 vfy-events 不存在")
    by = _doctor_cloud_json(capsys, expect_rc=2)
    assert by[("backend", "resources")]["ok"] is False and by[("backend", "resources")]["required"] is True
    assert not any(c["skipped"] for c in by.values())
    assert m.main(["doctor", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1"]) == 2
    out = capsys.readouterr().out
    assert re.search(r"✗\s*│\s*backend\.resources\s", out)
    assert "·" not in out and out.rstrip().endswith("自检有失败项（✗ 为必修；- 为可选能力缺失）")


_REAL_USE_COLOR = textui.use_color  # 导入本模块时取真实的颜色策略：autouse 夹具在每条用例里把它换成固定关色


# 结果列各符号上色时的 SGR 参数：✓ 绿、✗ 红、- 黄、· 淡显
_MARK_SGR = {"✓": "32", "✗": "31", "-": "33", "·": "2"}


def test_doctor_colors_unchecked_mark_dim_and_honours_no_color(monkeypatch, capsys):
    """颜色开着时（FORCE_COLOR）结果列按语义上色：· 淡显、✓ 绿、- 黄，表里别处不带 ANSI 序列；NO_COLOR 为非空值时（与 FORCE_COLOR
    同时设也一样）不发任何 ANSI 序列，符号与文字照旧；颜色开着时 --json 也不带 ANSI、整段可解析。颜色策略用真实的那份。表里有未查行的
    情形取查云端：本机没有对应的 worker 时停止宽限一行与没装部署 provider 时的 provider 一行都记未查。三种都比整份出口：上色的那一次
    按先后取出每段「SGR 序列、文字、复位」的（参数, 文字）整份比对，再把这些段换回文字、按格比整份输出，余下的 ANSI 序列会让解析失败。"""
    _fake_locator(monkeypatch, available=())
    _cloud_backend_ok(monkeypatch)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")
    _stub_stop_timeout(monkeypatch, 120)
    monkeypatch.setattr(textui, "use_color", _REAL_USE_COLOR)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("TERM", raising=False)
    monkeypatch.setenv("FORCE_COLOR", "1")
    cloud = ["doctor", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1"]
    rows = _cloud_ok_rows(_GRACE_NO_LOCAL_WORKER)
    tail = "自检通过（· 为未查，原因见说明列）"
    got = cli_exit(capsys, cloud)
    styled = re.compile(r"\x1b\[([0-9;]*)m([^\x1b]*)\x1b\[0m")
    assert (got.code, styled.findall(got.out), parse_output(styled.sub(r"\2", got.out)), got.err) == (
        0, [(_MARK_SGR[mark], mark) for mark, *_ in rows], _doctor_human(rows, tail), "")
    monkeypatch.setenv("NO_COLOR", "1")
    got = cli_exit(capsys, cloud)
    assert (got.code, parse_output(got.out), got.err) == (0, _doctor_human(rows, tail), "")
    monkeypatch.delenv("NO_COLOR")
    got = cli_exit(capsys, [*cloud, "--json"])
    assert (got.code, json.loads(got.out), got.err) == (0, _doctor_doc(rows, True), "")


def test_doctor_cloud_credential_failure_is_required_and_exits_2(monkeypatch, capsys):
    """凭证探针抛 → aws.identity 必修失败、占位行 backend.reachability 记未查（ok=true、required=false：失败由上一行报，
    这一行不重复报问题）、以退出码 2 结束；不去碰后端。人读形态：上一行 ✗、占位行 ·。"""
    _fake_locator(monkeypatch); _no_provider(monkeypatch)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")
    monkeypatch.setattr(m.compose, "probe_aws_identity", lambda **kw: (_ for _ in ()).throw(RuntimeError("Unable to locate credentials")))
    touched: list = []
    stub_backend_data_versions(monkeypatch, reads=touched)
    rows = [*_cloud_ok_rows(None)[:3],
            ("✗", "aws.identity", True, "AWS 凭证不可用：Unable to locate credentials（凭证取自 --profile、环境变量 AWS_PROFILE 或配置"
                                        "文件 [common] profile 指定的 profile，都没有给时取 AWS SDK 缺省的凭证来源）。请在这一来源配置"
                                        "可用的凭证（已过期的先刷新），再重新运行 doctor"),
            ("·", "backend.reachability", False, "未查：AWS 身份检查未通过"),
            ("·", "provider.deploy-aws", False, "未装 [deploy-aws] extra（只有部署方需要）")]
    got = cli_exit(capsys, ["doctor", "--prefix", "vfy-", "--region", "us-east-1", "--json"])
    assert (got.code, json.loads(got.out), got.err) == (2, _doctor_doc(rows, False), "")
    assert touched == []
    got = cli_exit(capsys, ["doctor", "--prefix", "vfy-", "--region", "us-east-1"])
    assert (got.code, parse_output(got.out), got.err) == (2, _doctor_human(rows, FAILED_TAIL), "")


def test_doctor_cloud_missing_default_pointer_is_required_failure(monkeypatch, capsys):
    _fake_locator(monkeypatch); _no_provider(monkeypatch)
    monkeypatch.setattr(m.compose, "probe_aws_identity", lambda **kw: {"account": "x", "arn": "arn", "region": kw["region"]})
    stub_backend_data_versions(monkeypatch)
    monkeypatch.setattr(m.compose, "preflight_cloud_resources", lambda **kw: None)
    monkeypatch.setattr(m.compose, "read_worker_default", lambda **kw: None)
    _stub_device_farm(monkeypatch)
    assert m.main(["doctor", "--prefix", "vfy-", "--region", "us-east-1", "--json"]) == 2
    by = {(c["section"], c["name"]): c for c in json.loads(capsys.readouterr().out)["checks"]}
    assert not by[("backend", "worker.default")]["ok"] and "gherkai deploy" in by[("backend", "worker.default")]["detail"]
    assert ("backend", "worker.any") not in by  # 指针都没有，不再逐引擎
    # 设备支持与 worker 镜像无关：默认指针缺失时设备两行照查（这里 SSM 没有项目 ARN，只出 devices.project 一行）
    assert ("backend", "devices.project") in by


@pytest.mark.parametrize("value", [" base ", "base\n", "   "])
def test_doctor_cloud_default_pointer_that_is_not_a_valid_name_is_required_failure(monkeypatch, capsys, value):
    """默认指针读到的原值整串核（与提交时解析默认指针同一处校验）：带首尾空白或只含空白的值不标为可用，点名参数路径、不再逐引擎解析。"""
    _fake_locator(monkeypatch); _no_provider(monkeypatch)
    monkeypatch.setattr(m.compose, "probe_aws_identity", lambda **kw: {"account": "x", "arn": "arn", "region": kw["region"]})
    stub_backend_data_versions(monkeypatch)
    monkeypatch.setattr(m.compose, "preflight_cloud_resources", lambda **kw: None)
    monkeypatch.setattr(m.compose, "read_worker_default", lambda **kw: value)
    resolved: list = []
    monkeypatch.setattr(m.compose, "resolve_worker_variant", lambda **kw: resolved.append(kw))
    _stub_device_farm(monkeypatch)
    assert m.main(["doctor", "--prefix", "vfy-", "--region", "us-east-1", "--json"]) == 2
    by = {(c["section"], c["name"]): c for c in json.loads(capsys.readouterr().out)["checks"]}
    row = by[("backend", "worker.default")]
    assert not row["ok"] and row["required"] is True
    assert "/vfy-backend/worker-default" in row["detail"] and "variant 名不合法" in row["detail"]
    assert resolved == [] and ("backend", "worker.any") not in by


# ---- doctor --backend cloud 的设备支持两行（ADR 0051 决策 6 泄漏护栏、决策 10；项名见 docs/internals/cli-json-contract.md）----

_DF_PROJECT = "arn:aws:devicefarm:us-west-2:123456789012:project:proj-1"
_DF_SESSION_QUEUED = "arn:aws:devicefarm:us-west-2:123456789012:session:proj-1/sess-1/00000"
_DF_SESSION_RUNNING = "arn:aws:devicefarm:us-west-2:123456789012:session:proj-1/sess-2/00000"


def _doctor_devices_cloud(monkeypatch, capsys, **stub):
    """云端 doctor 其余各项摆成 ok（本机不装 worker：停止宽限整行记未查、不去 describe），只留设备两行做变量；退出码恒为 0——
    设备行全是可选项，任何结果都不改退出码。返回（按 (section, name) 索引的检查项, 替身的调用记录）。"""
    _fake_locator(monkeypatch, available=())
    _cloud_backend_ok(monkeypatch)
    calls = _stub_device_farm(monkeypatch, **stub)
    return _doctor_cloud_json(capsys, expect_rc=0), calls


def test_doctor_cloud_devices_not_enabled_is_one_optional_row(monkeypatch, capsys):
    """SSM 没有项目 ARN → 只出 `backend.devices.project` 一行「部署未启用设备支持」，可选（`-`）、退出码不变，不去列举会话。
    SSM 读用后端的区域与 prefix（Device Farm 的固定区域只用于 Device Farm 客户端，SSM 仍在后端区域）。"""
    by, calls = _doctor_devices_cloud(monkeypatch, capsys)
    row = by[("backend", "devices.project")]
    assert row["ok"] is False and row["required"] is False
    assert "部署未启用设备支持" in row["detail"] and "gherkai deploy" in row["detail"]
    assert ("backend", "devices.sessions") not in by
    assert calls["list"] == []
    assert [(kw["prefix"], kw["region"]) for kw in calls["read"]] == [("vfy-", "us-east-1")]
    # 人读形态：结果列 - 与检查项同行；整体仍是「自检通过」
    _stub_device_farm(monkeypatch)
    assert m.main(["doctor", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1"]) == 0
    out = capsys.readouterr().out
    assert re.search(r"-\s*│\s*backend\.devices\.project", out) and "自检通过" in out


# doctor 解析出 profile 的几种给法：（命令行另给的选项，另设的环境变量，项目配置文件 [common] 里的 profile，doctor 解析出的 profile，
# 停止命令末尾那一段）。只设 AWS_DEFAULT_PROFILE 时 profile 交给 SDK 的缺省、命令里不带；给它一个值，命令若带了 SDK 缺省的 profile 名就
# 照得出
_DOCTOR_PROFILE_CASES = [
    pytest.param(["--profile", "team dev"], {}, None, "team dev", " --profile 'team dev'", id="option"),
    pytest.param(["--profile=-qa"], {}, None, "-qa", " --profile=-qa", id="option-leading-dash"),
    pytest.param([], {}, "team dev", "team dev", " --profile 'team dev'", id="config-file"),
    pytest.param([], {"AWS_PROFILE": "env prof"}, None, "env prof", " --profile 'env prof'", id="AWS_PROFILE"),
    pytest.param([], {"AWS_DEFAULT_PROFILE": "sdk prof"}, None, None, "", id="AWS_DEFAULT_PROFILE-only"),
]


@pytest.mark.parametrize("options, env, config_profile, profile, shown", _DOCTOR_PROFILE_CASES)
def test_doctor_cloud_devices_lists_open_sessions_with_console_link_and_stop_command(tmp_path, monkeypatch, capsys, options, env,
                                                                                    config_profile, profile, shown):
    """有未到 COMPLETED 的会话（含排队中）→ `backend.devices.sessions` 逐条给会话 ARN、状态、控制台链接与 us-west-2 的停止命令；
    有残留只标 `-`（正在执行的 run 也有会话，doctor 判断不了是否仍在使用），退出码不变。控制台链接与 explain 同一份拼法。
    停止命令里的 profile 与云端 gherkai 命令同一条规则（ADR 0041 决策六「照抄的云端命令」一条）：doctor 解析出了 profile 就带上同一个
    名字，不论取自命令行选项、环境变量 AWS_PROFILE 还是项目配置文件；值带空格时加引号、以连字符开头时写成 `--profile=值`（aws 才把它
    当作这个选项的值），放在每条停止命令的末尾；交给 SDK 缺省时不带。doctor 自己的读与列举用的是同一个解析出的 profile。"""
    from gherkai_runtime.devicefarm import OpenSession

    # 用到的几个 profile 都在临时的 AWS 配置文件里（名字带空格的加引号，botocore 按 shell 的分词读节名），不读本机的配置
    aws_config = tmp_path / "aws-config"
    aws_config.write_text("".join(f"[profile {name}]\nregion = us-east-1\n"
                                  for name in ('"team dev"', "-qa", '"env prof"', '"sdk prof"')), encoding="utf-8")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(aws_config))
    monkeypatch.delenv("GHERKAI_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    if config_profile is not None:
        (tmp_path / "gherkai.toml").write_text(f'[common]\nprofile = "{config_profile}"\n', encoding="utf-8")
    sessions = [OpenSession(arn=_DF_SESSION_QUEUED, name="gherkai-r1-s1", status="PENDING", created=None),
                OpenSession(arn=_DF_SESSION_RUNNING, name=None, status="RUNNING", created=None)]
    _fake_locator(monkeypatch, available=())
    _cloud_backend_ok(monkeypatch)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")
    calls = _stub_device_farm(monkeypatch, arn=_DF_PROJECT, sessions=sessions)
    got = cli_exit(capsys, ["doctor", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", *options, "--json"])
    console = "https://us-west-2.console.aws.amazon.com/devicefarm/home?region=us-west-2#/mobile/projects/proj-1/sessions/"
    stop = "停止命令 aws devicefarm stop-remote-access-session --region us-west-2 --arn "
    config_file = None if config_profile is None else str((tmp_path / "gherkai.toml").resolve())
    rows = _cloud_ok_rows(_GRACE_NO_LOCAL_WORKER, config_file=config_file, devices=[
        ("✓", "backend.devices.project", False, f"Device Farm 项目 {_DF_PROJECT}（us-west-2）"),
        ("-", "backend.devices.sessions", False,
         "2 个远程访问会话未结束（排队中的也计在内）。正在执行的 run 也有会话，停止前请确认没有 run 在使用它；没有 run 使用的"
         "会话会继续计费并占用设备，最长到 Device Farm 的 150 分钟上限。可在控制台查看，或用各条的停止命令停止（需要 "
         "devicefarm:StopRemoteAccessSession 权限）："
         f"{_DF_SESSION_QUEUED}（状态 PENDING，名称 gherkai-r1-s1），控制台 {console}sess-1，{stop}{_DF_SESSION_QUEUED}{shown}；"
         f"{_DF_SESSION_RUNNING}（状态 RUNNING），控制台 {console}sess-2，{stop}{_DF_SESSION_RUNNING}{shown}")])
    assert (got.code, json.loads(got.out), got.err) == (0, _doctor_doc(rows, True), "")
    # 列举用 SSM 读到的项目 ARN；读 SSM 记录与列举的凭证都用 doctor 解析出的 profile
    assert calls["list"] == [(_DF_PROJECT, profile)]
    assert [kw["profile"] for kw in calls["read"]] == [profile]


@pytest.mark.parametrize("zone, created", [
    pytest.param("Asia/Shanghai", "2026-10-29 16:00:07", id="east8"),
    pytest.param("UTC", "2026-10-29 08:00:07", id="utc"),
])
def test_doctor_cloud_devices_writes_the_session_creation_time_in_the_local_zone(monkeypatch, capsys, request, zone, created):
    """`backend.devices.sessions` 里每个会话的「创建于 <时刻>」：服务返回的时刻换算到本机时区、写到秒（ADR 0047「渲染面单点」条），
    不足一秒的部分舍去；不带时区的（无从知道是哪一刻）原样给出、不换算；服务没有返回时不写这一项。本机时区东八区与 UTC 各一组。
    `--json` 里这一项整份与样例相同，文本形态的表里这一行是同一句说明；两种形态的标准错误都为空、退出码 0。"""
    import time as _time
    from datetime import datetime, timezone

    from gherkai_runtime.devicefarm import OpenSession

    monkeypatch.setenv("TZ", zone)
    _time.tzset()
    request.addfinalizer(lambda: (monkeypatch.undo(), _time.tzset()))
    naive = "arn:aws:devicefarm:us-west-2:123456789012:session:proj-1/sess-3/00000"
    sessions = [OpenSession(arn=_DF_SESSION_QUEUED, name="gherkai-r1-s1", status="PENDING",
                            created=datetime(2026, 10, 29, 8, 0, 7, 961520, tzinfo=timezone.utc)),
                OpenSession(arn=_DF_SESSION_RUNNING, name=None, status="RUNNING", created=None),
                OpenSession(arn=naive, name=None, status="PENDING", created=datetime(2026, 10, 29, 8, 0, 7))]
    _fake_locator(monkeypatch, available=())
    _cloud_backend_ok(monkeypatch)
    _stub_device_farm(monkeypatch, arn=_DF_PROJECT, sessions=sessions)
    console = "https://us-west-2.console.aws.amazon.com/devicefarm/home?region=us-west-2#/mobile/projects/proj-1/sessions/"
    stop = "停止命令 aws devicefarm stop-remote-access-session --region us-west-2 --arn "
    detail = ("3 个远程访问会话未结束（排队中的也计在内）。正在执行的 run 也有会话，停止前请确认没有 run 在使用它；没有 run 使用的会话"
              "会继续计费并占用设备，最长到 Device Farm 的 150 分钟上限。可在控制台查看，或用各条的停止命令停止（需要 "
              "devicefarm:StopRemoteAccessSession 权限）："
              f"{_DF_SESSION_QUEUED}（状态 PENDING，名称 gherkai-r1-s1，创建于 {created}），控制台 {console}sess-1，"
              f"{stop}{_DF_SESSION_QUEUED}；"
              f"{_DF_SESSION_RUNNING}（状态 RUNNING），控制台 {console}sess-2，{stop}{_DF_SESSION_RUNNING}；"
              f"{naive}（状态 PENDING，创建于 2026-10-29T08:00:07），控制台 {console}sess-3，{stop}{naive}")
    argv = ["doctor", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1"]
    assert m.main([*argv, "--json"]) == 0
    json_out, json_err = capsys.readouterr()
    by = {(c["section"], c["name"]): c for c in json.loads(json_out)["checks"]}
    assert by[("backend", "devices.sessions")] == {"section": "backend", "name": "devices.sessions", "ok": False,
                                                   "required": False, "skipped": False, "detail": detail}
    assert m.main(argv) == 0
    text_out, text_err = capsys.readouterr()
    [line] = [line for line in text_out.splitlines() if "backend.devices.sessions" in line]
    assert [c.strip() for c in line.strip("│").split("│")] == ["-", "backend.devices.sessions", detail]
    assert (json_err, text_err) == ("", "")


@pytest.mark.parametrize("value", [_DF_PROJECT + "\n", f" {_DF_PROJECT} ", "   "])
def test_doctor_cloud_devices_project_value_that_is_not_a_valid_arn_fails_the_row(monkeypatch, capsys, value):
    """项目参数读到的原值整串核（`compose.check_device_farm_project`，与提交侧、部署命令同一个校验）：带首尾空白或只含空白的值让
    `backend.devices.project` 一行失败（仍是可选项、退出码不变），说明点名参数路径与读到的值、请部署方重新运行 gherkai deploy；
    不拿它列举会话，会话一行不出现。"""
    by, calls = _doctor_devices_cloud(monkeypatch, capsys, arn=value)
    row = by[("backend", "devices.project")]
    assert row["ok"] is False and row["required"] is False and row["skipped"] is False
    with pytest.raises(compose.DeviceFarmProjectInvalid) as fact:
        compose.check_device_farm_project("vfy-", value)
    assert row["detail"].startswith(str(fact.value)) and "/vfy-backend/device-farm-project" in row["detail"]
    assert "请部署方重新运行 gherkai deploy" in row["detail"]
    assert ("backend", "devices.sessions") not in by and calls["list"] == []


def test_doctor_cloud_devices_without_open_sessions_passes(monkeypatch, capsys):
    by, _calls = _doctor_devices_cloud(monkeypatch, capsys, arn=_DF_PROJECT, sessions=[])
    row = by[("backend", "devices.sessions")]
    assert row["ok"] is True and row["required"] is False and "没有未结束的远程访问会话" in row["detail"]


def test_doctor_cloud_devices_access_denied_is_its_own_row(monkeypatch, capsys):
    """当前凭证没有列举会话的权限 → `backend.devices.sessions` 单独一行说明缺哪项权限，可选、退出码不变；项目行照常通过。"""
    from gherkai_runtime.devicefarm import DeviceFarmAccessDenied

    by, _calls = _doctor_devices_cloud(monkeypatch, capsys, arn=_DF_PROJECT,
                                       list_error=DeviceFarmAccessDenied("ListRemoteAccessSessions", "AccessDeniedException"))
    assert by[("backend", "devices.project")]["ok"] is True
    row = by[("backend", "devices.sessions")]
    assert row["ok"] is False and row["required"] is False
    assert "权限" in row["detail"] and "devicefarm:ListRemoteAccessSessions" in row["detail"] and "us-west-2" in row["detail"]


def test_doctor_cloud_devices_other_failures_land_in_detail(monkeypatch, capsys):
    """其余失败（限流、网络、服务端故障）原样转述进对应那行，不当成「没有会话」或「未启用」：列举失败报在会话行；
    读 SSM 失败报在项目行、点名读的参数路径，且不再列举。两种都只标 `-`，与停止宽限一行的读失败同一处置。"""
    by, _calls = _doctor_devices_cloud(monkeypatch, capsys, arn=_DF_PROJECT, list_error=RuntimeError("Rate exceeded"))
    row = by[("backend", "devices.sessions")]
    assert row["ok"] is False and row["required"] is False and "Rate exceeded" in row["detail"]
    assert "没有未结束" not in row["detail"]
    assert "重新运行 doctor" in row["detail"] and "请部署方重新执行 gherkai deploy" in row["detail"]  # 怎么办

    by, calls = _doctor_devices_cloud(monkeypatch, capsys, arn=_DF_PROJECT, read_error=RuntimeError("Could not connect to the endpoint URL"))
    row = by[("backend", "devices.project")]
    assert row["ok"] is False and row["required"] is False
    assert "Could not connect" in row["detail"] and "/vfy-backend/device-farm-project" in row["detail"]
    assert "重新运行 doctor" in row["detail"] and "权限" not in row["detail"]  # 网络问题不说成权限问题
    assert "部署未启用设备支持" not in row["detail"]  # 读不到不等于没有
    assert ("backend", "devices.sessions") not in by and calls["list"] == []


def test_doctor_cloud_devices_project_read_access_denied_names_permission(monkeypatch, capsys):
    """读 SSM 项目记录遇无权限（自定义的窄 SSM 策略没覆盖新参数）：项目行点名 ssm:GetParameter 与参数路径，不把它说成凭证或网络
    问题，仍只标 `-`、不再列举。"""
    class _Denied(Exception):
        response = {"Error": {"Code": "AccessDeniedException", "Message": "not authorized to perform ssm:GetParameter"}}
        operation_name = "GetParameter"

    by, calls = _doctor_devices_cloud(monkeypatch, capsys, arn=_DF_PROJECT, read_error=_Denied("denied"))
    row = by[("backend", "devices.project")]
    assert row["ok"] is False and row["required"] is False
    assert "ssm:GetParameter" in row["detail"] and "/vfy-backend/device-farm-project" in row["detail"]
    assert "网络" not in row["detail"]
    assert ("backend", "devices.sessions") not in by and calls["list"] == []

    # 凭证链里 AssumeRole 被拒（profile 配置的角色）不是这个参数的权限问题：不列 ssm:GetParameter，按凭证与网络提示
    class _AssumeDenied(Exception):
        response = {"Error": {"Code": "AccessDenied", "Message": "not authorized to perform sts:AssumeRole"}}
        operation_name = "AssumeRole"

    by, _calls = _doctor_devices_cloud(monkeypatch, capsys, arn=_DF_PROJECT, read_error=_AssumeDenied("denied"))
    row = by[("backend", "devices.project")]
    assert row["ok"] is False and "ssm:GetParameter" not in row["detail"] and "凭证" in row["detail"]


def test_cli_help_does_not_load_device_farm_module_or_aws_sdk():
    """Device Farm 模块在 doctor 的设备两行里才导入：加载 CLI 与 `--help` 不为它拉起 AWS SDK。

    在子进程里往 `sys.modules` 放毒化条目（值为 None 时 import 立即失败），而不是事后断言「不在 sys.modules 里」——本会话的其他用例早已
    import 过它们。"""
    import subprocess
    import sys

    code = ("import sys\n"
            "for name in ('boto3', 'botocore'):\n"
            "    sys.modules[name] = None\n"
            "from gherkai_cli import __main__ as m\n"
            "try:\n"
            "    m.main(['--help'])\n"
            "except SystemExit as e:\n"
            "    assert e.code == 0, e.code\n"
            "assert 'gherkai_runtime.devicefarm' not in sys.modules\n")
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_doctor_provider_installed_but_broken_is_an_optional_failure(monkeypatch, capsys):
    """查云端、装了 deploy-aws extra 却加载失败（半装/版本不匹配）→ 可选项失败、退出码不变：云端提交用不到部署 provider，部署时
    `gherkai deploy` 自己在入口拦下；靠 entry point 结构判、不靠文案前缀。装了多个未指名：不是故障，只是不替用户猜哪个云——部署工具链
    的自检没有执行，记未查。"""
    _fake_locator(monkeypatch, available=("midscene",))
    _cloud_backend_ok(monkeypatch)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")
    _stub_stop_timeout(monkeypatch, 120)
    monkeypatch.setattr(m._deploy, "provider_entry_points", lambda: [object()])
    monkeypatch.setattr(m._deploy, "resolve_provider", lambda name, *, accepts_provider_option: (None, None, "部署 provider 'aws' 加载失败（entry point x）：ImportError"))
    got = cli_exit(capsys, ["doctor", "--prefix", "vfy-", "--region", "us-east-1", "--json"])
    rows = _cloud_ok_rows(_GRACE_MIDSCENE_ONLY,
                          provider=[("-", "provider.deploy-aws", False, "部署 provider 'aws' 加载失败（entry point x）：ImportError")])
    assert (got.code, json.loads(got.out), got.err) == (0, _doctor_doc(rows, True), "")
    monkeypatch.setattr(m._deploy, "provider_entry_points", lambda: [object(), object()])
    monkeypatch.setattr(m._deploy, "resolve_provider", lambda name, *, accepts_provider_option: (None, None, "装了多个部署 provider（aws, gcp）；部署时用部署命令的 --provider <名> 指定其一。"))
    got = cli_exit(capsys, ["doctor", "--prefix", "vfy-", "--region", "us-east-1", "--json"])
    rows = _cloud_ok_rows(_GRACE_MIDSCENE_ONLY,
                          provider=[("·", "provider.deploy-aws", False, "装了多个部署 provider（aws, gcp）；部署时用部署命令的 --provider <名> 指定其一。")])
    assert (got.code, json.loads(got.out), got.err) == (0, _doctor_doc(rows, True), "")


def test_doctor_runs_worker_self_describe_even_without_steps_dir(tmp_path, monkeypatch, capsys):
    """无 steps/ 目录也对定位到的引擎执行一次自述（验 worker 起得来）：自述失败的引擎不可用，引擎行是可选项；另一个引擎可用时不改退出码。"""
    _fake_locator(monkeypatch, available=("novaact", "midscene")); _no_provider(monkeypatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GHERKAI_STEPS_DIR", raising=False)
    stubbed = compose.query_capabilities
    asked: list[tuple[str, object]] = []

    def caps(engine, **kw):
        asked.append((engine, kw.get("steps_dir")))
        if engine == "novaact":
            raise RuntimeError("worker 起不来")
        return stubbed(engine, **kw)

    monkeypatch.setattr(m.compose, "query_capabilities", caps)
    assert m.main(["doctor", "--json"]) == 0
    by = {(c["section"], c["name"]): c for c in json.loads(capsys.readouterr().out)["checks"]}
    assert sorted(asked) == [("midscene", None), ("novaact", None)]
    assert (by[("engines", "novaact")]["ok"], by[("engines", "novaact")]["required"]) == (False, False)
    assert by[("engines", "novaact")]["detail"].endswith("；worker 起不来")
    assert ("steps", "load.novaact") not in by and by[("steps", "load.midscene")]["ok"]


def test_doctor_reports_worker_self_reported_model(tmp_path, monkeypatch, capsys):
    """doctor 出一行 engines.model.<engine>：模型 id 取自那份能力自述对象（ADR 0036「5.」的 `model_id` 键），
    让 worker 侧 env 覆盖过默认模型的机器一眼可见（ADR 0004「模型版本选择策略」）。

    纯展示故 required=False（模型不是「装没装」那种缺口）；不额外 spawn——与 steps.load 那行共用同一次自述
    （本用例的替身在 conftest 的假自述之上只加计数）。
    """
    _fake_locator(monkeypatch, available=("novaact", "midscene")); _no_provider(monkeypatch)
    monkeypatch.delenv("GHERKAI_STEPS_DIR", raising=False); monkeypatch.chdir(tmp_path)  # 不受运行测试的 cwd 里有没有 steps/ 影响
    asked: list[str] = []
    stubbed = compose.query_capabilities  # conftest autouse 的确定性假替身
    monkeypatch.setattr(m.compose, "query_capabilities",
                        lambda engine, **kw: asked.append(engine) or stubbed(engine, **kw))
    assert m.main(["doctor", "--json"]) == 0
    by = {(c["section"], c["name"]): c for c in json.loads(capsys.readouterr().out)["checks"]}
    row = by[("engines", "model.novaact")]
    assert row["ok"] is True and row["required"] is False and FAKE_MODEL_ID["novaact"] in row["detail"]
    assert FAKE_MODEL_ID["midscene"] in by[("engines", "model.midscene")]["detail"]
    assert sorted(asked) == ["midscene", "novaact"]  # 每引擎仍只问一次自述（模型行不是第二次 spawn）

    assert m.main(["doctor"]) == 0  # 文本视图同一行
    out = capsys.readouterr().out
    assert re.search(r"✓\s*│\s*engines\.model\.novaact\s*│\s*模型 " + re.escape(FAKE_MODEL_ID["novaact"]) + r"（本机 worker 自报）", out)  # 同一行
    # 表格各行按 add 的插入顺序排列，故模型行须位于 engines 段内（steps 段之前），否则两段交错
    assert out.index("engines.model.novaact") < out.index("steps.dir")


def test_doctor_reports_worker_targets_with_session_limit_minutes(tmp_path, monkeypatch, capsys):
    """doctor 出一行 engines.targets.<engine>（ADR 0049 决策 6）：目标清单取自同一次自述、纯展示（required=False）；带
    max_session_s 的目标附分钟数；不展示 requires；worker 只声明桌面网页时显示桌面网页；不支持设备不算失败。"""
    _fake_locator(monkeypatch, available=("novaact", "midscene")); _no_provider(monkeypatch)
    monkeypatch.delenv("GHERKAI_STEPS_DIR", raising=False); monkeypatch.chdir(tmp_path)
    stubbed = compose.query_capabilities  # conftest 的假自述：顶层 targets 只有桌面网页

    def with_targets(engine, **kw):
        caps = dict(stubbed(engine, **kw))
        if engine == "midscene":
            caps["targets"] = [{"device": "desktop", "ui_kinds": ["web"]},
                               {"device": "android", "ui_kinds": ["web", "app"], "max_session_s": 8880}]
            caps["deterministic_steps"] = [dict(caps["deterministic_steps"][0],
                                                targets=[{"device": "android", "ui_kinds": ["web"], "requires": ["web_context"]}])]
        return caps

    monkeypatch.setattr(m.compose, "query_capabilities", with_targets)
    assert m.main(["doctor", "--json"]) == 0
    by = {(c["section"], c["name"]): c for c in json.loads(capsys.readouterr().out)["checks"]}
    nova = by[("engines", "targets.novaact")]
    assert nova["ok"] is True and nova["required"] is False and nova["detail"] == "支持的测试目标：桌面网页（本机 worker 自报）"
    mid = by[("engines", "targets.midscene")]
    assert mid["ok"] is True and mid["required"] is False  # 不支持设备不算失败、支持设备也只是展示
    assert "桌面网页、Android 网页、Android 应用（会话上限 148 分钟）" in mid["detail"]
    assert m.compose.targets_label([{"device": "ios", "ui_kinds": ["web"], "max_session_s": 1000}], with_session_limit=True) == "iOS 网页（会话上限 16.7 分钟）"
    assert m.compose.targets_label([], with_session_limit=True) == "无"  # worker 声明不支持任何目标
    assert m.main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert out.index("engines.targets.novaact") < out.index("steps.dir")  # 仍在 engines 段内


def test_doctor_omits_model_row_when_self_describe_fails(tmp_path, monkeypatch, capsys):
    """自述失败（不认能力自述这个入口 / 起不来 / 使用方 steps 报错）→ **没有** 模型行：模型未知就不出这一行，
    不拿占位符冒充事实（失败本身由这个引擎的引擎行报）。"""
    _fake_locator(monkeypatch, available=("novaact", "midscene")); _no_provider(monkeypatch)
    monkeypatch.delenv("GHERKAI_STEPS_DIR", raising=False); monkeypatch.chdir(tmp_path)
    stubbed = compose.query_capabilities

    def caps(engine, **kw):
        if engine == "novaact":
            raise compose.WorkerSelfDescribeError(engine, 2, "unrecognized arguments: --capabilities", "能力自述")
        return stubbed(engine, **kw)

    monkeypatch.setattr(m.compose, "query_capabilities", caps)
    assert m.main(["doctor", "--json"]) == 0  # 另一个引擎可用：聚合项通过
    by = {(c["section"], c["name"]): c for c in json.loads(capsys.readouterr().out)["checks"]}
    assert ("engines", "model.novaact") not in by
    assert ("engines", "targets.novaact") not in by  # 目标行与模型行同一口径：自述失败就不出
    assert ("steps", "load.novaact") not in by and not by[("engines", "novaact")]["ok"]
    assert ("engines", "model.midscene") in by and ("steps", "load.midscene") in by


def test_doctor_steps_dir_error_reason_lands_in_json_detail(tmp_path, monkeypatch, capsys):
    _fake_locator(monkeypatch); _no_provider(monkeypatch)
    assert m.main(["doctor", "--json", "--steps-dir", str(tmp_path / "nope")]) == 2
    by = {(c["section"], c["name"]): c for c in json.loads(capsys.readouterr().out)["checks"]}
    assert not by[("steps", "dir")]["ok"] and "不是目录" in by[("steps", "dir")]["detail"] and "nope" in by[("steps", "dir")]["detail"]


def test_scenario_digit_selector_is_line_only_and_outline_declaration_line_selects_all_examples(tmp_path, capsys):
    """纯数字 SEL 只当行号、不回落标题子串（标题「重试3次」不被 --scenario 3 连带选中）；Scenario Outline 的 id 是
    <uri>:<声明行>:<数据行>，给声明行选中全部 example。"""
    p = tmp_path / "o.feature"
    p.write_text("Feature: F\n"
                 "  Scenario Outline: 下单 <n>\n    When \"买 <n> 件\"\n    Examples:\n      | n |\n      | 1 |\n      | 2 |\n"
                 "  Scenario: 重试3次\n    When \"x\"\n", encoding="utf-8")
    assert m.main(["plan", str(p), "--json", "--scenario", "2"]) == 0
    assert _plan_names(capsys) == ["下单 1 [@6]", "下单 2 [@7]"]  # 声明行 2 → 两条 example（标题带 Examples 行标记）；「重试3次」不因含数字被带上
    assert m.main(["plan", str(p), "--json", "--scenario", "3"]) == 2  # 行 3 是 When 行、不是 scenario；不回落成标题子串
    assert "没有 scenario 匹配" in capsys.readouterr().err
    assert m.main(["plan", str(p), "--json", "--scenario", "重试"]) == 0
    assert _plan_names(capsys) == ["重试3次"]


def test_empty_selection_flag_values_are_rejected(tmp_path, capsys):
    feat = _tagged_feature(tmp_path)
    assert m.main(["plan", str(feat), "--tags", ""]) == 2 and "--tags 的值不能为空" in capsys.readouterr().err
    assert m.main(["plan", str(feat), "--tags", "@,"]) == 2
    assert m.main(["plan", str(feat), "--scenario", " "]) == 2 and "--scenario 的值不能为空" in capsys.readouterr().err


def test_scope_filter_selects_whole_named_scope_by_id(tmp_path, capsys):
    """--scope 即报告里的 scope_id：named scope 的名字选中整个 scope（两条都运行），未标 scope 的用 <文件>:<行>；
    与 --scenario 同给为且。plan 文本里 named scope 不再重复打 (name=…)。"""
    p = tmp_path / "s.feature"
    p.write_text("Feature: F\n"
                 "  @scope:browse\n  Scenario: 进入\n    When \"a\"\n"
                 "  @scope:browse\n  Scenario: 停留\n    When \"b\"\n"
                 "  Scenario: 独立\n    When \"c\"\n", encoding="utf-8")
    assert m.main(["plan", str(p), "--json", "--scope", "browse"]) == 0
    assert _plan_names(capsys) == ["停留", "进入"]
    assert m.main(["plan", str(p), "--json", "--scope", f"{p}:8"]) == 0   # 未标 scope：scope_id 形如 uri:line
    assert _plan_names(capsys) == ["独立"]
    assert m.main(["plan", str(p), "--json", "--scope", "browse", "--scenario", "停留"]) == 0
    assert _plan_names(capsys) == ["停留"]
    assert m.main(["plan", str(p), "--scope", "browse"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("plan（用例预检") and "job scope='browse' engine=" in out and "(name=" not in out
    assert m.main(["plan", str(p), "--scope", ""]) == 2 and "--scope 的值不能为空" in capsys.readouterr().err


# ---- explain（ADR 0042 决策四）：判定明细 + step 级机读证据的合成视图 ----
# 夹具照 ADR 的文本样例搭（同一份 run 喂各用例）：一个 scope、两条 scenario——第一条 failed 且第 3 步无记录
# （worker 被中止的形态）、第二条 error 后短路。evidence 是真文件、ref 是真 file:// URI（读路径全程真实运行）。

def _evidence_fixture(*, step_index=2, thought="I am on the login page.\n看到「密码错误」。Returning false.",
                      screenshot="file:///tmp/act-0-frame-4.jpg", schema_version=1) -> dict:
    return {
        "schema_version": schema_version, "engine": "novaact",
        "scope_id": "features/login.feature:6", "scenario_id": "features/login.feature:12",
        "step_index": step_index, "step": {"keyword": "Then", "text": "页面显示「登录成功」"},
        "status": "failed", "message": "AI 断言未过多数票（0/1）：页面显示「登录成功」",
        "acts": [{
            "index": 0, "prompt": "页面显示「登录成功」", "vote": False, "url": "https://app.example.com/login",
            "frames": [
                {"url": "https://app.example.com", "thought": None,
                 "actions": [{"name": "agentClick", "args": {"box": "1,2"}}], "screenshot": None},
                {"url": "https://app.example.com/login", "thought": thought,
                 "actions": [{"name": "takeObservation", "args": {}}], "screenshot": screenshot},
            ],
            "result": {"value": "false"}, "error": None, "time_worked_s": 9.8,
        }],
    }


def _explain_job(*, scope_id="features/login.feature:6"):
    from gherkai_core.model import Job, Scenario, Step
    s1 = (Step(0, "Given", '"https://app.example.com/login"'),
          Step(1, "When", "输入用户名「alice」与密码「wrong」"),
          Step(2, "Then", "页面显示「登录成功」"),
          Step(3, "When", "点击「退出」"))
    s2 = (Step(0, "Given", '"https://app.example.com/login"'), Step(1, "Then", "页面提示「账户已锁定」"))
    return Job(scope_id=scope_id, scope_name="登录", engine="novaact",
               scenarios=(Scenario(id="features/login.feature:12", name="密码错误时不放行", steps=s1),
                          Scenario(id="features/login.feature:20", name="锁定账户提示", steps=s2)), timeout_s=300.0)


def _explain_run(tmp_path, *, evidence=..., run_status=None, with_results=True, job_only=False,
                 evidence_text=None, job=None, evidence_file="evidence/evidence.json", step_links=None, evidence_at=0):
    """在 tmp_path/reports 下搭一个 run：run_meta/run_state + 一份 JobResult（+ 真 evidence.json）。

    evidence=None → step 2 不挂 evidence ref（no_ref）；evidence_text 给非 JSON 串 → unreadable；
    evidence_file 是证据文件相对 run 目录的位置，ref 照 worker 的写法是 file:// 接原样的绝对路径（不做百分号编码）；
    step_links 是 step 2 上证据之外的 ref（缺省一条 trajectory），evidence_at 是证据 ref 插在其中的位置（缺省排在最前）；
    with_results=False → 只落 run_meta/run_state（后台 run 还没有 job 得出结果时的零文件形态）；
    job_only=True → JobResult 有 job 级判定但零 step 记录（worker 没起来/起来就被掐）；
    job 给了就替换默认的 `_explain_job()`（scenario id 与 step 数须与之一致，判定记录照默认那份搭）。
    """
    from gherkai_core.model import (JobResult, JobState, ReportRef, RunMeta, RunState, ScenarioResult,
                                    Status as S, StepResult, Votes)
    root = tmp_path / "reports"
    run_id = "20260910T080630Z-9fa261"
    job = job or _explain_job()
    if step_links is None:
        step_links = [ReportRef(kind="trajectory", ref="file:///tmp/act-0.html", label="act 0")]
    refs2 = list(step_links)
    if evidence is not ... or evidence_text is not None:
        payload = evidence_text if evidence_text is not None else json.dumps(evidence, ensure_ascii=False)
    else:
        payload = json.dumps(_evidence_fixture(), ensure_ascii=False)
    ev_path = None  # 证据文件在建 run 之后写进 run 目录：建 run 要求以 run 标识命名的位置还没有非空目录
    if evidence is not None or evidence_text is not None:
        ev_path = root / run_id / evidence_file
        refs2.insert(evidence_at, ReportRef(kind="evidence", ref=f"file://{ev_path.resolve()}", label="evidence"))
    scenarios = [] if job_only else [
        ScenarioResult(scenario_id="features/login.feature:12", status=S.FAILED, duration_ms=22600.0, steps=[
            StepResult(index=0, status=S.PASSED, duration_ms=1100.0),
            StepResult(index=1, status=S.PASSED, duration_ms=9400.0),
            StepResult(index=2, status=S.FAILED, duration_ms=12100.0, votes=Votes(yes=0, total=1),
                       error_type="assertion_failed",
                       message="AI 断言未过多数票（0/1）：页面显示「登录成功」", report_refs=tuple(refs2)),
        ]),  # step 3 无记录（被中止：scenario_done 没到，这一步的记录不进 jobs/*.json）
        ScenarioResult(scenario_id="features/login.feature:20", status=S.ERROR, steps=[
            StepResult(index=0, status=S.ERROR, error_type="network_error",
                       message="建连失败（网络/SSL 瞬时故障）：timed out",
                       report_refs=(ReportRef(kind="trajectory", ref="file:///tmp/act-1.html", label="act 0"),)),
            StepResult(index=1, status=S.SKIPPED, shortcircuited=True),
        ]),
    ]
    jr = JobResult(job=job, status=S.ABORTED if job_only else S.FAILED, scenarios=scenarios,
                   session_id="01a0deadbeef", error_type="timeout" if job_only else None,
                   message="job 墙钟预算用尽被停" if job_only else None,
                   report_refs=(ReportRef(kind="summary", ref="file:///tmp/summary.json", label="summary"),))
    st = run_status or (S.ABORTED if job_only else S.FAILED)
    run_store, result_store, _rp, _mk = compose.build_local_stores(report_dir=str(root), lock_holder=compose.process_lock_holder())
    # 运行态经写入口得到，写序同写入方：建 run（全 pending）→ 执行中的写记 running（run 随之为 running）→ 先存明细，终态写再记下这个
    # job 的终态并点名那一份（只有一个 job，run 随之成为终态）。run_status 给 running 时明细已存下而终态还没有写，那一份不被点名
    run_store.create_run(RunMeta(run_id=run_id, created_at="2026-09-10T08:06:30Z", jobs=(job,), deadline_at="2026-01-01T01:00:00+00:00",
                                 worker_protocol_version=WORKER_PROTOCOL_VERSION),
                         RunState(run_id=run_id, status=S.PENDING, jobs={job.scope_id: JobState(job.scope_id, S.PENDING)},
                                  started_at="t0"))
    if ev_path is not None:
        ev_path.parent.mkdir(parents=True)
        ev_path.write_text(payload, encoding="utf-8")
    result_id = _save_detail(result_store, run_id, jr) if with_results else None
    if st == S.RUNNING:
        run_store.update_job_state(run_id, JobState(job.scope_id, S.RUNNING))
    elif st in m.TERMINAL_STATUSES:
        assert run_store.commit_job_states(run_id, [JobState(job.scope_id, st, result_id=result_id)],
                                           ended_at="t9") == CommitOutcome.ENDED_RUN
    return root, run_id


def _save_detail(result_store, run_id: str, jr) -> str:
    """像写入方那样存一份明细：生成一个标识、存成带它的一份，返回标识（终态写据它点名）。"""
    from gherkai_core.named_details import new_result_id

    result_id = new_result_id()
    result_store.save_job_result(run_id, result_id, jr)
    return result_id


def _explain(capsys, root, run_id, *flags):
    rc = m.main(["explain", run_id, *flags, "--report-dir", str(root)])
    cap = capsys.readouterr()
    return rc, cap.out, cap.err


def test_explain_text_renders_reason_thought_screenshot_and_gaps(tmp_path, capsys):
    """文本形态（ADR 0042 决策四）：原因行、末个带推理的 frame 的 think + 截图、被省略 frame 计数、
    短路旁注只在 shortcircuited 的 step 上、无记录 step、证据缺失的 step 打「无 AI 证据」+ 兜底 ref。"""
    root, run_id = _explain_run(tmp_path)
    rc, out, err = _explain(capsys, root, run_id)
    assert rc == 0  # 证据渲染器不表判定：run 判 failed 也以退出码 0 结束
    assert f"run {run_id}  status=failed" in out
    assert "scope features/login.feature:6  engine=novaact  status=failed  session=01a0deadbeef" in out
    assert "scenario features/login.feature:12  密码错误时不放行  failed" in out
    assert "step 2  Then 页面显示「登录成功」  failed  votes 0/1  (12.1s)" in out
    assert "message: AI 断言未过多数票（0/1）：页面显示「登录成功」" in out
    assert "act 0  vote=false  url=https://app.example.com/login" in out
    assert "thought: I am on the login page." in out and "Returning false." in out
    assert "screenshot: file:///tmp/act-0-frame-4.jpg" in out
    assert "其余 1 个 frame 已省略（--full 查看）" in out          # 两个 frame，只渲染了带推理的那个
    assert "step 3  When 点击「退出」  无记录（未执行或未上报）" in out
    assert "step 0  Given \"https://app.example.com/login\"  error  (network_error)" in out
    assert "无 AI 证据" in out and "report（act 0）: file:///tmp/act-1.html" in out   # 缺证据 → 兜底指针
    marker = "⚠ 因前置 step error 被跳过（未执行）"
    assert out.count(marker) == 1 and marker in out.split("step 1  Then 页面提示「账户已锁定」")[1]
    assert "passed  (1.1s)" in out and "think" not in out.split("step 0  Given")[1].split("step 1")[0]
    assert err == ""  # 终态 run：无提示行


def test_explain_json_is_single_document_with_record_and_evidence_gaps(tmp_path, capsys):
    """--json：stdout 只有一个可严格解析的文档；无记录 step 给 status=null + record_missing；
    有记录但没挂 evidence 的给 evidence_missing=no_ref；挂了的内嵌 evidence 全文。"""
    root, run_id = _explain_run(tmp_path)
    rc, out, err = _explain(capsys, root, run_id, "--json")
    assert rc == 0
    doc = json.loads(out)
    assert doc["run_id"] == run_id and doc["status"] == "failed" and len(doc["scopes"]) == 1
    sc = doc["scopes"][0]
    assert sc["scope_id"] == "features/login.feature:6" and sc["engine"] == "novaact"
    assert sc["session_id"] == "01a0deadbeef" and sc["report_refs"][0]["kind"] == "summary"
    s1, s2 = sc["scenarios"]
    assert [st["record_missing"] for st in s1["steps"]] == [False, False, False, True]
    assert s1["steps"][3]["status"] is None and s1["steps"][3]["evidence_missing"] == "no_ref"
    assert s1["steps"][0]["evidence_missing"] == "no_ref" and s1["steps"][0]["evidence"] is None
    ev = s1["steps"][2]["evidence"]
    assert s1["steps"][2]["evidence_missing"] is None and ev["schema_version"] == 1
    assert ev["acts"][0]["vote"] is False and ev["acts"][0]["frames"][1]["thought"].startswith("I am on")
    assert s2["steps"][1]["shortcircuited"] is True and s2["steps"][1]["status"] == "skipped"
    assert s2["steps"][0]["message"].startswith("建连失败")
    assert err == ""


def test_explain_scenario_selector_matches_id_line_title_and_ors(tmp_path, capsys):
    """--scenario：id 全等 / 行号（scenario_id 尾部数字段）/ 标题子串三种匹配，可重复且彼此为或。"""
    root, run_id = _explain_run(tmp_path)
    for sel in ("features/login.feature:12", "12", "密码错误"):
        rc, out, _ = _explain(capsys, root, run_id, "--scenario", sel)
        assert rc == 0 and "features/login.feature:12" in out and "features/login.feature:20" not in out
    rc, out, _ = _explain(capsys, root, run_id, "--scenario", "12", "--scenario", "锁定")
    assert rc == 0 and "features/login.feature:12" in out and "features/login.feature:20" in out
    rc, _out, err = _explain(capsys, root, run_id, "--scenario", "不存在的标题")
    assert rc == 2 and "没有 scenario 匹配" in err and "features/login.feature:20  锁定账户提示  2 step" in err
    assert m.main(["explain", run_id, "--report-dir", str(root), "--scenario", " "]) == 2


def test_explain_step_needs_scenario_and_lists_candidates_when_absent(tmp_path, capsys):
    """--step 单给即以退出码 2 结束（步号没有归属）；命中的 scenario 都没有第 N 步 → 同样以退出码 2 结束并列出候选 id 与步数；
    正常时只渲染每条命中 scenario 的第 N 步。"""
    root, run_id = _explain_run(tmp_path)
    rc, _out, err = _explain(capsys, root, run_id, "--step", "2")
    assert rc == 2 and "--step 要和 --scenario 一起给" in err
    rc, _out, err = _explain(capsys, root, run_id, "--scenario", "12", "--step", "9")
    assert rc == 2 and "都没有第 9 步" in err and "features/login.feature:12  4 step" in err
    rc, out, _ = _explain(capsys, root, run_id, "--scenario", "12", "--step", "2")
    assert rc == 0 and "step 2  Then" in out and "step 0  Given" not in out


def test_explain_named_step_expands_even_when_passed(tmp_path, capsys):
    """显式 --step 点名的那一步即展开证据（点名就是想看），不必再给 --all；默认视图对同一 passed 步仍不展开。"""
    root, run_id = _explain_run(tmp_path)
    _rc, out, _ = _explain(capsys, root, run_id)
    assert "step 0  Given" in out and "无 AI 证据" not in out.split("step 0  Given")[1].split("step 1")[0]
    rc, out, _ = _explain(capsys, root, run_id, "--scenario", "12", "--step", "0")
    assert rc == 0 and "step 0  Given" in out
    block = out.split("step 0  Given")[1]
    assert ("无 AI 证据" in block) or ("act 0" in block)  # 展开了（该步有无 AI 证据两种形态都算展开）


def test_explain_all_expands_passed_and_full_drops_the_text_budget(tmp_path, capsys):
    """--all 也展开 passed step；--full 逐 frame 全文（省略计数消失、无推理的 frame 也现身）。"""
    root, run_id = _explain_run(tmp_path)
    _rc, out, _ = _explain(capsys, root, run_id, "--full")
    assert "其余" not in out and "frame 0  url=https://app.example.com" in out and "frame 1" in out
    _rc, out, _ = _explain(capsys, root, run_id)
    assert "step 0  Given \"https://app.example.com/login\"  passed  (1.1s)" in out
    passed_block = out.split("step 0  Given")[1].split("step 1")[0]
    assert "无 AI 证据" not in passed_block           # 默认不展开 passed
    _rc, out, _ = _explain(capsys, root, run_id, "--all")
    assert "无 AI 证据" in out.split("step 0  Given")[1].split("step 1")[0]


def test_explain_masks_tunnel_credentials_in_text_and_json(tmp_path, capsys):
    """隧道模式下定义里的 step 文本与证据里的地址、指令都带凭据：explain 两种形态都只显示 `https://***@…`
    （ADR 0035 决策 5）。落盘的 run 定义与证据文件不在本用例的断言范围内。"""
    import dataclasses

    cred = "https://u1:p1@h.example/"
    base = _explain_job()
    open_step = f'打开 "{cred}login"'
    scenarios = tuple(
        dataclasses.replace(sc, steps=(dataclasses.replace(sc.steps[0], text=open_step), *sc.steps[1:]))
        for sc in base.scenarios)
    job = dataclasses.replace(base, scenarios=scenarios)
    evidence = _evidence_fixture(thought=f"I am on {cred}login.\n看到「密码错误」。Returning false.")
    act = evidence["acts"][0]
    act["url"] = f"{cred}login"
    act["prompt"] = f"确认 {cred}login 显示「登录成功」"
    for fr in act["frames"]:
        fr["url"] = f"{cred}login"
    root, run_id = _explain_run(tmp_path, evidence=evidence, job=job)

    rc, out, _ = _explain(capsys, root, run_id)
    assert rc == 0
    assert "u1:p1@" not in out
    assert "url=https://***@h.example/login" in out                       # 证据里的页面地址
    assert 'step 0  Given 打开 "https://***@h.example/login"' in out        # 定义里的 step 文本

    rc, out, _ = _explain(capsys, root, run_id, "--json")
    assert rc == 0
    assert "u1:p1@" not in out
    doc = json.loads(out)
    s1 = doc["scopes"][0]["scenarios"][0]
    assert s1["steps"][0]["text"] == '打开 "https://***@h.example/login"'
    ev = s1["steps"][2]["evidence"]
    assert ev["acts"][0]["url"] == "https://***@h.example/login"
    assert ev["acts"][0]["prompt"] == "确认 https://***@h.example/login 显示「登录成功」"
    assert ev["acts"][0]["frames"][1]["thought"].startswith("I am on https://***@h.example/login.")


def test_explain_long_thought_is_truncated_with_pointer(tmp_path, capsys):
    """单段推理超预算 → 截断并指出完整内容在哪（--json 或那份 evidence.json）；--full 不截断。这个 step 的 ref 依次是 trajectory、
    evidence 与 device_session：提示指向的是证据那一条，不按位置取。"""
    from gherkai_core.model import ReportRef

    links = [ReportRef(kind="trajectory", ref="file:///tmp/act-0.html", label="act 0"),
             ReportRef(kind="device_session", ref="file:///tmp/device-session.json", label="device session")]
    root, run_id = _explain_run(tmp_path, evidence=_evidence_fixture(thought="推" * 1000), step_links=links, evidence_at=1)
    _rc, out, _ = _explain(capsys, root, run_id)
    ev_ref = f"file://{(root / run_id / 'evidence' / 'evidence.json').resolve()}"  # 指向那份证据，不是同一 step 的轨迹页
    assert f"…（已截断；完整内容见 --json 或 evidence.json：{ev_ref}" in out
    assert not [link.ref for link in links if f"evidence.json：{link.ref}" in out]
    assert out.count("推") == 800
    _rc, out, _ = _explain(capsys, root, run_id, "--full")
    assert "已截断" not in out and out.count("推") == 1000


# 按标准 JSON 读不成的判定明细（会被写回的记录，ADR 0037 决策 7「读的一方」的「标准 JSON」条）：id → 由一份合约定的 JSON 文本（以 `}` 结束）
# 得出原文的写法。前三种在末尾的 `}` 之前接上一个不认识的顶层键；开头带 BOM 的那一种按 UTF-8 严格解码之后 BOM 留在文本里，同样读不成
NON_STANDARD_DETAIL = {
    "nan": lambda text: text[:-1] + ', "later_key": NaN}',
    "lone-surrogate": lambda text: text[:-1] + ', "later_key": "\\ud800"}',
    "long-integer": lambda text: text[:-1] + ', "later_key": ' + "1" * 4301 + "}",
    "byte-order-mark": lambda text: "\ufeff" + text,
}
# 按标准 JSON 读不成的证据文件（只供显示的内容，同一条）：写法同上。不成对的代理项不在此列，照常显示（见下面
# test_explain_shows_evidence_whose_thought_has_a_lone_surrogate）
NON_STANDARD_EVIDENCE = {
    "nan": NON_STANDARD_DETAIL["nan"],
    "overflowing-number": lambda text: text[:-1] + ', "later_key": 1e400}',
    "long-integer": NON_STANDARD_DETAIL["long-integer"],
    "byte-order-mark": NON_STANDARD_DETAIL["byte-order-mark"],
}


def _explain_json_step(index, keyword, text, status, **over) -> dict:
    """explain --json 里一个 step 的整份期望：没有给出的字段取一条有判定记录、没有证据指针的 step 的取值。"""
    return {"index": index, "keyword": keyword, "text": text, "status": status, "votes": None, "error_type": None,
            "message": None, "shortcircuited": False, "duration_ms": None, "report_refs": [], "record_missing": False,
            "record_source": "verdict", "evidence": None, "evidence_missing": "no_ref", **over}


def _explain_json_doc(run_id: str, evidence_ref: str, **step_two) -> dict:
    """`_explain_run` 搭的那个 run 的 explain --json 整份期望：step_two 是带证据指针的那一步（第一个 scenario 的 step 2）与无证据时不同的字段。"""
    login = '"https://app.example.com/login"'
    return {"run_id": run_id, "status": "failed", "scopes": [{
        "scope_id": "features/login.feature:6", "engine": "novaact", "status": "failed", "error_type": None, "message": None,
        "session_id": "01a0deadbeef", "report_refs": [{"kind": "summary", "ref": "file:///tmp/summary.json", "label": "summary"}],
        "aborted_hint": None, "has_step_records": True, "recovered_steps": 0,
        "scenarios": [
            {"scenario_id": "features/login.feature:12", "name": "密码错误时不放行", "status": "failed", "unfinished": False,
             "steps": [
                 _explain_json_step(0, "Given", login, "passed", duration_ms=1100.0),
                 _explain_json_step(1, "When", "输入用户名「alice」与密码「wrong」", "passed", duration_ms=9400.0),
                 _explain_json_step(2, "Then", "页面显示「登录成功」", "failed", votes={"yes": 0, "total": 1},
                                    error_type="assertion_failed", message="AI 断言未过多数票（0/1）：页面显示「登录成功」",
                                    duration_ms=12100.0,
                                    report_refs=[{"kind": "evidence", "ref": evidence_ref, "label": "evidence"},
                                                 {"kind": "trajectory", "ref": "file:///tmp/act-0.html", "label": "act 0"}],
                                    **step_two),
                 _explain_json_step(3, "When", "点击「退出」", None, record_missing=True, record_source=None),
             ]},
            {"scenario_id": "features/login.feature:20", "name": "锁定账户提示", "status": "error", "unfinished": False,
             "steps": [
                 _explain_json_step(0, "Given", login, "error", error_type="network_error",
                                    message="建连失败（网络/SSL 瞬时故障）：timed out",
                                    report_refs=[{"kind": "trajectory", "ref": "file:///tmp/act-1.html", "label": "act 0"}]),
                 _explain_json_step(1, "Then", "页面提示「账户已锁定」", "skipped", shortcircuited=True),
             ]},
        ]}]}


@pytest.mark.parametrize("case", list(NON_STANDARD_EVIDENCE))
def test_explain_reads_the_evidence_as_standard_json(tmp_path, capsys, case):
    """证据文件按标准 JSON 读不成（由一份合约定的证据按 `NON_STANDARD_EVIDENCE` 得出：末尾接上一个不认识的键，值是 NaN 字面量、按双精度
    读成无穷的数字或位数超出可读范围的整数，或开头带 BOM；ADR 0037 决策 7「读的一方」的「标准 JSON」条）：与不是 JSON 的证据同归读不到。
    两种形态都以 0 结束、标准错误为空；`--json` 的整份文档里只有这一步的 `evidence_missing` 是 unreadable、`evidence` 为 null；人读形态的
    整棵树里这一步写 AI 证据读不到，其后是它的两个链接，没有别的行。"""
    good = json.dumps(_evidence_fixture(), ensure_ascii=False)
    root, run_id = _explain_run(tmp_path, evidence_text=NON_STANDARD_EVIDENCE[case](good))
    evidence_ref = f"file://{(root / run_id / 'evidence' / 'evidence.json').resolve()}"
    rc, out, err = _explain(capsys, root, run_id, "--json")
    assert (rc, err) == (0, "")
    assert json.loads(out) == _explain_json_doc(run_id, evidence_ref, evidence_missing="unreadable")
    login = '"https://app.example.com/login"'
    rc, out, err = _explain(capsys, root, run_id)
    assert (rc, err) == (0, "")
    # 树逐个节点比内容（去掉每行开头的树形符号与缩进），不比排版
    assert [ln.lstrip("│├└─ ") for ln in out.splitlines()] == [
        f"run {run_id}  status=failed",
        "scope features/login.feature:6  engine=novaact  status=failed  session=01a0deadbeef",
        "report（summary）: file:///tmp/summary.json",
        "scenario features/login.feature:12  密码错误时不放行  failed",
        f"step 0  Given {login}  passed  (1.1s)",
        "step 1  When 输入用户名「alice」与密码「wrong」  passed  (9.4s)",
        "step 2  Then 页面显示「登录成功」  failed  votes 0/1  (12.1s)",
        "message: AI 断言未过多数票（0/1）：页面显示「登录成功」",
        "AI 证据读不到（文件不在或内容已损坏）",
        f"report（evidence）: {evidence_ref}",
        "report（act 0）: file:///tmp/act-0.html",
        "step 3  When 点击「退出」  无记录（未执行或未上报）",
        "scenario features/login.feature:20  锁定账户提示  error",
        f"step 0  Given {login}  error  (network_error)",
        "message: 建连失败（网络/SSL 瞬时故障）：timed out",
        "无 AI 证据",
        "report（act 0）: file:///tmp/act-1.html",
        "step 1  Then 页面提示「账户已锁定」  skipped  ⚠ 因前置 step error 被跳过（未执行）",
    ]


def test_explain_shows_nova_evidence_written_from_a_trajectory_with_non_finite_numbers(tmp_path, capsys):
    """Nova 的 worker 从带 NaN、Infinity、-Infinity 的 SDK 轨迹写出的证据（ADR 0042「产什么」：写出之前把它们换成 null）：explain 的
    文本与 --json 两种形态都照常给出这一步的证据，以 0 结束、标准错误为空；--json 里这一步的 evidence 是写出的那一份，三个位置是 null。"""
    from gherkai_worker_novaact import evidence as nova_evidence

    traj = tmp_path / "act_0_trajectory.json"
    traj.write_text(json.dumps({"steps": [{"active_url": "https://app.example.com/login", "program": {"calls": [
        {"name": "think", "kwargs": {"value": "看到「密码错误」。"}},
        {"name": "agentScroll", "kwargs": {"value": float("nan"), "deltas": [1, float("inf")],
                                           "box": {"origin": {"x": float("-inf")}}}},
        {"name": "return", "kwargs": {"value": "false"}}]}}]}), encoding="utf-8")
    written = nova_evidence.write_step_evidence(
        base_dir=tmp_path / "nova", scope_id="features/login.feature:6", scenario_id="features/login.feature:12", step_index=2,
        keyword="Then", text="页面显示「登录成功」", status="failed", message="AI 断言未过多数票（0/1）：页面显示「登录成功」",
        acts=[nova_evidence.ActRecord(index=0, prompt="页面显示「登录成功」", vote=False, time_worked_s=9.8,
                                      trajectory_path=str(traj))],
        ref_for=lambda p: f"file://{p}")
    evidence = json.loads(Path(written.json_path).read_text(encoding="utf-8"))
    root, run_id = _explain_run(tmp_path, evidence_text=Path(written.json_path).read_text(encoding="utf-8"))
    evidence_ref = f"file://{(root / run_id / 'evidence' / 'evidence.json').resolve()}"
    rc, out, err = _explain(capsys, root, run_id, "--json")
    assert (rc, err) == (0, "")
    assert json.loads(out) == _explain_json_doc(run_id, evidence_ref, evidence_missing=None, evidence=evidence)
    assert evidence["acts"][0]["frames"][0]["actions"] == [
        {"name": "agentScroll", "args": {"value": None, "deltas": [1, None], "box": {"origin": {"x": None}}}}]
    rc, out, err = _explain(capsys, root, run_id)
    assert (rc, err) == (0, "")
    # 树逐个节点比内容（去掉每行开头的树形符号与缩进），不比排版；这一步给出 act 与推理，证据读得到时不另列链接
    login = '"https://app.example.com/login"'
    assert [ln.lstrip("│├└─ ") for ln in out.splitlines()] == [
        f"run {run_id}  status=failed",
        "scope features/login.feature:6  engine=novaact  status=failed  session=01a0deadbeef",
        "report（summary）: file:///tmp/summary.json",
        "scenario features/login.feature:12  密码错误时不放行  failed",
        f"step 0  Given {login}  passed  (1.1s)",
        "step 1  When 输入用户名「alice」与密码「wrong」  passed  (9.4s)",
        "step 2  Then 页面显示「登录成功」  failed  votes 0/1  (12.1s)",
        "message: AI 断言未过多数票（0/1）：页面显示「登录成功」",
        "act 0  vote=false  url=https://app.example.com/login",
        "thought: 看到「密码错误」。",
        "step 3  When 点击「退出」  无记录（未执行或未上报）",
        "scenario features/login.feature:20  锁定账户提示  error",
        f"step 0  Given {login}  error  (network_error)",
        "message: 建连失败（网络/SSL 瞬时故障）：timed out",
        "无 AI 证据",
        "report（act 0）: file:///tmp/act-1.html",
        "step 1  Then 页面提示「账户已锁定」  skipped  ⚠ 因前置 step error 被跳过（未执行）",
    ]


def _with_lone_surrogates_escaped(text: str) -> str:
    """一段 JSON 文本里不成对的代理项写成 `\\udXXX` 这样的转义、别的字符原样：Midscene 的 worker 写证据文件时 `JSON.stringify` 的写法。"""
    return re.sub("[\ud800-\udfff]", lambda mo: f"\\u{ord(mo.group()):04x}", text)


# 带不成对代理项的那份证据在 explain 人读形态里的整份输出（`_explain_run` 搭的 run，第一个 scenario 的 step 2 带这份证据）：那个字符写成
# 转义，其余照常
_EXPLAIN_TEXT_WITH_A_LONE_SURROGATE = (
    "run 20260910T080630Z-9fa261  status=failed\n"
    "└── scope features/login.feature:6  engine=novaact  status=failed  session=01a0deadbeef\n"
    "    ├── report（summary）: file:///tmp/summary.json\n"
    "    ├── scenario features/login.feature:12  密码错误时不放行  failed\n"
    '    │   ├── step 0  Given "https://app.example.com/login"  passed  (1.1s)\n'
    "    │   ├── step 1  When 输入用户名「alice」与密码「wrong」  passed  (9.4s)\n"
    "    │   ├── step 2  Then 页面显示「登录成功」  failed  votes 0/1  (12.1s)\n"
    "    │   │   ├── message: AI 断言未过多数票（0/1）：页面显示「登录成功」\n"
    "    │   │   └── act 0  vote=false  url=https://app.example.com/login\n"
    "    │   │       ├── thought: 看到「密码错误」\\ud83d\n"
    "    │   │       ├── screenshot: file:///tmp/act-0-frame-4.jpg\n"
    "    │   │       └── 其余 1 个 frame 已省略（--full 查看）\n"
    "    │   └── step 3  When 点击「退出」  无记录（未执行或未上报）\n"
    "    └── scenario features/login.feature:20  锁定账户提示  error\n"
    '        ├── step 0  Given "https://app.example.com/login"  error  (network_error)\n'
    "        │   ├── message: 建连失败（网络/SSL 瞬时故障）：timed out\n"
    "        │   ├── 无 AI 证据\n"
    "        │   └── report（act 0）: file:///tmp/act-1.html\n"
    "        └── step 1  Then 页面提示「账户已锁定」  skipped  ⚠ 因前置 step error 被跳过（未执行）\n")


def _evidence_with_a_lone_surrogate() -> dict:
    """Midscene 的 worker 写出的一份证据：推理以半个代理对结束（按 UTF-16 码元截断表情时切开的）。"""
    return {**_evidence_fixture(thought="看到「密码错误」\ud83d"), "engine": "midscene"}


def test_explain_shows_evidence_whose_thought_has_a_lone_surrogate(tmp_path, capsys):
    """证据文件里的字符串带不成对的代理项（Midscene 的写法：文件里是 `\\ud83d` 这样的转义；ADR 0037 决策 7「读的一方」的「标准 JSON」条：
    证据只供显示，照收）：explain 照常给出这一步的证据，两种形态都以 0 结束、标准错误为空。人读形态的整份输出里那个字符写成转义
    （ADR 0041 决策三「写不出的字符」条）；--json 里它是 JSON 的转义，整份文档读得回，这一步的 evidence 与文件里的相同。"""
    evidence = _evidence_with_a_lone_surrogate()
    root, run_id = _explain_run(tmp_path, evidence_text=_with_lone_surrogates_escaped(json.dumps(evidence, ensure_ascii=False)))
    evidence_ref = f"file://{(root / run_id / 'evidence' / 'evidence.json').resolve()}"
    assert (_explain(capsys, root, run_id)) == (0, _EXPLAIN_TEXT_WITH_A_LONE_SURROGATE, "")
    rc, out, err = _explain(capsys, root, run_id, "--json")
    assert (rc, err) == (0, "")
    assert '"thought": "看到「密码错误」\\ud83d"' in out  # 写不出的那个字符是 JSON 的转义，中文照原样
    assert json.loads(out) == _explain_json_doc(run_id, evidence_ref, evidence_missing=None, evidence=evidence)


def test_explain_shows_nova_evidence_written_from_a_trajectory_with_lone_surrogates(tmp_path, capsys):
    """Nova 的 worker 从带不成对代理项的 SDK 轨迹（推理的值里一处、动作参数的键名里一处）写出的证据（ADR 0042「产什么」：写成 JSON 的
    转义）：文件按只供显示的读法读得回、值与轨迹里的相同；explain --json 以 0 结束、标准错误为空，这一步的 evidence 是写出的那一份；人读
    形态以 0 结束，这一步的推理照常给出、那个字符写成转义。"""
    from gherkai_core.wire import read_display_json
    from gherkai_worker_novaact import evidence as nova_evidence

    traj = tmp_path / "act_0_trajectory.json"
    traj.write_text(json.dumps({"steps": [{"active_url": "https://app.example.com/login", "program": {"calls": [
        {"name": "think", "kwargs": {"value": "看到「密码错误」\ud83d"}},
        {"name": "agentType", "kwargs": {"\udc00键": "wrong"}},
        {"name": "return", "kwargs": {"value": "false"}}]}}]}), encoding="utf-8")
    written = nova_evidence.write_step_evidence(
        base_dir=tmp_path / "nova", scope_id="features/login.feature:6", scenario_id="features/login.feature:12", step_index=2,
        keyword="Then", text="页面显示「登录成功」", status="failed", message="AI 断言未过多数票（0/1）：页面显示「登录成功」",
        acts=[nova_evidence.ActRecord(index=0, prompt="页面显示「登录成功」", vote=False, time_worked_s=9.8,
                                      trajectory_path=str(traj))],
        ref_for=lambda p: f"file://{p}")
    text = Path(written.json_path).read_bytes().decode("utf-8")
    evidence = {"schema_version": 1, "engine": "novaact", "scope_id": "features/login.feature:6",
                "scenario_id": "features/login.feature:12", "step_index": 2, "step": {"keyword": "Then", "text": "页面显示「登录成功」"},
                "status": "failed", "message": "AI 断言未过多数票（0/1）：页面显示「登录成功」",
                "acts": [{"index": 0, "prompt": "页面显示「登录成功」", "vote": False, "url": "https://app.example.com/login",
                          "frames": [{"url": "https://app.example.com/login", "thought": "看到「密码错误」\ud83d",
                                      "actions": [{"name": "agentType", "args": {"\udc00键": "wrong"}}], "screenshot": None}],
                          "result": {"value": "false"}, "error": None, "time_worked_s": 9.8}]}
    assert read_display_json(text) == evidence
    root, run_id = _explain_run(tmp_path, evidence_text=text)
    evidence_ref = f"file://{(root / run_id / 'evidence' / 'evidence.json').resolve()}"
    rc, out, err = _explain(capsys, root, run_id, "--json")
    assert (rc, err) == (0, "")
    assert json.loads(out) == _explain_json_doc(run_id, evidence_ref, evidence_missing=None, evidence=evidence)
    rc, out, err = _explain(capsys, root, run_id)
    assert (rc, err) == (0, "")
    login = '"https://app.example.com/login"'
    assert [ln.lstrip("│├└─ ") for ln in out.splitlines()] == [
        f"run {run_id}  status=failed",
        "scope features/login.feature:6  engine=novaact  status=failed  session=01a0deadbeef",
        "report（summary）: file:///tmp/summary.json",
        "scenario features/login.feature:12  密码错误时不放行  failed",
        f"step 0  Given {login}  passed  (1.1s)",
        "step 1  When 输入用户名「alice」与密码「wrong」  passed  (9.4s)",
        "step 2  Then 页面显示「登录成功」  failed  votes 0/1  (12.1s)",
        "message: AI 断言未过多数票（0/1）：页面显示「登录成功」",
        "act 0  vote=false  url=https://app.example.com/login",
        "thought: 看到「密码错误」\\ud83d",
        "step 3  When 点击「退出」  无记录（未执行或未上报）",
        "scenario features/login.feature:20  锁定账户提示  error",
        f"step 0  Given {login}  error  (network_error)",
        "message: 建连失败（网络/SSL 瞬时故障）：timed out",
        "无 AI 证据",
        "report（act 0）: file:///tmp/act-1.html",
        "step 1  Then 页面提示「账户已锁定」  skipped  ⚠ 因前置 step error 被跳过（未执行）",
    ]


def test_explain_unreadable_and_unsupported_evidence(tmp_path, capsys):
    """读不到/解不开 → unreadable；schema_version 不认识 → unsupported_schema。两者都不影响退出码（0）。"""
    root, run_id = _explain_run(tmp_path, evidence_text="{ 不是 JSON")
    rc, out, _ = _explain(capsys, root, run_id)
    assert rc == 0 and "AI 证据读不到" in out
    rc, out, _ = _explain(capsys, root, run_id, "--json")
    assert rc == 0 and json.loads(out)["scopes"][0]["scenarios"][0]["steps"][2]["evidence_missing"] == "unreadable"
    root, run_id = _explain_run(tmp_path / "v2", evidence=_evidence_fixture(schema_version=99))
    rc, out, _ = _explain(capsys, root, run_id)
    assert rc == 0 and "认不出" in out
    rc, out, _ = _explain(capsys, root, run_id, "--json")
    assert json.loads(out)["scopes"][0]["scenarios"][0]["steps"][2]["evidence_missing"] == "unsupported_schema"


def test_explain_dereferences_only_the_kinds_of_the_closed_set():
    """explain 解引用的产物 kind 是封闭集合 DEREFERENCED_REF_KINDS（ADR 0042 决策五；ADR 0037 决策 7 第 6 问）：只读取并解析这个集合里
    的 kind，引擎原生产物与远程访问会话的诊断文件只当链接、一次也不读；同一 step 上只有别的 kind 时记 no_ref。"""
    from gherkai_core.model import DEREFERENCED_REF_KINDS, EVIDENCE_REF_KIND, ReportRef

    assert DEREFERENCED_REF_KINDS == (EVIDENCE_REF_KIND,) == ("evidence",)
    links = [ReportRef(kind=k, ref=f"file:///tmp/{k}") for k in ("report", "trajectory", "summary", "device_session", "future")]
    read: list[str] = []

    def read_bytes(ref: str) -> bytes:
        read.append(ref)
        return json.dumps({"schema_version": 1, "acts": []}).encode()

    assert m._explain_read_evidence(links, read_bytes) == (None, "no_ref") and read == []
    refs = [*links[:2], ReportRef(kind=EVIDENCE_REF_KIND, ref="file:///tmp/evidence.json"), *links[2:]]
    assert m._explain_read_evidence(refs, read_bytes) == ({"schema_version": 1, "acts": []}, None)
    assert read == ["file:///tmp/evidence.json"]


def test_explain_truncation_pointer_is_the_evidence_ref_of_the_step():
    """截断提示里指给读者的是这个 step 上 kind 为 EVIDENCE_REF_KIND 的那一份 ref，排在它前面的别的 kind 不取；没有证据 ref 时为空串。"""
    from gherkai_cli import render

    trajectory = {"kind": "trajectory", "ref": "file:///tmp/act-0.html", "label": "act 0"}
    evidence = {"kind": "evidence", "ref": "file:///tmp/evidence.json", "label": "evidence"}
    assert render._evidence_ref({"report_refs": [trajectory, evidence]}) == "file:///tmp/evidence.json"
    assert render._evidence_ref({"report_refs": [trajectory]}) == ""


@pytest.mark.parametrize("evidence_file", ["evidence/build#4/evidence.json", "evidence/build?4/evidence.json",
                                           "evidence/a%41 证据/evidence.json"])
def test_explain_reads_local_evidence_whose_path_has_hash_question_or_percent(tmp_path, capsys, evidence_file):
    """本机证据的路径里有 `#`、`?`、`%41`（ref 是 worker 的写法：file:// 接原样的路径）：explain 去掉 file:// 开头取回路径、不按 URI
    拆分与解码（ADR 0024「事件的读法」条第 8 项），读到的是那一份证据；按 URI 解析时 `#`、`?` 之后的部分被截掉、`%41` 被还原成 `A`，
    这一步会记为 unreadable。"""
    thought = f"这一份在 {evidence_file}"
    root, run_id = _explain_run(tmp_path, evidence=_evidence_fixture(thought=thought), evidence_file=evidence_file)
    rc, out, _ = _explain(capsys, root, run_id, "--json")
    step = json.loads(out)["scopes"][0]["scenarios"][0]["steps"][2]
    assert rc == 0 and step["evidence_missing"] is None
    assert step["evidence"]["acts"][0]["frames"][1]["thought"] == thought


def test_explain_unknown_run_and_scope_exit_2(tmp_path, capsys):
    root, run_id = _explain_run(tmp_path)
    assert m.main(["explain", "no-such-run", "--report-dir", str(root)]) == 2
    assert "未找到 run" in capsys.readouterr().err
    assert m.main(["explain", run_id, "no-such-scope", "--report-dir", str(root)]) == 2
    err = capsys.readouterr().err
    assert "未找到 scope" in err and "features/login.feature:6" in err   # 列出这个 run 的 scope
    assert m.main(["explain", run_id, "features/login.feature:6", "--report-dir", str(root)]) == 0


@pytest.mark.parametrize("command", ["status", "explain"])
def test_an_identifier_too_long_for_a_directory_name_is_an_unknown_run(command, tmp_path, capsys):
    """run 标识长到不能作一层目录名（按文件系统编码超过 255 字节，如手误粘贴了一大段）：与不存在的 run 一样给「未找到 run」、
    退出码 2，不以「文件名太长」的回溯结束。报告目录存在，读入口确实会去找这个名字。"""
    root = tmp_path / "reports"
    root.mkdir()
    long_id = "a" * 300
    assert m.main([command, long_id, "--report-dir", str(root)]) == 2
    assert f"未找到 run：{long_id}" in capsys.readouterr().err


def test_explain_lists_a_job_the_ending_write_ended_on_its_definition_skeleton(tmp_path, capsys):
    """由结束写结束的 job（a 出错之后 b 没有启动，由 fail-fast 那一行的结束写记 skipped）没有判定明细：以运行定义里的 job 定义为骨架
    列出它的 scenario 与 step，状态与说明取运行态（ADR 0042 决策四「数据来源」段），不给与给出 scope_id 都列出它、退出码 0。它没有
    认领时刻、没有启动过 worker：只给状态与说明（判定行），不指去看 worker 日志、不补取；有明细而零 step 记录的 a 照旧指去看日志。
    点名的 scope 不在这个 run 里时照旧以退出码 2 结束。"""
    from gherkai_core.model import RunMeta, RunState

    root = tmp_path / "reports"
    run_id = "20260910T080630Z-9fa262"
    a, b = _explain_job(scope_id="a"), _explain_job(scope_id="b")
    run_store, result_store, _rp, _mk = compose.build_local_stores(report_dir=str(root), lock_holder=compose.process_lock_holder())
    run_store.create_run(RunMeta(run_id=run_id, created_at="2026-09-10T08:06:30Z", jobs=(a, b), deadline_at="2026-01-01T01:00:00+00:00",
                                 worker_protocol_version=WORKER_PROTOCOL_VERSION),
                         RunState(run_id=run_id, status=Status.PENDING, started_at="t0",
                                  jobs={"a": JobState("a", Status.PENDING), "b": JobState("b", Status.PENDING)}))
    rid = _save_detail(result_store, run_id, JobResult(job=a, status=Status.ERROR, error_type="engine_error", message="m"))
    assert run_store.commit_job_states(run_id, [JobState("a", Status.ERROR, result_id=rid)], ended_at="t9") == CommitOutcome.OPEN
    fail_fast = RUN_ENDINGS["fail-fast"]
    assert run_store.end_run(run_id, fail_fast, ended_at="t9") is True

    rc, out, err = _explain(capsys, root, run_id)
    assert rc == 0 and err == ""
    part_a, part_b = out.split("scope b  engine=novaact  status=skipped")
    assert "scope a  engine=novaact  status=error" in part_a and "诊断细节见 worker 日志" in part_a
    assert f"判定：skipped  ({fail_fast.skipped_message})" in part_b and "诊断细节见 worker 日志" not in part_b
    assert part_b.count("无记录（未执行或未上报）") == 2 + 6  # job 定义里的两条 scenario 与它们的全部 step
    rc, out, err = _explain(capsys, root, run_id, "b", "--json")
    assert rc == 0 and err == ""
    doc = json.loads(out)
    assert (doc["run_id"], doc["status"], [sc["scope_id"] for sc in doc["scopes"]]) == (run_id, "error", ["b"])
    sc = doc["scopes"][0]
    assert {k: sc[k] for k in ("status", "message", "engine", "error_type", "session_id", "report_refs", "aborted_hint",
                               "has_step_records", "recovered_steps")} == {
        "status": "skipped", "message": fail_fast.skipped_message, "engine": "novaact", "error_type": None, "session_id": None,
        "report_refs": [], "aborted_hint": None, "has_step_records": False, "recovered_steps": 0}
    assert [(scen["scenario_id"], scen["status"], [st["record_missing"] for st in scen["steps"]]) for scen in sc["scenarios"]] == [
        ("features/login.feature:12", None, [True] * 4), ("features/login.feature:20", None, [True] * 2)]
    rc, out, _err = _explain(capsys, root, run_id, "--json")
    assert rc == 0 and [sc["scope_id"] for sc in json.loads(out)["scopes"]] == ["a", "b"]
    rc, _out, err = _explain(capsys, root, run_id, "c")
    assert rc == 2 and "未找到 scope：c" in err


def test_explain_exits_2_when_the_definition_is_missing_or_lacks_a_job_of_the_state(tmp_path, capsys):
    """explain 读整份运行定义（ADR 0042 决策四「数据来源」段）：提交记录不存在而运行态在、提交记录里缺运行态里某个 job 的定义，都以
    退出码 2 结束、stdout 为空，不显示半份结果。"""
    root, run_id = _explain_run(tmp_path)
    meta_path = root / run_id / "run_meta.json"
    d = json.loads(meta_path.read_text(encoding="utf-8"))
    meta_path.write_text(json.dumps({**d, "jobs": []}), encoding="utf-8")
    rc, out, err = _explain(capsys, root, run_id)
    assert (rc, out) == (2, "") and err.splitlines() == [
        f"run {run_id} 的提交记录不完整或形态不对（其中没有 job features/login.feature:6 的定义），本命令不能显示它。"]
    meta_path.unlink()
    rc, out, err = _explain(capsys, root, run_id, "--json")
    assert (rc, out) == (2, "") and f"run {run_id} 的提交记录不存在，读不到它的 job 定义" in err
    assert f"gherkai status {run_id} --backend local --report-dir {root}" in err


def test_explain_skeleton_of_a_device_job_is_zero_only_when_it_never_started():
    """没有明细的设备 job（由结束写结束）在 explain 里照样按目标带两个计量键（ADR 0042 决策四「JSON 形态」）。没有认领时刻的（没有
    启动过）没有会话：两键为 0、`sessions` 为空数组。带认领时刻的执行中被结束，会话只在事件流里，骨架不填：没有补取时两键为 null、
    不按 0 计（ADR 0051 决策 7）。桌面 job 的骨架不带这两个键。run 级合计不动，只合计有判定明细的 job（这里一个也没有）。"""
    import dataclasses

    from gherkai_core.model import Target
    from gherkai_core.project import run_totals

    target = Target(device="android", ui_kind="web")
    never, ended = (dataclasses.replace(_explain_job(scope_id=sid), engine="midscene", target=target) for sid in ("p", "d"))
    desktop = _explain_job(scope_id="w")
    states = {"p": JobState("p", Status.SKIPPED, message="m"), "d": JobState("d", Status.ABORTED, claimed_at="t1", message="m"),
              "w": JobState("w", Status.SKIPPED, message="m")}
    skeletons = [m._explain_skeleton(job, states[job.scope_id]) for job in (never, ended, desktop)]
    results, sources = m._explain_session_views(skeletons, without_detail=frozenset(states), claimed_without=frozenset({"d"}),
                                                recovered={}, truncations={})
    doc = m.render.explain_to_dict(run_id="r", status="aborted", evidence_reader=lambda refs: (None, None),
                                   results=results, session_sources=sources)
    by = {sc["scope_id"]: sc for sc in doc["scopes"]}
    assert (by["p"]["device_observed_s"], by["p"]["device_observed_missing"], by["p"]["sessions"], by["p"]["sessions_source"]) == (
        0.0, 0, [], None)
    assert isinstance(by["p"]["device_observed_s"], float)  # 与 run 级合计同一类型
    assert (by["d"]["device_observed_s"], by["d"]["device_observed_missing"], by["d"]["sessions"], by["d"]["sessions_source"]) == (
        None, None, [], None)
    totals = run_totals([], jobs=(never, ended, desktop))
    assert (totals["device_observed_s"], totals["device_observed_missing"]) == (0.0, 0)
    assert not {"device_observed_s", "device_observed_missing", "sessions", "sessions_source"} & set(by["w"])


_SESSION_ARN = "arn:aws:devicefarm:us-west-2:123456789012:session:proj-1/sess-1"
_SESSION_CONSOLE = ("https://us-west-2.console.aws.amazon.com/devicefarm/home?region=us-west-2"
                    "#/mobile/projects/proj-1/sessions/sess-1")


def test_explain_skeleton_takes_the_session_id_from_the_run_state(tmp_path, capsys):
    """由结束写记 aborted 的 job 在执行中记下过会话标识：explain 的骨架取运行态里的会话标识（ADR 0042 决策四「数据来源」段），`--json`
    的 session_id 与文本 scope 行的 `session=` 都是它；设备 job 的会话标识是 Device Farm 会话 ARN，骨架随之带控制台链接，桌面 job 不带。"""
    import dataclasses

    from gherkai_core.model import DeviceFarmRequest, RunMeta, RunState, Target

    root = tmp_path / "reports"
    run_id = "20260910T080630Z-9fa26b"
    device = dataclasses.replace(
        _explain_job(scope_id="d"), engine="midscene", target=Target(device="android", ui_kind="web"),
        device_request=DeviceFarmRequest(project_arn="arn:aws:devicefarm:us-west-2:123456789012:project:proj-1",
                                         os_version="15", billing_method="METERED"))
    desktop = _explain_job(scope_id="w")
    sessions = {"d": _SESSION_ARN, "w": "01a0deadbeef"}
    run_store, _result_store, _rp, _mk = compose.build_local_stores(report_dir=str(root), lock_holder=compose.process_lock_holder())
    run_store.create_run(RunMeta(run_id=run_id, created_at="2026-09-10T08:06:30Z", jobs=(device, desktop),
                                 deadline_at="2026-09-10T09:06:30+00:00", worker_protocol_version=WORKER_PROTOCOL_VERSION),
                         RunState(run_id=run_id, status=Status.PENDING, started_at="t0",
                                  jobs={sid: JobState(sid, Status.PENDING) for sid in sessions}))
    claimed = "2026-09-10T08:06:31+00:00"
    for sid, session in sessions.items():
        assert run_store.try_claim_job(run_id, sid, claimed_at=claimed) is True
        assert run_store.update_job_state(run_id, JobState(sid, Status.RUNNING, session_id=session, claimed_at=claimed)) is True
    assert run_store.end_run(run_id, RUN_ENDINGS["settle-advancer-exited"], ended_at="t9") is True

    rc, out, _err = _explain(capsys, root, run_id, "--json")
    by = {sc["scope_id"]: sc for sc in json.loads(out)["scopes"]}
    assert rc == 0 and {sid: (by[sid]["status"], by[sid]["session_id"]) for sid in by} == {
        "d": ("aborted", _SESSION_ARN), "w": ("aborted", "01a0deadbeef")}
    assert by["d"]["console_url"] == _SESSION_CONSOLE and "console_url" not in by["w"]
    rc, out, _err = _explain(capsys, root, run_id)
    part_d, part_w = out.split("scope w ")
    assert rc == 0 and f"scope d  engine=midscene  status=aborted  session={_SESSION_ARN}" in part_d
    assert f"console_url: {_SESSION_CONSOLE}" in part_d
    assert "engine=novaact  status=aborted  session=01a0deadbeef" in part_w and "console_url" not in part_w


# ---- 执行中被结束写结束的 job：会话与设备计量从事件流取（ADR 0042 决策四「JSON 形态」与决策七、ADR 0051 决策 7）----
# 事件按构造好的先后写进事件库（seq 即书写序）；结束写之后才到的会话关闭事件在序列里排在最后。

_ENDED_NO_RESULT = RUN_ENDINGS["settle-advancer-exited"].aborted_message
_DEVICE_SESSION_NAME = "gherkai-r-d"


def _device_explain_job(scope_id: str):
    import dataclasses

    from gherkai_core.model import DeviceFarmRequest, Target

    return dataclasses.replace(
        _explain_job(scope_id=scope_id), engine="midscene", target=Target(device="android", ui_kind="web"),
        device_request=DeviceFarmRequest(project_arn="arn:aws:devicefarm:us-west-2:123456789012:project:proj-1",
                                         os_version="15", billing_method="METERED"))


def _run_ended_while_running(tmp_path, jobs, *, claimed: dict, while_running=None):
    """建一个本机 run 并像处置那样结束它（执行它的进程已退出）：claimed 里的 job（scope_id → 会话标识）已认领、执行中，其余没有启动；
    结束写把执行中的记 aborted、没有启动的记 skipped，都没有判定明细。`while_running(root, run_id)` 给出时在认领之后、结束写之前调用
    （由真实的 worker 往事件库里写事件）。返回 (root, run_id)。"""
    from gherkai_core.model import RunMeta, RunState

    root = tmp_path / "reports"
    run_id = "20260910T080630Z-9fa2d0"
    run_store, _rs, _rp, _mk = compose.build_local_stores(report_dir=str(root), lock_holder=compose.process_lock_holder())
    run_store.create_run(RunMeta(run_id=run_id, created_at="2026-09-10T08:06:30Z", jobs=tuple(jobs),
                                 deadline_at="2026-09-10T09:06:30+00:00", worker_protocol_version=WORKER_PROTOCOL_VERSION),
                         RunState(run_id=run_id, status=Status.PENDING, started_at="t0",
                                  jobs={j.scope_id: JobState(j.scope_id, Status.PENDING) for j in jobs}))
    at = "2026-09-10T08:06:31+00:00"
    for sid, session in claimed.items():
        assert run_store.try_claim_job(run_id, sid, claimed_at=at) is True
        assert run_store.update_job_state(run_id, JobState(sid, Status.RUNNING, session_id=session, claimed_at=at)) is True
    if while_running is not None:
        while_running(root, run_id)
    assert run_store.end_run(run_id, RUN_ENDINGS["settle-advancer-exited"], ended_at="t9") is True
    return root, run_id


def _write_events(root, run_id, scope_id: str, lines: list[dict]) -> None:
    """按给定的先后把这个 scope 的事件行写进 run 的事件库。"""
    from gherkai_core.adapters.event_log import SqliteEventLog

    log = SqliteEventLog(compose.events_db_path(root, run_id))
    for i, d in enumerate(lines, start=1):
        log.append_event(scope_id, i, json.dumps({"scopeId": scope_id, **d}, ensure_ascii=False), 1000.0 + i)


def _device_opened() -> dict:
    return {"type": "session_opened", "name": _DEVICE_SESSION_NAME, "origin": "created", "sessionId": _SESSION_ARN,
            "device": {"platform": "android", "model": "Pixel 8"}}


def _device_closed(observed_s: float) -> dict:
    return {"type": "session_closed", "name": _DEVICE_SESSION_NAME, "release": "confirmed", "sessionId": _SESSION_ARN,
            "observedS": observed_s}


_ONE_STEP_DONE = [
    {"type": "scope_started", "sessionId": _SESSION_ARN},
    {"type": "scenario_started", "scenarioId": "features/login.feature:12"},
    {"type": "step_started", "scenarioId": "features/login.feature:12", "stepIndex": 0},
    {"type": "step_done", "scenarioId": "features/login.feature:12", "stepIndex": 0, "status": "passed"},
]


def _run_records(root, run_id):
    """一个本机 run 的记录现状：运行态的字节与 jobs/ 下的文件名（没有这个目录时为空）。"""
    jobs = root / run_id / "jobs"
    return (root / run_id / "run_state.json").read_bytes(), sorted(p.name for p in jobs.iterdir()) if jobs.exists() else []


def test_explain_gives_the_observed_seconds_of_a_device_job_ended_while_running(tmp_path, capsys):
    """执行中被结束的设备 job：worker 收尾时发出的会话关闭事件在结束写之后才进事件流，explain 从事件流取会话记录，设备占用时长是关闭
    事件里的秒数、缺计量 0，来源标为 events；已执行的 step 照常补取。没有启动过的设备 job 照旧 0、0、空清单，来源为 null。全部会话已确认
    停止时说明不追加释放提示。补取视图不写回记录：explain 前后运行态逐字节相同、jobs/ 下没有出现明细。"""
    root, run_id = _run_ended_while_running(tmp_path, [_device_explain_job("d"), _device_explain_job("p")],
                                            claimed={"d": _SESSION_ARN})
    _write_events(root, run_id, "d", [_device_opened(), *_ONE_STEP_DONE, _device_closed(612.4)])
    before = _run_records(root, run_id)
    rc, out, err = _explain(capsys, root, run_id, "--json")
    by = {sc["scope_id"]: sc for sc in json.loads(out)["scopes"]}
    d, p = by["d"], by["p"]
    assert rc == 0 and err == ""
    assert (d["device_observed_s"], d["device_observed_missing"], d["sessions_source"]) == (612.4, 0, "events")
    assert [(s["name"], s["origin"], s["release"], s["observed_s"]) for s in d["sessions"]] == [
        (_DEVICE_SESSION_NAME, "created", "confirmed", 612.4)]
    assert (d["status"], d["message"], d["aborted_hint"], d["recovered_steps"]) == ("aborted", _ENDED_NO_RESULT, None, 1)
    assert (p["device_observed_s"], p["device_observed_missing"], p["sessions"], p["sessions_source"]) == (0.0, 0, [], None)
    assert p["aborted_hint"] is None
    rc, out, _err = _explain(capsys, root, run_id)
    part_d, part_p = out.split("scope p ")
    assert rc == 0 and "device_observed_s: 612.4  device_observed_missing: 0" in part_d and "sessions_source: events" in part_d
    assert "device: platform=android  model=Pixel 8" in part_d and "可能仍在计费" not in out
    assert "device_observed_s: 0.0  device_observed_missing: 0" in part_p and "sessions_source" not in part_p
    assert _run_records(root, run_id) == before and before[1] == []


def test_explain_counts_an_open_only_session_as_missing_and_asks_to_check_the_console(tmp_path, capsys):
    """只有会话开启事件、没有关闭事件（本机执行进程已退出时，worker 收尾发出的关闭事件没有人写进事件库）：按现有规则列为未确认停止、
    计入缺计量，说明之后追加与终结函数同一句的释放提示（可能仍在计费、请到控制台核对），文本形态的判定行与控制台链接照样给出。补取视图
    不写回记录：explain 前后记录不变，再查看一次输出相同，提示不会追加两次。"""
    from gherkai_core.project import DEVICE_RELEASE_FAILED_HINT

    root, run_id = _run_ended_while_running(tmp_path, [_device_explain_job("d")], claimed={"d": _SESSION_ARN})
    _write_events(root, run_id, "d", [_device_opened(), *_ONE_STEP_DONE])
    before = _run_records(root, run_id)
    rc, out, _err = _explain(capsys, root, run_id, "--json")
    [d] = json.loads(out)["scopes"]
    assert rc == 0 and (d["device_observed_s"], d["device_observed_missing"], d["sessions_source"]) == (0.0, 1, "events")
    assert [(s["release"], s["observed_s"]) for s in d["sessions"]] == [("unconfirmed", None)]
    hint = f"{DEVICE_RELEASE_FAILED_HINT}；未确认停止的会话：{_DEVICE_SESSION_NAME}"
    assert d["message"] == f"{_ENDED_NO_RESULT}；{hint}" and d["error_type"] is None  # 不改判、不改归因
    assert _explain(capsys, root, run_id, "--json")[1] == out and _run_records(root, run_id) == before
    rc, out, _err = _explain(capsys, root, run_id)
    assert rc == 0 and f"判定：aborted  ({_ENDED_NO_RESULT}；{hint})" in out
    assert "device_observed_s: 0.0  device_observed_missing: 1" in out and f"console_url: {_SESSION_CONSOLE}" in out
    assert f"sessions: {_DEVICE_SESSION_NAME} (origin=created, release=unconfirmed, observed_s=null)" in out


def test_explain_sums_every_session_of_a_swap_taken_from_the_events(tmp_path, capsys):
    """事件流里有多个会话：获取期换台之后被替换的会话（在结束写之前已关闭，40 秒）与在用的会话（关闭事件在结束写之后才到，300.5 秒）。
    两条都列出、按开启的先后；设备占用时长是两者之和，缺计量 0；全部已确认停止，说明不追加释放提示。代表会话（运行态里的会话标识）是
    在用的那一个，设备描述与控制台链接按它给出。"""
    root, run_id = _run_ended_while_running(tmp_path, [_device_explain_job("d")], claimed={"d": _SESSION_ARN})
    _write_events(root, run_id, "d", [
        {"type": "session_opened", "name": "n-0", "origin": "created", "sessionId": "arn:n-0",
         "device": {"platform": "android", "model": "Pixel 7"}},
        {"type": "session_closed", "name": "n-0", "release": "confirmed", "sessionId": "arn:n-0", "observedS": 40.0},
        _device_opened(), *_ONE_STEP_DONE, _device_closed(300.5)])
    [d] = json.loads(_explain(capsys, root, run_id, "--json")[1])["scopes"]
    assert (d["device_observed_s"], d["device_observed_missing"], d["sessions_source"]) == (340.5, 0, "events")
    assert [(s["name"], s["release"], s["observed_s"]) for s in d["sessions"]] == [
        ("n-0", "confirmed", 40.0), (_DEVICE_SESSION_NAME, "confirmed", 300.5)]
    assert d["message"] == _ENDED_NO_RESULT and d["console_url"] == _SESSION_CONSOLE
    rc, out, _err = _explain(capsys, root, run_id)
    assert rc == 0 and "device: platform=android  model=Pixel 8" in out and "Pixel 7" not in out
    assert "device_observed_s: 340.5  device_observed_missing: 0" in out


def test_explain_lists_an_unresolved_creation_attempt_without_counting_it(tmp_path, capsys):
    """获取设备期间被结束、创建会话的请求结果未知（事件流里只有 `origin` 为 `attempted` 的开启事件，没有 step 事件）：这条尝试列进会话
    清单，计量按同一个计量函数，尝试两者都不计（占用时长 0.0、缺计量 0），说明之后追加释放提示，尝试另列为「结果未知的创建尝试」。
    再加一条在用而没有关闭事件的会话时，缺计量只计它、不计尝试。"""
    from gherkai_core.project import DEVICE_RELEASE_FAILED_HINT

    root, run_id = _run_ended_while_running(tmp_path, [_device_explain_job("d"), _device_explain_job("e")],
                                            claimed={"d": _SESSION_ARN, "e": "arn:n-2"})
    _write_events(root, run_id, "d", [{"type": "session_opened", "name": "n-1", "origin": "attempted"}])
    _write_events(root, run_id, "e", [{"type": "session_opened", "name": "n-2", "origin": "created", "sessionId": "arn:n-2"},
                                      *_ONE_STEP_DONE, {"type": "session_opened", "name": "n-3", "origin": "attempted"}])
    by = {sc["scope_id"]: sc for sc in json.loads(_explain(capsys, root, run_id, "--json")[1])["scopes"]}
    d, e = by["d"], by["e"]
    assert (d["device_observed_s"], d["device_observed_missing"], d["sessions_source"]) == (0.0, 0, "events")
    assert [(s["name"], s["origin"], s["release"], s["observed_s"]) for s in d["sessions"]] == [("n-1", "attempted", "unconfirmed", None)]
    assert d["message"] == f"{_ENDED_NO_RESULT}；{DEVICE_RELEASE_FAILED_HINT}；结果未知的创建尝试：n-1"
    assert d["scenarios"][0]["steps"][0]["record_missing"] is True and d["aborted_hint"] is None
    assert (e["device_observed_s"], e["device_observed_missing"]) == (0.0, 1)
    assert e["message"] == f"{_ENDED_NO_RESULT}；{DEVICE_RELEASE_FAILED_HINT}；未确认停止的会话：n-2；结果未知的创建尝试：n-3"


def test_explain_keeps_the_sessions_of_a_job_with_a_detail_even_when_it_reads_the_events(tmp_path, capsys):
    """有判定明细的 job 的会话与计量始终取自明细、来源标为 verdict，只有没有明细且带认领时刻的 job 才换用事件流里的会话（ADR 0042
    决策四「JSON 形态」）。这里的 aborted 设备 job（前台收到中断一类）有明细、明细里没有 step 记录，explain 为补 step 读了事件流；事件流里
    的会话与明细里的故意不同（多一条只有开启事件的会话、已关闭会话的秒数也不同），输出的会话、两个计量键与说明仍是明细里的，终结函数
    已追加的释放提示恰好出现一次。补取视图不写回记录：explain 前后运行态逐字节相同、jobs/ 下的明细文件不变；明细与运行态两个文件也
    没有被原样重写（记录的写入是先写临时文件再改名，重写之后文件的 inode 会变）。"""
    from gherkai_core.model import RunMeta, RunState, SessionRecord
    from gherkai_core.project import DEVICE_RELEASE_FAILED_HINT, append_release_hint

    job = _device_explain_job("d")
    root = tmp_path / "reports"
    run_id = "20260910T080630Z-9fa2d1"
    run_store, result_store, _rp, _mk = compose.build_local_stores(report_dir=str(root), lock_holder=compose.process_lock_holder())
    run_store.create_run(RunMeta(run_id=run_id, created_at="2026-09-10T08:06:30Z", jobs=(job,), deadline_at="2026-09-10T09:06:30+00:00",
                                 worker_protocol_version=WORKER_PROTOCOL_VERSION),
                         RunState(run_id=run_id, status=Status.PENDING, started_at="t0", jobs={"d": JobState("d", Status.PENDING)}))
    assert run_store.try_claim_job(run_id, "d", claimed_at="2026-09-10T08:06:31+00:00") is True
    sessions = [SessionRecord(session_id="arn:n-1", name="n-1", origin="created", release="confirmed", observed_s=120.0),
                SessionRecord(session_id="arn:n-2", name="n-2", origin="created")]
    message = append_release_hint("收到中断信号", sessions, job=job)
    result_id = _save_detail(result_store, run_id, JobResult(
        job=job, status=Status.ABORTED, session_id="arn:n-2", message=message, sessions=sessions,
        device_observed_s=120.0, device_observed_missing=1))
    assert run_store.commit_job_states(run_id, [JobState("d", Status.ABORTED, result_id=result_id)],
                                       ended_at="t9") == CommitOutcome.ENDED_RUN
    _write_events(root, run_id, "d", [
        {"type": "session_opened", "name": "n-1", "origin": "created", "sessionId": "arn:n-1"},
        {"type": "session_closed", "name": "n-1", "release": "confirmed", "sessionId": "arn:n-1", "observedS": 999.0},
        {"type": "session_opened", "name": "n-3", "origin": "created", "sessionId": "arn:n-3"},
        *_ONE_STEP_DONE])
    before = _run_records(root, run_id)
    detail_file = next((root / run_id / "jobs").iterdir())
    detail_bytes = detail_file.read_bytes()
    inodes = (detail_file.stat().st_ino, (root / run_id / "run_state.json").stat().st_ino)
    rc, out, _err = _explain(capsys, root, run_id, "--json")
    [d] = json.loads(out)["scopes"]
    assert rc == 0 and d["recovered_steps"] == 1 and d["aborted_hint"] is None  # 为补 step 读过事件流
    assert d["sessions_source"] == "verdict"
    assert [(s["name"], s["release"], s["observed_s"]) for s in d["sessions"]] == [
        ("n-1", "confirmed", 120.0), ("n-2", "unconfirmed", None)]
    assert (d["device_observed_s"], d["device_observed_missing"]) == (120.0, 1)
    assert d["message"] == message and d["message"].count(DEVICE_RELEASE_FAILED_HINT) == 1 and "n-3" not in d["message"]
    rc, out, _err = _explain(capsys, root, run_id)
    assert rc == 0 and "sessions_source" not in out  # 文本形态只标取自事件流的
    assert _run_records(root, run_id) == before and next((root / run_id / "jobs").iterdir()).read_bytes() == detail_bytes
    assert (detail_file.stat().st_ino, (root / run_id / "run_state.json").stat().st_ino) == inodes


@pytest.mark.parametrize("events", ["none-for-the-job", "no-session-events", "unreadable"])
def test_explain_keeps_the_verdict_metering_of_a_device_job_whose_events_hold_no_session_record(tmp_path, capsys, events):
    """本机：有判定明细的设备 job（明细里没有 step 记录，explain 为补 step 读事件流）在事件流里没有读到它的事件、读到的事件里没有会话
    事件、事件库读不出时，会话与两个计量键照旧取自明细、来源为 verdict。补取提示只陈述补 step 时读到了什么，不接到设备控制台核对的
    那一句：那一句只给会话只能取自事件流的 job（没有判定明细、带认领时刻的）。读到了事件而没有会话事件时 step 照常补上，没有提示。"""
    from gherkai_core.model import RunMeta, RunState, SessionRecord

    job = _device_explain_job("v")
    root = tmp_path / "reports"
    run_id = "20260910T080630Z-9fa2d2"
    run_store, result_store, _rp, _mk = compose.build_local_stores(report_dir=str(root), lock_holder=compose.process_lock_holder())
    run_store.create_run(RunMeta(run_id=run_id, created_at="2026-09-10T08:06:30Z", jobs=(job,), deadline_at="2026-09-10T09:06:30+00:00",
                                 worker_protocol_version=WORKER_PROTOCOL_VERSION),
                         RunState(run_id=run_id, status=Status.PENDING, started_at="t0", jobs={"v": JobState("v", Status.PENDING)}))
    assert run_store.try_claim_job(run_id, "v", claimed_at="2026-09-10T08:06:31+00:00") is True
    sessions = [SessionRecord(session_id="arn:n-v", name="n-v", origin="created", release="confirmed", observed_s=120.0)]
    result_id = _save_detail(result_store, run_id, JobResult(
        job=job, status=Status.ABORTED, session_id="arn:n-v", message="收到中断信号", sessions=sessions,
        device_observed_s=120.0, device_observed_missing=0))
    assert run_store.commit_job_states(run_id, [JobState("v", Status.ABORTED, result_id=result_id)],
                                       ended_at="t9") == CommitOutcome.ENDED_RUN
    if events == "none-for-the-job":
        _write_events(root, run_id, "another", _ONE_STEP_DONE)  # 事件库在，里面没有这个 job 的事件行
    elif events == "no-session-events":
        _write_events(root, run_id, "v", _ONE_STEP_DONE)
    else:
        compose.events_db_path(root, run_id).write_bytes(b"not a sqlite file at all")
    rc, out, _err = _explain(capsys, root, run_id, "--json")
    [v] = json.loads(out)["scopes"]
    assert rc == 0
    assert (v["sessions_source"], v["device_observed_s"], v["device_observed_missing"]) == ("verdict", 120.0, 0)
    assert [(s["name"], s["observed_s"]) for s in v["sessions"]] == [("n-v", 120.0)]
    if events == "no-session-events":
        assert (v["recovered_steps"], v["aborted_hint"]) == (1, None)
    else:
        reason = m._NO_EVENTS_FOR_SCOPE if events == "none-for-the-job" else v["aborted_hint"].split("：", 1)[1]
        assert v["aborted_hint"] == f"{m.render._ABORTED_PARTIAL_HINT}：{reason}"
        assert m._DEVICE_SESSIONS_UNCONFIRMED not in v["aborted_hint"]


def test_explain_takes_the_sessions_even_when_no_step_is_left_unrecorded(tmp_path, capsys):
    """取不取会话不以还有没有记录的 step 为条件，判据是没有判定明细且带认领时刻：这里的 job 定义里没有 step（骨架没有可补的 step），
    获取设备期间被结束，事件流里只有会话事件，explain 照样读事件流取会话与计量。"""
    import dataclasses

    job = dataclasses.replace(_device_explain_job("d"), scenarios=())
    root, run_id = _run_ended_while_running(tmp_path, [job], claimed={"d": _SESSION_ARN})
    _write_events(root, run_id, "d", [_device_opened(), _device_closed(95.0)])
    [d] = json.loads(_explain(capsys, root, run_id, "--json")[1])["scopes"]
    assert (d["device_observed_s"], d["device_observed_missing"], d["sessions_source"]) == (95.0, 0, "events")
    assert d["scenarios"] == [] and d["aborted_hint"] is None


def test_explain_gives_null_metering_when_the_events_read_hold_no_session_record(tmp_path, capsys, monkeypatch):
    """事件流里读到了这个 job 的事件、其中没有会话事件：没有读到不作证据（事件库的完整性没有哪一方保证），两个计量键为 null、会话清单为空、
    来源为 null，不按「没有开过会话」给 0。已执行的 step 照常补上，补取提示的前半句因此只说会话记录这一项，原因只陈述读到了什么，设备
    job 之后接到设备控制台核对的一句。本机事件库不过期，认领之后过了多久都一样。"""
    from datetime import datetime, timezone

    root, run_id = _run_ended_while_running(tmp_path, [_device_explain_job("d")], claimed={"d": _SESSION_ARN})
    _write_events(root, run_id, "d", _ONE_STEP_DONE)
    monkeypatch.setattr(m.compose, "now", lambda: datetime(2027, 9, 10, tzinfo=timezone.utc))  # 认领之后一年
    [d] = json.loads(_explain(capsys, root, run_id, "--json")[1])["scopes"]
    assert (d["device_observed_s"], d["device_observed_missing"], d["sessions"], d["sessions_source"]) == (None, None, [], None)
    hint = f"{m.render._ABORTED_SESSIONS_HINT}：{m._NO_SESSION_EVENTS}；{m._DEVICE_SESSIONS_UNCONFIRMED}"
    assert d["aborted_hint"] == hint and d["message"] == _ENDED_NO_RESULT
    assert d["recovered_steps"] == 1 and d["scenarios"][0]["steps"][0]["record_source"] == "events"
    rc, out, _err = _explain(capsys, root, run_id)
    assert rc == 0 and "device_observed_s: null  device_observed_missing: null" in out and hint in out
    assert "sessions_source" not in out


# 已认领、没有判定明细的设备 job 从事件流读到的几种组合（每项是这个 job 的事件行，按书写序）。读到了会话记录（会话开启或关闭事件，含结果
# 未知的创建尝试）的组合计量是数，其余计量是 null 并带原因
_READ_COMBINATIONS = {
    "no-events": [],
    "non-session-only": _ONE_STEP_DONE,
    "opened-only": [_device_opened(), *_ONE_STEP_DONE],
    "opened-and-closed": [_device_opened(), *_ONE_STEP_DONE, _device_closed(612.4)],
    "closed-only": [*_ONE_STEP_DONE, _device_closed(30.0)],
    "several-sessions": [
        {"type": "session_opened", "name": "n-0", "origin": "created", "sessionId": "arn:n-0"},
        {"type": "session_closed", "name": "n-0", "release": "confirmed", "sessionId": "arn:n-0", "observedS": 40.0},
        _device_opened(), *_ONE_STEP_DONE],
    "unresolved-attempt": [{"type": "session_opened", "name": "n-1", "origin": "attempted"}],
}
# 原因句只陈述读到了什么：不出现对原因的断言
_CAUSE_CLAIMS = ("没有启动", "没有发出", "已退出", "被中止")


def _assert_meters_only_what_it_read(d: dict, lines: list) -> None:
    """已认领、没有判定明细的设备 job 的那一项满足同一条性质：两个计量键是数当且仅当读到了会话记录，否则两键为 null、会话清单为空、来源为
    null，并带一句原因（只陈述读到了什么，之后接到设备控制台核对的一句）；任何组合下都不出现「没有读到会话而给 0」。读到的 step 照常
    补上，与是否读到会话记录无关。"""
    read_sessions = any(ln["type"] in ("session_opened", "session_closed") for ln in lines)
    keys = (d["device_observed_s"], d["device_observed_missing"])
    if read_sessions:
        assert isinstance(keys[0], float) and isinstance(keys[1], int) and d["sessions"] and d["sessions_source"] == "events"
        assert d["aborted_hint"] is None
    else:
        assert keys == (None, None) and d["sessions"] == [] and d["sessions_source"] is None
        assert d["aborted_hint"] is not None and d["aborted_hint"].endswith(m._DEVICE_SESSIONS_UNCONFIRMED)
        assert not any(claim in d["aborted_hint"] for claim in _CAUSE_CLAIMS)
    assert d["recovered_steps"] == (1 if any(ln["type"] == "step_done" for ln in lines) else 0)


@pytest.mark.parametrize("combination", list(_READ_COMBINATIONS))
def test_explain_meters_a_device_job_ended_while_running_only_from_the_session_records_it_read(tmp_path, capsys, combination):
    """本机：已认领、没有判定明细的设备 job，按读到的事件的各种组合查看，都满足 `_assert_meters_only_what_it_read` 的性质。另有一个
    桌面 job w 带一条 step 的事件，让事件库存在（「没有事件」那一组读到的是事件库里没有这个 job 的事件行，不是没有事件库）。"""
    lines = _READ_COMBINATIONS[combination]
    root, run_id = _run_ended_while_running(tmp_path, [_device_explain_job("d"), _explain_job(scope_id="w")],
                                            claimed={"d": _SESSION_ARN, "w": "bs-1"})
    _write_events(root, run_id, "w", _ONE_STEP_DONE)
    _write_events(root, run_id, "d", lines)
    by = {sc["scope_id"]: sc for sc in json.loads(_explain(capsys, root, run_id, "--json")[1])["scopes"]}
    _assert_meters_only_what_it_read(by["d"], lines)


@pytest.mark.parametrize("combination", list(_READ_COMBINATIONS))
def test_explain_cloud_meters_a_device_job_ended_while_running_only_from_the_session_records_it_read(monkeypatch, capsys,
                                                                                                     combination):
    """云端与本机同一种处理，差别只在读事件的方式：按读到的事件的各种组合查看 events 表，都满足 `_assert_meters_only_what_it_read` 的
    性质（还在事件保留期之内）。"""
    lines = _READ_COMBINATIONS[combination]
    _cloud_ended_device_job(monkeypatch)
    events = _CloudEvents(monkeypatch, {"d": lines} if lines else {})
    d = _explain_cloud_scopes(capsys)["d"]
    assert events.reads == [["d"]]
    _assert_meters_only_what_it_read(d, lines)


# core 测试用的假 worker（WORKER_MODE 控制行为）：hang 形态发出 scope 开始与 scenario 开始之后一直等，收到停止请求才退出
_ECHO_WORKER = Path(__file__).resolve().parents[2] / "core" / "tests" / "fixtures" / "echo_worker.py"


def test_run_stops_a_job_whose_event_cannot_reach_the_local_event_store_and_records_it_as_error(tmp_path, monkeypatch, capsys):
    """经真实组件（ADR 0042 决策七第 1 条）：前台 `run` 照组合根的装配执行（真实的调度循环、本机存储、事件记录器与 SQLite 事件库，
    worker 是经定位链第一级指定的真实子进程），写 scenario_started 那一条事件时事件库报写满。hang 形态的 worker 只在收到停止请求时
    退出，run 结束即说明它被停下了，进程已不存在；这个 job 记为 error、归因 engine_error，说明是那一句（带原错误）加核对提示，退出码 1。事件库
    里只有写不进的那一条之前的事件。explain 读判定明细，给出同一个状态、归因与说明。job 预算取 10 秒：实现退回吞掉异常继续时 worker
    一直不退出，到点被停下、判为超时，用例失败而不挂住。"""
    import os
    import shlex
    import sqlite3
    import sys

    from gherkai_core.adapters.event_log import SqliteEventLog
    from gherkai_core.errors import EventRecordWriteFailed

    real_append = SqliteEventLog.append_event

    def append_event(self, scope_id, seq, line, emit_ts):
        if '"scenario_started"' in line:
            raise sqlite3.OperationalError("database or disk is full")
        real_append(self, scope_id, seq, line, emit_ts)

    monkeypatch.setattr(SqliteEventLog, "append_event", append_event)
    pid_file = tmp_path / "pids"
    monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CMD", shlex.join([sys.executable, str(_ECHO_WORKER)]))
    monkeypatch.setenv("WORKER_MODE", "hang")
    monkeypatch.setenv("WORKER_PID_FILE", str(pid_file))
    reports = tmp_path / "reports"
    try:
        rc = m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(reports), "--default-job-timeout", "10",
                     "--json"])
    finally:
        pids = [int(p) for p in pid_file.read_text().split()] if pid_file.exists() else []
        alive = []
        for pid in pids:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            alive.append(pid)
            os.killpg(pid, 9)
    cap = capsys.readouterr()
    assert pids and not alive, (pids, alive)
    # 判定出自截断：写不进的那一句之后接核对提示（ADR 0034 机制二「事件流被截断过时无论判定为何」条）
    expected = f"{EventRecordWriteFailed('x', sqlite3.OperationalError('database or disk is full'))}；{TRUNCATION_CHECK_HINT}"
    assert "database or disk is full" in expected
    doc = json.loads(cap.out)
    assert rc == 1 and doc["status"] == "error", cap.err
    [job] = doc["jobs"]
    assert (job["status"], job["error_type"], job["message"]) == ("error", "engine_error", expected)
    [run_dir] = [d for d in reports.iterdir() if d.is_dir()]
    stored = [r.event.type for r in SqliteEventLog(compose.events_db_path(reports, run_dir.name)).records() if r.kind == "event"]
    assert stored == ["scope_started"]
    [scope] = json.loads(_explain(capsys, reports, run_dir.name, "--json")[1])["scopes"]
    assert (scope["status"], scope["error_type"], scope["message"]) == ("error", "engine_error", expected)


@pytest.mark.timeout(60)
def test_run_keeps_the_write_failure_of_a_slowly_stopping_job_when_fail_fast_stops_the_run(tmp_path, monkeypatch, capsys):
    """经命令行入口（ADR 0034 机制二首次仲裁、ADR 0042 决策七第 1 条）：前台 `run` 照组合根的装配执行，worker 是真实子进程，给了
    --fail-fast。a 写 scenario_started 那一条事件时事件库报写满，它的停止较慢；a 的停止请求到了之后 b 才崩溃，引起全体停止。决定停掉 a
    的那一刻已经落定，a 在记录与 --json 里都是 error、engine_error 与写不进的那一句，不是「fail-fast：其他 job 失败」；b 是 error，c
    被中止。先后由文件固定、每个文件至多等 10 秒：b 等到两个文件都出现才崩溃，一个是 a 收到停止请求时建的，一个是 c 装好 SIGTERM
    处理函数、发出第一条事件之后建的（c 还没有装好处理函数时，全体停止发给它的 SIGTERM 按缺省动作直接结束它，放行 a 的文件就建不出
    来）；c 收到全体停止的停止请求时建的文件放行 a 的退出。收尾时强杀仍存活的 worker。"""
    import os
    import shlex
    import sqlite3
    import sys

    from gherkai_core.adapters.event_log import SqliteEventLog
    from gherkai_core.adapters.run_store.local import LocalRunStore
    from gherkai_core.errors import EventRecordWriteFailed

    feat = tmp_path / "slow.feature"
    feat.write_text("Feature: F\n"
                    "  Scenario: mode:slow_stop\n    When \"x\"\n"     # a：第 2 行
                    "  Scenario: mode:crash\n    When \"y\"\n"         # b：第 4 行
                    "  Scenario: mode:hang_release\n    When \"z\"\n",  # c：第 6 行
                    encoding="utf-8")
    real_append = SqliteEventLog.append_event

    def append_event(self, scope_id, seq, line, emit_ts):
        if scope_id.endswith(":2") and '"scenario_started"' in line:
            raise sqlite3.OperationalError("database or disk is full")
        real_append(self, scope_id, seq, line, emit_ts)

    monkeypatch.setattr(SqliteEventLog, "append_event", append_event)
    pid_file, stopping, released = tmp_path / "pids", tmp_path / "a-stopping", tmp_path / "a-released"
    ready_dir = tmp_path / "ready"
    ready_dir.mkdir()
    c_ready = ready_dir / "hang_release.ready"
    monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CMD", shlex.join([sys.executable, str(_ECHO_WORKER)]))
    monkeypatch.setenv("WORKER_PID_FILE", str(pid_file))
    monkeypatch.setenv("WORKER_READY_DIR", str(ready_dir))
    monkeypatch.setenv("WORKER_STOPPING_FILE", str(stopping))
    monkeypatch.setenv("WORKER_CRASH_AFTER_FILE", os.pathsep.join([str(stopping), str(c_ready)]))
    monkeypatch.setenv("WORKER_STOP_AFTER_FILE", str(released))
    reports = tmp_path / "reports"
    try:
        rc = m.main(["run", str(feat), "--report-dir", str(reports), "--max-concurrency", "3", "--fail-fast",
                     "--default-job-timeout", "30", "--json"])
    finally:
        pids = [int(p) for p in pid_file.read_text().split()] if pid_file.exists() else []
        alive = []
        for pid in pids:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            alive.append(pid)
            os.killpg(pid, 9)
    cap = capsys.readouterr()
    assert len(pids) == 3 and not alive, (pids, alive)
    # 先后确如所设：a 收到过停止请求，c 在 b 崩溃之前已能处理停止请求，c 收到过全体停止的停止请求
    assert stopping.exists() and c_ready.exists() and released.exists()
    # 判定出自截断：写不进的那一句之后接核对提示（ADR 0034 机制二「事件流被截断过时无论判定为何」条）
    expected = f"{EventRecordWriteFailed('x', sqlite3.OperationalError('database or disk is full'))}；{TRUNCATION_CHECK_HINT}"
    doc = json.loads(cap.out)
    assert rc == 1 and doc["status"] == "error", cap.err
    by = {j["scope_id"].rsplit(":", 1)[1]: j for j in doc["jobs"]}
    assert (by["2"]["status"], by["2"]["error_type"], by["2"]["message"]) == ("error", "engine_error", expected)
    assert by["4"]["status"] == "error"
    assert (by["6"]["status"], by["6"]["message"]) == ("aborted", "fail-fast：其他 job 失败，本 job 被中止")
    [run_dir] = [d for d in reports.iterdir() if d.is_dir()]
    a_id = next(j["scope_id"] for j in doc["jobs"] if j["scope_id"].endswith(":2"))
    state = LocalRunStore(reports).load_run_state(run_dir.name).jobs[a_id]
    assert state.status == Status.ERROR and state.result_id is not None  # 由执行结果结束、点名了判定明细
    scopes = {sc["scope_id"]: sc for sc in json.loads(_explain(capsys, reports, run_dir.name, "--json")[1])["scopes"]}
    assert (scopes[a_id]["status"], scopes[a_id]["error_type"], scopes[a_id]["message"]) == ("error", "engine_error", expected)


@pytest.mark.parametrize("named", [(), ("d",)], ids=["all-jobs", "named-d"])
@pytest.mark.parametrize("form", ["json", "text"])
@pytest.mark.parametrize("events", ["other-job-only", "unreadable", "no-db"], ids=["no-record-for-the-job", "unreadable-db", "no-db"])
def test_explain_gives_null_metering_and_the_reason_when_the_sessions_cannot_be_read(tmp_path, capsys, events, form, named):
    """执行中被结束、都没有判定明细的设备 job d 与桌面 job w，会话取不到时如实给未知：事件库里只有 w 的 :12 第 0 步的事件、事件库是一个
    内容为「not a sqlite file at all」的文件、run 目录里没有 events.db。explain 与 explain d，--json 与文本形态，都以退出码 0 结束、
    标准错误为空，标准输出整份比对：d 的会话清单为空、来源与两个计量键为 null（文本形态写 null），补取提示是前半句（step 的记录、证据
    与会话记录）接原因、再接到设备控制台核对的一句（本机事件库不过期，没有确知已停下的会话）。w 不接核对句：事件库里有它的那一步时补到
    这一步，前半句只说会话记录；没有读到它的事件时前半句与 d 的相同（ADR 0042 决策七第 3 条）。--json 的文档按值连同类型比。"""
    root, run_id = _run_ended_while_running(tmp_path, [_device_explain_job("d"), _explain_job(scope_id="w")],
                                            claimed={"d": _SESSION_ARN, "w": "bs-1"})
    if events == "other-job-only":
        _write_events(root, run_id, "w", _ONE_STEP_DONE)
    elif events == "unreadable":
        compose.events_db_path(root, run_id).write_bytes(b"not a sqlite file at all")
    ended = "执行这个 run 的 gherkai 进程已退出，job 没有结果（已记为已结束）"
    check = "无法据事件流确认这个 job 是否开启过远程访问会话、会话是否已经停止，需要时请在设备控制台核对"
    both = "无法从事件流补取本 job 已执行 step 的记录、证据与会话记录："
    reason = {"other-job-only": "事件流里没有读到这个 job 的事件",
              "unreadable": "事件流记录读取失败：file is not a database。处理好原因之后重新执行 explain",
              "no-db": "本机没有这个 run 的事件流记录（run 目录里没有 events.db）"}[events]
    d_hint = f"{both}{reason}；{check}"
    if events == "other-job-only":
        w_hint, w_recovered, w_scenarios = "无法从事件流补取本 job 的会话记录：读到的这个 job 的事件里没有会话记录", 1, \
            _first_step_recovered_scenarios_json()
    else:
        w_hint, w_recovered, w_scenarios = f"{both}{reason}", 0, _unrecorded_scenarios_json()

    got = cli_exit(capsys, ["explain", run_id, *named, *(["--json"] if form == "json" else []), "--report-dir", str(root)])
    if form == "json":
        d = {"scope_id": "d", "engine": "midscene", "status": "aborted", "error_type": None, "message": ended,
             "session_id": _SESSION_ARN, "report_refs": [], "aborted_hint": d_hint, "has_step_records": False, "recovered_steps": 0,
             "sessions": [], "device_observed_s": None, "device_observed_missing": None, "sessions_source": None,
             "console_url": _SESSION_CONSOLE, "scenarios": _unrecorded_scenarios_json()}
        w = {"scope_id": "w", "engine": "novaact", "status": "aborted", "error_type": None, "message": ended, "session_id": "bs-1",
             "report_refs": [], "aborted_hint": w_hint, "has_step_records": False, "recovered_steps": w_recovered,
             "scenarios": w_scenarios}
        assert (got.code, _typed(json_doc(got.out)), got.err) == (
            0, _typed({"run_id": run_id, "status": "aborted", "scopes": [d] if named else [d, w]}), "")
    else:
        d = [(1, f"scope d  engine=midscene  status=aborted  session={_SESSION_ARN}"),
             (2, f"console_url: {_SESSION_CONSOLE}"),
             (2, "device_observed_s: null  device_observed_missing: null"),
             (2, f"判定：aborted  ({ended})"),
             (2, "诊断细节见 worker 日志"),
             (2, d_hint),
             *_unrecorded_scenario_nodes(2)]
        w = [(1, "scope w  engine=novaact  status=aborted  session=bs-1"),
             (2, f"判定：aborted  ({ended})"),
             *([] if w_recovered else [(2, "诊断细节见 worker 日志")]),
             (2, w_hint),
             *(_first_step_recovered_scenario_nodes(2) if w_recovered else _unrecorded_scenario_nodes(2))]
        assert (got.code, parse_output(got.out), got.err) == (
            0, [Tree([(0, f"run {run_id}  status=aborted"), *d, *([] if named else w)])], "")


def _record_protocol(root, run_id: str, value) -> None:
    """把本机 run 的运行定义里记下的 worker 协议版本改成 value（None 即写 null；`...` 即删去这个键）。"""
    path = root / run_id / "run_meta.json"
    d = json.loads(path.read_text(encoding="utf-8"))
    if value is ...:
        del d["worker_protocol_version"]
    else:
        d["worker_protocol_version"] = value
    path.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


# 补取提示里各要素的现文，照 ADR 0042 决策七「explain 的用法」手写（期望值不取自生产常量）：没有取到的那几项（没有判定明细的 job 连同
# 会话记录一并说明，有判定明细的只说 step）、到设备控制台核对的那一句、认领时刻读不出时的原因（只说无法确认是否已开始过期）
_NOT_RECOVERED_WITH_SESSIONS = "无法从事件流补取本 job 已执行 step 的记录、证据与会话记录："
_NOT_RECOVERED_STEPS_ONLY = "无法从事件流补取本 job 已执行 step 的记录与证据："
_CHECK_ON_THE_DEVICE_CONSOLE = "无法据事件流确认这个 job 是否开启过远程访问会话、会话是否已经停止，需要时请在设备控制台核对"
_CLAIM_TIME_UNREADABLE = "运行状态记录里这个 job 开始执行的时刻（claimed_at）缺失或读不出，无法确认事件流里它的记录是否已开始过期"


def test_recovery_hint_constants_are_the_sentences_written_above():
    """explain 补取提示的整句比对里，期望值有几处部件取自生产常量（两种前半句、到设备控制台核对的那一句、认领时刻读不出时的原因）：各在
    这里与上面手写的现文逐字比一次，那些整句比对由此同样钉住了措辞，常量里多出的一句或一段照得出。"""
    assert f"{m.render._ABORTED_NO_SESSIONS_HINT}：" == _NOT_RECOVERED_WITH_SESSIONS
    assert f"{m.render._ABORTED_PARTIAL_HINT}：" == _NOT_RECOVERED_STEPS_ONLY
    assert m._DEVICE_SESSIONS_UNCONFIRMED == _CHECK_ON_THE_DEVICE_CONSOLE
    assert m._CLAIM_UNREADABLE == _CLAIM_TIME_UNREADABLE


# _explain_job 两个 scenario 的 step（index、关键字、原文），照它的定义手写
_EXPLAIN_JOB_SCENARIOS = (
    ("features/login.feature:12", "密码错误时不放行", (("Given", '"https://app.example.com/login"'), ("When", "输入用户名「alice」与密码「wrong」"),
                                                      ("Then", "页面显示「登录成功」"), ("When", "点击「退出」"))),
    ("features/login.feature:20", "锁定账户提示", (("Given", '"https://app.example.com/login"'), ("Then", "页面提示「账户已锁定」"))),
)


def _unrecorded_scenarios_json() -> list[dict]:
    """没有任何记录的 _explain_job 在 explain --json 里的 scenarios：每个 step 都没有记录、没有证据引用。"""
    return [{"scenario_id": sid, "name": name, "status": None, "unfinished": False, "steps": [
        {"index": i, "keyword": kw, "text": text, "status": None, "votes": None, "error_type": None, "message": None,
         "shortcircuited": False, "duration_ms": None, "report_refs": [], "record_missing": True, "record_source": None,
         "evidence": None, "evidence_missing": "no_ref"} for i, (kw, text) in enumerate(steps)]}
        for sid, name, steps in _EXPLAIN_JOB_SCENARIOS]


def _unrecorded_scenario_nodes(level: int) -> list[tuple[int, str]]:
    """同上在文本形态的树里：每个 scenario 一个节点，其下每个 step 一个节点，都写「无记录」。"""
    nodes = []
    for sid, name, steps in _EXPLAIN_JOB_SCENARIOS:
        nodes.append((level, f"scenario {sid}  {name}  无记录（未执行或未上报）"))
        nodes += [(level + 1, f"step {i}  {kw} {text}  无记录（未执行或未上报）") for i, (kw, text) in enumerate(steps)]
    return nodes


def _first_step_recovered_scenarios_json() -> list[dict]:
    """同上，只有 :12 的第 0 步从事件流补到（`_ONE_STEP_DONE`：passed，step_started 与 step_done 相隔一秒），:12 没有 scenario_done、
    标为未完成。"""
    scenarios = _unrecorded_scenarios_json()
    scenarios[0]["unfinished"] = True
    scenarios[0]["steps"][0].update(status="passed", duration_ms=1000.0, record_missing=False, record_source="events")
    return scenarios


def _first_step_recovered_scenario_nodes(level: int) -> list[tuple[int, str]]:
    """同上在文本形态的树里：:12 行标「未完成」，它的第 0 步写 passed、时长与「（记录取自事件流）」，其余照 `_unrecorded_scenario_nodes`。"""
    nodes = _unrecorded_scenario_nodes(level)
    sid, name, steps = _EXPLAIN_JOB_SCENARIOS[0]
    kw, text = steps[0]
    nodes[0] = (level, f"scenario {sid}  {name}  未完成")
    nodes[1] = (level + 1, f"step 0  {kw} {text}  passed  (1.0s)  （记录取自事件流）")
    return nodes


def _typed(value):
    """值连同每一个标量的类型：映射逐键展开，列表与元组逐层展开并带上自己的类型，标量写成 (类型, 值)。按它比，true 与 1、false 与 0、
    120 与 120.0 都不相等；explain --json 的文档、发出的请求（`AwsRequest` 是元组）与 runs 表的条目都按它比。"""
    if isinstance(value, dict):
        return {key: _typed(v) for key, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value), [_typed(v) for v in value]
    return type(value), value


def _ended_run_with_session_events(tmp_path, *, recorded: int, written: "str | None" = None):
    """本机 run 执行中被结束：设备 job d（会话标识为远程访问会话的 ARN）与桌面 job w（会话标识 bs-1）都认领过、都没有判定明细。事件库里
    d 有远程访问会话的开启与关闭（observedS 300.5）和 :12 第 0 步的 step_done，w 有浏览器会话 bs-1 的开启与关闭（release confirmed）和
    同一条 step_done。运行定义记下的 worker 协议版本改成 recorded，写出版本改成 written（None 即保持 null）。返回 (root, run_id)。"""
    root, run_id = _run_ended_while_running(tmp_path, [_device_explain_job("d"), _explain_job(scope_id="w")],
                                            claimed={"d": _SESSION_ARN, "w": "bs-1"})
    _write_events(root, run_id, "d", [_device_opened(), *_ONE_STEP_DONE, _device_closed(300.5)])
    _write_events(root, run_id, "w", [{"type": "session_opened", "name": "bs-1", "origin": "created", "sessionId": "bs-1"},
                                      *_ONE_STEP_DONE,
                                      {"type": "session_closed", "name": "bs-1", "release": "confirmed", "sessionId": "bs-1"}])
    _record_protocol(root, run_id, recorded)
    if written is not None:
        path = root / run_id / "run_meta.json"
        d = json.loads(path.read_text(encoding="utf-8"))
        d["cli_version"] = written
        path.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    return root, run_id


@pytest.mark.parametrize("recorded, written, events", [
    (3, None, "valid"), (3, None, "not-sqlite"), (3, None, "unreadable"),
    (1, None, "valid"), (1, None, "not-sqlite"), (1, None, "unreadable"),
    (1, "9.9.0", "valid"),
], ids=["higher-valid", "higher-not-sqlite", "higher-unreadable", "lower-valid", "lower-not-sqlite", "lower-unreadable",
        "lower-written-by-9.9.0"])
def test_explain_says_what_it_did_not_recover_and_where_to_check_when_the_worker_protocol_differs(tmp_path, capsys, recorded,
                                                                                                written, events):
    """本机 run 的运行定义记下比本机（2）大的 3 或小的 1、写出版本为 null，事件库合法、内容为「not a sqlite file at all」或权限 000；另加
    记下 1、写出版本为 9.9.0、事件库合法：执行中被结束、没有判定明细的设备 job d 与桌面 job w 都不补取（ADR 0042 决策七「explain 的
    用法」）。explain 与 explain --json 都以退出码 0 结束、标准错误为空，两种形态的标准输出整份比对：d 的补取提示是前半句（step 的记录、
    证据与会话记录）接协议版本那一句、再接到设备控制台核对的那一句，w 的不接核对句，两者都不带写出版本；d 的会话为空、来源与两个计量
    键为 null，w 的事件里有浏览器会话，仍不带会话的两个键；判定与说明照常。每次调用打开的文件整份比对：报告目录、两次 run_meta.json
    （头与整份运行定义）、run_state.json，事件库一次都不打开。"""
    root, run_id = _ended_run_with_session_events(tmp_path, recorded=recorded, written=written)
    db = compose.events_db_path(root, run_id)
    if events == "not-sqlite":
        db.write_bytes(b"not a sqlite file at all")
    elif events == "unreadable":
        db.chmod(0)
    ended = "执行这个 run 的 gherkai 进程已退出，job 没有结果（已记为已结束）"
    not_recovered = f"无法从事件流补取本 job 已执行 step 的记录、证据与会话记录：这个 run 记下的 worker 协议版本是 {recorded}，本机是 2"
    check = "无法据事件流确认这个 job 是否开启过远程访问会话、会话是否已经停止，需要时请在设备控制台核对"
    opened = [FileOpen(".", "r"), FileOpen(f"{run_id}/run_meta.json", "r"), FileOpen(f"{run_id}/run_meta.json", "r"),
              FileOpen(f"{run_id}/run_state.json", "r")]

    with opened_files(root) as opens:
        got = cli_exit(capsys, ["explain", run_id, "--json", "--report-dir", str(root)])
    assert (got.code, _typed(json_doc(got.out)), got.err) == (0, _typed({"run_id": run_id, "status": "aborted", "scopes": [
        {"scope_id": "d", "engine": "midscene", "status": "aborted", "error_type": None, "message": ended, "session_id": _SESSION_ARN,
         "report_refs": [], "aborted_hint": f"{not_recovered}；{check}", "has_step_records": False, "recovered_steps": 0,
         "sessions": [], "device_observed_s": None, "device_observed_missing": None, "sessions_source": None,
         "console_url": _SESSION_CONSOLE, "scenarios": _unrecorded_scenarios_json()},
        {"scope_id": "w", "engine": "novaact", "status": "aborted", "error_type": None, "message": ended, "session_id": "bs-1",
         "report_refs": [], "aborted_hint": not_recovered, "has_step_records": False, "recovered_steps": 0,
         "scenarios": _unrecorded_scenarios_json()}]}), "")
    assert opens == opened

    with opened_files(root) as opens:
        got = cli_exit(capsys, ["explain", run_id, "--report-dir", str(root)])
    assert (got.code, parse_output(got.out), got.err) == (0, [Tree([
        (0, f"run {run_id}  status=aborted"),
        (1, f"scope d  engine=midscene  status=aborted  session={_SESSION_ARN}"),
        (2, f"console_url: {_SESSION_CONSOLE}"),
        (2, "device_observed_s: null  device_observed_missing: null"),
        (2, f"判定：aborted  ({ended})"),
        (2, "诊断细节见 worker 日志"),
        (2, f"{not_recovered}；{check}"),
        *_unrecorded_scenario_nodes(2),
        (1, "scope w  engine=novaact  status=aborted  session=bs-1"),
        (2, f"判定：aborted  ({ended})"),
        (2, "诊断细节见 worker 日志"),
        (2, not_recovered),
        *_unrecorded_scenario_nodes(2),
    ])], "")
    assert opens == opened


def test_explain_of_a_run_recording_this_worker_protocol_recovers_both_jobs_from_the_local_events(tmp_path, capsys):
    """对照：同一组 d 与 w、事件库合法，运行定义记下的 worker 协议版本与本机相同（2）、写出版本为 null。explain --json 以退出码 0 结束、
    标准错误为空，标准输出整份比对：d 与 w 都从事件流补到 :12 的第 0 步、都没有补取提示；d 的会话是事件流里那一条（gherkai-r-d，release
    confirmed，observed_s 300.5），来源 events，两个计量键为 300.5 与 0；w 的会话是 bs-1（observed_s null），来源 events。打开的文件整份
    比对：报告目录、两次 run_meta.json、run_state.json 之后以只读方式打开事件库一次。"""
    root, run_id = _ended_run_with_session_events(tmp_path, recorded=2)
    ended = "执行这个 run 的 gherkai 进程已退出，job 没有结果（已记为已结束）"

    with opened_files(root) as opens:
        got = cli_exit(capsys, ["explain", run_id, "--json", "--report-dir", str(root)])
    assert (got.code, _typed(json_doc(got.out)), got.err) == (0, _typed({"run_id": run_id, "status": "aborted", "scopes": [
        {"scope_id": "d", "engine": "midscene", "status": "aborted", "error_type": None, "message": ended, "session_id": _SESSION_ARN,
         "report_refs": [], "aborted_hint": None, "has_step_records": False, "recovered_steps": 1,
         "sessions": [{"session_id": _SESSION_ARN, "name": "gherkai-r-d", "origin": "created", "release": "confirmed",
                       "observed_s": 300.5, "provider_minutes": None, "device": {"platform": "android", "model": "Pixel 8"}}],
         "device_observed_s": 300.5, "device_observed_missing": 0, "sessions_source": "events", "console_url": _SESSION_CONSOLE,
         "scenarios": _first_step_recovered_scenarios_json()},
        {"scope_id": "w", "engine": "novaact", "status": "aborted", "error_type": None, "message": ended, "session_id": "bs-1",
         "report_refs": [], "aborted_hint": None, "has_step_records": False, "recovered_steps": 1,
         "sessions": [{"session_id": "bs-1", "name": "bs-1", "origin": "created", "release": "confirmed", "observed_s": None,
                       "provider_minutes": None, "device": None}],
         "sessions_source": "events", "scenarios": _first_step_recovered_scenarios_json()}]}), "")
    assert opens == [FileOpen(".", "r"), FileOpen(f"{run_id}/run_meta.json", "r"), FileOpen(f"{run_id}/run_meta.json", "r"),
                     FileOpen(f"{run_id}/run_state.json", "r"), FileOpen(f"{run_id}/events.db", "sqlite?mode=ro")]


@pytest.mark.parametrize("recorded", [1, 3], ids=["lower", "higher"])
def test_explain_does_not_recover_the_steps_of_a_job_with_detail_when_the_worker_protocol_differs(tmp_path, capsys, recorded):
    """有判定明细、因有无记录的 step 而要补取的本机桌面 job features/login.feature:6：明细是 job 级判定（timeout，「job 墙钟预算用尽
    被停」）、没有 step 记录，事件库里有 :12 执行到第三步的事件，运行定义记下 1 或 3。explain --json 以退出码 0 结束、标准错误为空，标准
    输出整份比对：补取提示的前半句只说 step（记录与证据）、接协议版本那一句，每个 step 都没有记录，不带会话的两个键。打开的文件整份
    比对：报告目录、两次 run_meta.json、run_state.json 与点名的那份判定明细，事件库一次都不打开。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore

    root, run_id = _explain_run(tmp_path, job_only=True)
    scope = "features/login.feature:6"
    _events_db_with_unfinished_scenario(root, run_id, scope, "file:///tmp/none.json")
    _record_protocol(root, run_id, recorded)
    named = LocalRunStore(root).load_run_state(run_id).jobs[scope].result_id  # 存明细时生成、终态写点名的标识

    with opened_files(root) as opens:
        got = cli_exit(capsys, ["explain", run_id, "--json", "--report-dir", str(root)])
    assert (got.code, _typed(json_doc(got.out)), got.err) == (0, _typed({"run_id": run_id, "status": "aborted", "scopes": [
        {"scope_id": scope, "engine": "novaact", "status": "aborted", "error_type": "timeout", "message": "job 墙钟预算用尽被停",
         "session_id": "01a0deadbeef", "report_refs": [{"kind": "summary", "ref": "file:///tmp/summary.json", "label": "summary"}],
         "aborted_hint": f"无法从事件流补取本 job 已执行 step 的记录与证据：这个 run 记下的 worker 协议版本是 {recorded}，本机是 2",
         "has_step_records": False, "recovered_steps": 0, "scenarios": _unrecorded_scenarios_json()}]}), "")
    assert opens == [FileOpen(".", "r"), FileOpen(f"{run_id}/run_meta.json", "r"), FileOpen(f"{run_id}/run_meta.json", "r"),
                     FileOpen(f"{run_id}/run_state.json", "r"), FileOpen(f"{run_id}/jobs/{named}.json", "r")]


def test_explain_reads_a_run_in_a_read_only_directory_without_touching_its_events_db(tmp_path, capsys):
    """真实的 SQLite 与目录权限：run 目录与报告目录都不可写、目录里没有 -wal 与 -shm（SQLite 的只读打开在这里以
    SQLITE_READONLY_DIRECTORY 失败），执行中被结束的设备 job d 的事件库里有会话的开启、:12 第 0 步的完成与会话的关闭（observedS
    300.5）。explain --json 以退出码 0 结束、标准错误为空，标准输出整份按值连同类型比对：d 补到那一步与会话，来源 events，两个计量键为
    300.5 与 0，aborted_hint 为 null。run 目录里的文件清单、events.db 的内容与修改时间都不变（读方不建表、不设 WAL，ADR 0037 决策 7
    「读的一方」末条）。"""
    import os

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root 不受目录权限限制")
    root, run_id = _run_ended_while_running(tmp_path, [_device_explain_job("d")], claimed={"d": _SESSION_ARN})
    _write_events(root, run_id, "d", [_device_opened(), *_ONE_STEP_DONE, _device_closed(300.5)])
    run_dir = root / run_id
    db = compose.events_db_path(root, run_id)
    names = [".runstate.lock", "events.db", "run_meta.json", "run_state.json"]
    assert sorted(p.name for p in run_dir.iterdir()) == names  # 构造的前提：没有 -wal 与 -shm
    before = (db.read_bytes(), db.stat().st_mtime_ns)
    run_dir.chmod(0o555)
    root.chmod(0o555)
    try:
        got = cli_exit(capsys, ["explain", run_id, "--json", "--report-dir", str(root)])
        listed = sorted(p.name for p in run_dir.iterdir())
    finally:
        root.chmod(0o755)
        run_dir.chmod(0o755)
    ended = "执行这个 run 的 gherkai 进程已退出，job 没有结果（已记为已结束）"
    assert (got.code, _typed(json_doc(got.out)), got.err) == (0, _typed({"run_id": run_id, "status": "aborted", "scopes": [
        {"scope_id": "d", "engine": "midscene", "status": "aborted", "error_type": None, "message": ended, "session_id": _SESSION_ARN,
         "report_refs": [], "aborted_hint": None, "has_step_records": False, "recovered_steps": 1,
         "sessions": [{"session_id": _SESSION_ARN, "name": "gherkai-r-d", "origin": "created", "release": "confirmed",
                       "observed_s": 300.5, "provider_minutes": None, "device": {"platform": "android", "model": "Pixel 8"}}],
         "device_observed_s": 300.5, "device_observed_missing": 0, "sessions_source": "events", "console_url": _SESSION_CONSOLE,
         "scenarios": _first_step_recovered_scenarios_json()}]}), "")
    assert listed == names
    assert (db.read_bytes(), db.stat().st_mtime_ns) == before


def _events_db_with_a_non_empty_wal(tmp_path, run_dir) -> None:
    """把设备 job d 的事件写成「库文件加非空的 -wal」放进 run 目录，几个文件都由真实的 SQLite 写成：写方在另一个目录里先写下会话的
    开启与 :12 第 0 步的完成、全部连接关闭（内容都写回库文件）；再开一个以 wal_autocheckpoint=0 写的连接，提交会话的关闭（只在 -wal
    里）。连接开着时把库文件与 -wal 复制进 run 目录（不复制 -shm），之后关闭写方。"""
    import shutil
    import sqlite3

    from gherkai_core.adapters.event_log import SqliteEventLog

    src = tmp_path / "writer" / "events.db"
    log = SqliteEventLog(src)
    lines = [_device_opened(), *_ONE_STEP_DONE]
    for i, d in enumerate(lines, start=1):
        log.append_event("d", i, json.dumps({"scopeId": "d", **d}, ensure_ascii=False), 1000.0 + i)
    held = sqlite3.connect(src)
    try:
        held.execute("PRAGMA wal_autocheckpoint=0")
        with held:
            held.execute("INSERT INTO events VALUES ('d', ?, ?, ?)",
                         (len(lines) + 1, json.dumps({"scopeId": "d", **_device_closed(300.5)}), 1000.0 + len(lines) + 1))
        for suffix in ("", "-wal"):
            shutil.copyfile(src.with_name(f"events.db{suffix}"), run_dir / f"events.db{suffix}")
    finally:
        held.close()


@pytest.mark.parametrize("form", ["json", "text"])
@pytest.mark.parametrize("where", ["copied-into-a-read-only-directory", "on-a-read-only-mount"])
def test_explain_gives_the_read_failure_when_a_non_empty_wal_cannot_be_read_in_a_directory_it_cannot_write(tmp_path, capsys,
                                                                                                         monkeypatch, where,
                                                                                                         form):
    """执行中被结束、没有判定明细的设备 job d，事件库的 -wal 里有还没写回库文件的内容、-shm 不在，run 目录与报告目录都不可写，SQLite 的
    只读打开以 SQLITE_CANTOPEN「unable to open database file」失败：库与非空的 -wal 复制进不可写的目录时真实的 SQLite 就这样失败，没有
    替身；同样的库在只读挂载的映像上时真实的 SQLite 同样这样失败（macOS 上的只读磁盘映像实测），测试里没有常驻的只读挂载，这一次失败
    由替身给出，错误对象照真实的那一个造出（说明、错误码与错误码名）。读方不改用 immutable，explain 按读取失败说明（ADR 0042 决策七
    第 3 条）：explain --json 与文本形态都以退出码 0 结束、标准错误为空，标准输出整份比对，d 的补取提示是前半句（step 的记录、证据与
    会话记录）接读取失败的原因与原错误、再接到设备控制台核对的那一句，d 没有补到 step 与会话；--json 的文档按值连同类型比。run 目录里
    的文件不变。"""
    import os
    import sqlite3

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root 不受目录权限限制")
    root, run_id = _run_ended_while_running(tmp_path, [_device_explain_job("d")], claimed={"d": _SESSION_ARN})
    run_dir = root / run_id
    _events_db_with_a_non_empty_wal(tmp_path, run_dir)
    if where == "on-a-read-only-mount":
        real_connect = sqlite3.connect

        def connect(database, *args, **kwargs):
            if kwargs.get("uri") and str(database).endswith("?mode=ro"):
                error = sqlite3.OperationalError("unable to open database file")
                error.sqlite_errorcode = sqlite3.SQLITE_CANTOPEN
                error.sqlite_errorname = "SQLITE_CANTOPEN"
                raise error
            return real_connect(database, *args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", connect)
    names = [".runstate.lock", "events.db", "events.db-wal", "run_meta.json", "run_state.json"]
    assert sorted(p.name for p in run_dir.iterdir()) == names  # 构造的前提
    assert (run_dir / "events.db-wal").stat().st_size > 0
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in run_dir.iterdir() if p.is_file()}
    run_dir.chmod(0o555)
    root.chmod(0o555)
    try:
        got = cli_exit(capsys, ["explain", run_id, *(["--json"] if form == "json" else []), "--report-dir", str(root)])
    finally:
        root.chmod(0o755)
        run_dir.chmod(0o755)
    ended = "执行这个 run 的 gherkai 进程已退出，job 没有结果（已记为已结束）"
    hint = ("无法从事件流补取本 job 已执行 step 的记录、证据与会话记录：事件流记录读取失败：unable to open database file。"
            "处理好原因之后重新执行 explain；无法据事件流确认这个 job 是否开启过远程访问会话、会话是否已经停止，需要时请在设备控制台核对")
    if form == "json":
        assert (got.code, _typed(json_doc(got.out)), got.err) == (0, _typed({"run_id": run_id, "status": "aborted", "scopes": [
            {"scope_id": "d", "engine": "midscene", "status": "aborted", "error_type": None, "message": ended,
             "session_id": _SESSION_ARN, "report_refs": [], "aborted_hint": hint, "has_step_records": False, "recovered_steps": 0,
             "sessions": [], "device_observed_s": None, "device_observed_missing": None, "sessions_source": None,
             "console_url": _SESSION_CONSOLE, "scenarios": _unrecorded_scenarios_json()}]}), "")
    else:
        assert (got.code, parse_output(got.out), got.err) == (0, [Tree([
            (0, f"run {run_id}  status=aborted"),
            (1, f"scope d  engine=midscene  status=aborted  session={_SESSION_ARN}"),
            (2, f"console_url: {_SESSION_CONSOLE}"),
            (2, "device_observed_s: null  device_observed_missing: null"),
            (2, f"判定：aborted  ({ended})"),
            (2, "诊断细节见 worker 日志"),
            (2, hint),
            *_unrecorded_scenario_nodes(2),
        ])], "")
    assert {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in run_dir.iterdir() if p.is_file()} == before


def _count_local_reads(monkeypatch) -> list:
    """包住本机事件库的装配：每次读取（`records()`）记一笔，返回记录的清单。读的仍是真实的事件库。"""
    reads: list = []
    real_build = m.compose.build_local_event_log

    def build(*args, **kwargs):
        log = real_build(*args, **kwargs)
        if log is not None:
            real_records = log.records

            def records():
                reads.append(1)
                return real_records()

            log.records = records
        return log

    monkeypatch.setattr(m.compose, "build_local_event_log", build)
    return reads


def test_explain_gives_a_desktop_job_ended_while_running_only_its_session_list(tmp_path, capsys, monkeypatch):
    """桌面 job 执行中被结束：会话清单同样取自事件流、来源标为 events，不带两个计量键（与有判定明细的桌面 job 相同）；事件流里没有读到
    会话记录的桌面 job 不带 sessions，也就不带来源键，补取提示只说会话记录这一项、原因只陈述读到了什么，不接设备控制台那一句（浏览器
    会话不在设备控制台）。两个 job 的 step 与会话出自同一次读取：本机事件库只读一次（ADR 0042 决策七）。"""
    root, run_id = _run_ended_while_running(tmp_path, [_explain_job(scope_id="w"), _explain_job(scope_id="x")],
                                            claimed={"w": "bs-1", "x": "bs-2"})
    _write_events(root, run_id, "w", [{"type": "session_opened", "name": "bs-1", "origin": "created", "sessionId": "bs-1"},
                                      *_ONE_STEP_DONE,
                                      {"type": "session_closed", "name": "bs-1", "release": "confirmed", "sessionId": "bs-1"}])
    _write_events(root, run_id, "x", _ONE_STEP_DONE)
    reads = _count_local_reads(monkeypatch)
    by = {sc["scope_id"]: sc for sc in json.loads(_explain(capsys, root, run_id, "--json")[1])["scopes"]}
    assert reads == [1]
    w, x = by["w"], by["x"]
    assert [(s["name"], s["release"]) for s in w["sessions"]] == [("bs-1", "confirmed")] and w["sessions_source"] == "events"
    assert not {"device_observed_s", "device_observed_missing"} & set(w)
    assert not {"sessions", "sessions_source", "device_observed_s", "device_observed_missing"} & set(x)
    assert w["aborted_hint"] is None and x["aborted_hint"] == f"{m.render._ABORTED_SESSIONS_HINT}：{m._NO_SESSION_EVENTS}"
    assert x["recovered_steps"] == 1


_CLOUD_CLAIMED = "2026-09-10T08:06:31+00:00"  # 云端用例里各 job 的认领时刻：起过 worker 的 job 在云端的记录里恒带它
# 云端用例的「现在」（替换 compose.now，不靠真实时钟）：认领之后约一小时，在事件保留期之内
_CLOUD_NOW = datetime(2026, 9, 10, 9, 0, tzinfo=timezone.utc)
_CLOUD_RETENTION_END = datetime.fromisoformat(_CLOUD_CLAIMED) + timedelta(days=7)  # 认领时刻加 events 表的保留期


def _fix_now(monkeypatch, now: datetime = _CLOUD_NOW) -> None:
    monkeypatch.setattr(m.compose, "now", lambda: now)


class _CloudEvents:
    """云端 events 表的替身：按 scope 给出事件行（列表的先后即书写序），像 events 表的 Query 那样只交出所查 scope 的记录。每次建读取
    对象时所查的 scope 清单记在 `asked` 里，每次读取（`records()`）所查的 scope 清单记在 `reads` 里：用例据前者核对哪些 job 进了读取的
    清单，据后者核对一次查看只读一次事件（ADR 0042 决策七：step 与会话出自同一次读取），建一次而读两次同样照得出。"""

    def __init__(self, monkeypatch, lines_by_scope: dict):
        self.asked: list = []
        self.reads: list = []
        self.lines = lines_by_scope
        monkeypatch.setattr(m.compose, "build_cloud_event_log", self._build)

    def _build(self, **kw):
        from gherkai_core.project import EventRecord
        from gherkai_core.wire import event_from_line

        scopes = list(kw["scope_ids"])
        self.asked.append(scopes)
        recs = [EventRecord(scope_id=sid, kind="event", seq=i, emit_ts=float(i),
                            event=event_from_line(json.dumps({"scopeId": sid, **ln})))
                for sid in scopes for i, ln in enumerate(self.lines.get(sid, []), start=1)]
        reads = self.reads

        class _Log:
            def records(self):
                reads.append(scopes)
                return list(recs)

        return _Log()


def _cloud_ended_device_job(monkeypatch, *, now=_CLOUD_NOW):
    """云端 run 里一个被后端到期结束的设备 job d（带认领时刻、没有点名明细），查看时刻为 now。返回 (说明, 运行态, 存储替身)。"""
    from gherkai_core.model import RunState

    device = _device_explain_job("d")
    message = RUN_ENDINGS["settle-past-deadline"].aborted_message
    state = RunState(run_id="r", status=Status.ABORTED, ended_at="t9", jobs={
        "d": JobState("d", Status.ABORTED, session_id=_SESSION_ARN, claimed_at=_CLOUD_CLAIMED, message=message)})
    stores = _explain_cloud_stores(None, state, definitions=(device,))  # 运行态没有点名明细，判定存储不会被读
    stub_backend_data_versions(monkeypatch)
    monkeypatch.setattr(m.compose, "build_cloud_stores", lambda **kw: stores)
    _fix_now(monkeypatch, now)
    return message, state, stores


def _explain_cloud_scopes(capsys, *flags) -> dict:
    rc = m.main(["explain", "r", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--json", *flags])
    assert rc == 0
    return {sc["scope_id"]: sc for sc in json.loads(capsys.readouterr().out)["scopes"]}


def test_explain_cloud_takes_the_sessions_of_a_job_ended_while_running_from_the_events_table(monkeypatch, capsys):
    """云端与本机同一种处理，差别只在读事件的方式：被后端到期结束的设备 job 的会话取自 events 表（与补取 step 同一次查询），关闭事件给出
    占用秒数；只有开启事件计为缺计量并追加释放提示；读到了这个 job 的事件而没有会话事件时两个计量键为 null 并带原因（保留期之内同样
    不声称完整）；读 events 表被拒时两个计量键为 null、原因点名 events 表、退出码仍为 0。补取视图不写回记录：explain 没有发出任何写，
    运行态不变。"""
    import copy

    from gherkai_core.project import DEVICE_RELEASE_FAILED_HINT

    message, state, stores = _cloud_ended_device_job(monkeypatch)
    pristine = copy.deepcopy(state)

    events = _CloudEvents(monkeypatch, {"d": [_device_opened(), *_ONE_STEP_DONE, _device_closed(300.5)]})
    d = _explain_cloud_scopes(capsys)["d"]
    assert events.asked == events.reads == [["d"]]  # 建一次、读一次：step 与会话出自同一次读取
    assert (d["device_observed_s"], d["device_observed_missing"], d["sessions_source"], d["message"]) == (300.5, 0, "events", message)
    assert d["recovered_steps"] == 1 and d["aborted_hint"] is None
    _CloudEvents(monkeypatch, {"d": [_device_opened(), *_ONE_STEP_DONE]})
    d = _explain_cloud_scopes(capsys)["d"]
    assert (d["device_observed_s"], d["device_observed_missing"]) == (0.0, 1) and DEVICE_RELEASE_FAILED_HINT in d["message"]
    _CloudEvents(monkeypatch, {"d": _ONE_STEP_DONE})
    d = _explain_cloud_scopes(capsys)["d"]
    assert (d["device_observed_s"], d["device_observed_missing"], d["sessions"], d["sessions_source"]) == (None, None, [], None)
    assert d["aborted_hint"] == f"{m.render._ABORTED_SESSIONS_HINT}：{m._NO_SESSION_EVENTS}；{m._DEVICE_SESSIONS_UNCONFIRMED}"
    assert d["recovered_steps"] == 1

    class _Denied(Exception):
        pass

    monkeypatch.setattr(m.compose, "build_cloud_event_log", lambda **kw: (_ for _ in ()).throw(_Denied("AccessDeniedException")))
    monkeypatch.setattr(m.compose, "is_botocore_error", lambda e: isinstance(e, _Denied))
    d = _explain_cloud_scopes(capsys)["d"]
    assert (d["device_observed_s"], d["device_observed_missing"], d["sessions"], d["sessions_source"]) == (
        None, None, [], None)
    assert d["aborted_hint"].startswith(m.render._ABORTED_NO_SESSIONS_HINT + "：") and "vfy-events" in d["aborted_hint"]
    assert stores[0].writes == [] and state == pristine


def test_explain_cloud_takes_the_sessions_of_a_job_the_backend_recorded_as_error_while_running(monkeypatch, capsys):
    """云端后端读到不能执行的提交记录而把 run 记为 error 时，执行中的 job 记 error、保留认领时刻、没有判定明细：它同样是执行中被
    结束的 job，会话与计量取自事件流（判据是没有明细且带认领时刻，与状态是 aborted 还是 error 无关，ADR 0042 决策七）。"""
    from gherkai_core.model import RunState

    device = _device_explain_job("d")
    state = RunState(run_id="r", status=Status.ERROR, ended_at="t9", jobs={
        "d": JobState("d", Status.ERROR, session_id=_SESSION_ARN, claimed_at=_CLOUD_CLAIMED, message="提交记录不能执行")})
    stub_backend_data_versions(monkeypatch)
    monkeypatch.setattr(m.compose, "build_cloud_stores", lambda **kw: _explain_cloud_stores(None, state, definitions=(device,)))
    _fix_now(monkeypatch)
    events = _CloudEvents(monkeypatch, {"d": [_device_opened(), *_ONE_STEP_DONE, _device_closed(300.5)]})
    d = _explain_cloud_scopes(capsys)["d"]
    assert events.reads == [["d"]]
    assert (d["status"], d["sessions_source"], d["device_observed_s"], d["device_observed_missing"]) == ("error", "events", 300.5, 0)
    assert d["recovered_steps"] == 1 and d["aborted_hint"] is None


def _cloud_run_with_two_aborted_device_jobs(monkeypatch, *, claimed: dict):
    """云端 run 里两个被中止的设备 job：d 执行中被结束（没有点名明细），v 有判定明细（明细里没有 step 记录、有一条已关闭的会话，所以
    explain 为补 step 要读事件流）。claimed 按 scope_id 给运行态里的认领时刻（None 即不带）。两者在 events 表里都有会话与一条 step 的
    事件，v 的会话秒数故意与明细里的不同。返回 (运行态, v 的明细, 存储替身, events 表替身)。"""
    from gherkai_core.model import JobResult, RunState, SessionRecord

    d_job, v_job = _device_explain_job("d"), _device_explain_job("v")
    v_detail = JobResult(job=v_job, status=Status.ABORTED, session_id="arn:n-v", message="收到中断信号",
                         sessions=[SessionRecord(session_id="arn:n-v", name="n-v", origin="created", release="confirmed",
                                                 observed_s=120.0)],
                         device_observed_s=120.0, device_observed_missing=0)
    state = RunState(run_id="r", status=Status.ABORTED, ended_at="t9", jobs={
        "d": JobState("d", Status.ABORTED, session_id=_SESSION_ARN, claimed_at=claimed["d"], message=_ENDED_NO_RESULT),
        "v": JobState("v", Status.ABORTED, session_id="arn:n-v", claimed_at=claimed["v"], result_id=_CLOUD_RESULT_ID)})
    stores = _explain_cloud_stores(v_detail, state, definitions=(d_job,))
    stub_backend_data_versions(monkeypatch)
    monkeypatch.setattr(m.compose, "build_cloud_stores", lambda **kw: stores)
    events = _CloudEvents(monkeypatch, {
        "d": [_device_opened(), *_ONE_STEP_DONE, _device_closed(300.5)],
        "v": [{"type": "session_opened", "name": "n-v", "origin": "created", "sessionId": "arn:n-v"}, *_ONE_STEP_DONE,
              {"type": "session_closed", "name": "n-v", "release": "confirmed", "sessionId": "arn:n-v", "observedS": 999.0}]})
    return state, v_detail, stores, events


def test_explain_cloud_recovers_both_kinds_of_job_within_the_event_retention(monkeypatch, capsys):
    """还在事件保留期之内（现在早于认领时刻加 7 天，这里早一秒）：两类要补取的 job 在同一次读取里补取。没有判定明细的 d 的 step、会话与
    计量都取自事件流；有判定明细的 v 只补 step，会话与计量仍取自明细、来源为 verdict，不换用事件流里的会话。补取视图不写回记录：两个
    job 都补到了 step，explain 没有发出任何写，运行态与 v 的明细都不变。"""
    import copy

    both = {"d": _CLOUD_CLAIMED, "v": _CLOUD_CLAIMED}
    state, v_detail, stores, events = _cloud_run_with_two_aborted_device_jobs(monkeypatch, claimed=both)
    pristine_state, pristine_detail = copy.deepcopy(state), copy.deepcopy(v_detail)
    _fix_now(monkeypatch, _CLOUD_RETENTION_END - timedelta(seconds=1))
    by = _explain_cloud_scopes(capsys)
    d, v = by["d"], by["v"]
    assert events.asked == events.reads == [["d", "v"]]  # 两个 job 在同一次读取里
    assert (d["recovered_steps"], d["sessions_source"], d["device_observed_s"], d["aborted_hint"]) == (1, "events", 300.5, None)
    assert (v["recovered_steps"], v["sessions_source"], v["device_observed_s"], v["aborted_hint"]) == (1, "verdict", 120.0, None)
    assert [(s["name"], s["observed_s"]) for s in v["sessions"]] == [("n-v", 120.0)]
    assert stores[0].writes == [] and state == pristine_state and v_detail == pristine_detail


@pytest.mark.parametrize("v_lines", [[], _ONE_STEP_DONE], ids=["none-for-the-job", "no-session-events"])
def test_explain_cloud_keeps_the_verdict_metering_of_a_device_job_whose_events_hold_no_session_record(monkeypatch, capsys,
                                                                                                     v_lines):
    """云端与本机同一种处理：有判定明细的设备 job v 在 events 表里没有读到它的事件、或读到的事件里没有会话事件时，会话与两个计量键照旧
    取自明细、来源为 verdict，补取提示不接到设备控制台核对的那一句；同一次读取里没有判定明细的 d 照常从事件流取会话。"""
    both = {"d": _CLOUD_CLAIMED, "v": _CLOUD_CLAIMED}
    _cloud_run_with_two_aborted_device_jobs(monkeypatch, claimed=both)
    events = _CloudEvents(monkeypatch, {"d": [_device_opened(), *_ONE_STEP_DONE, _device_closed(300.5)], "v": v_lines})
    _fix_now(monkeypatch)  # 在事件保留期之内
    by = _explain_cloud_scopes(capsys)
    d, v = by["d"], by["v"]
    assert events.reads == [["d", "v"]]
    assert (d["sessions_source"], d["device_observed_s"], d["aborted_hint"]) == ("events", 300.5, None)
    assert (v["sessions_source"], v["device_observed_s"], v["device_observed_missing"]) == ("verdict", 120.0, 0)
    assert [(s["name"], s["observed_s"]) for s in v["sessions"]] == [("n-v", 120.0)]
    if v_lines:
        assert (v["recovered_steps"], v["aborted_hint"]) == (1, None)
    else:
        assert v["aborted_hint"] == f"{m.render._ABORTED_PARTIAL_HINT}：{m._NO_EVENTS_FOR_SCOPE}"


def test_explain_cloud_does_not_recover_a_job_past_the_event_retention(monkeypatch, capsys):
    """现在不早于认领时刻加 7 天：events 表里这个 job 最早的事件可能已过期，读到的可能只剩一部分，explain 不从事件流补取它，判断在读事件
    之前，两类 job 都按这一条、给同一句原因。没有判定明细的 d：step 显示为无记录，会话清单为空，两个计量键与来源为 null；有判定明细的 v：
    step 不补，会话与计量照判定明细给出、来源为 verdict。补取提示的前半句按来源给（d 连同会话记录，v 不带）。两个 job 都过了保留期时不读
    事件；只有一个过了时，读取的清单里只有另一个。补取视图不写回记录：explain 没有发出任何写，运行态与明细都不变。"""
    import copy

    both = {"d": _CLOUD_CLAIMED, "v": _CLOUD_CLAIMED}
    state, v_detail, stores, events = _cloud_run_with_two_aborted_device_jobs(monkeypatch, claimed=both)
    pristine_state, pristine_detail = copy.deepcopy(state), copy.deepcopy(v_detail)
    _fix_now(monkeypatch, _CLOUD_RETENTION_END)
    by = _explain_cloud_scopes(capsys)
    d, v = by["d"], by["v"]
    assert events.asked == events.reads == []  # 要补取的 job 全都过了保留期：不读事件
    reason = "这个 job 开始执行已超过 7 天，云端 events 表的记录只保留 7 天、按写入时刻逐条过期，可能已不完整"
    assert d["aborted_hint"] == f"{m.render._ABORTED_NO_SESSIONS_HINT}：{reason}"
    assert v["aborted_hint"] == f"{m.render._ABORTED_PARTIAL_HINT}：{reason}"
    assert (d["recovered_steps"], d["sessions"], d["device_observed_s"], d["device_observed_missing"], d["sessions_source"]) == (
        0, [], None, None, None)
    assert all(st["record_missing"] for sc in d["scenarios"] for st in sc["steps"])
    assert (v["recovered_steps"], v["sessions_source"], v["device_observed_s"], v["device_observed_missing"]) == (0, "verdict", 120.0, 0)
    assert all(st["record_missing"] for sc in v["scenarios"] for st in sc["steps"])
    assert [(s["name"], s["observed_s"]) for s in v["sessions"]] == [("n-v", 120.0)]
    rc = m.main(["explain", "r", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1"])
    out = capsys.readouterr().out
    assert rc == 0 and out.count(reason) == 2 and "device_observed_s: null  device_observed_missing: null" in out
    assert stores[0].writes == [] and state == pristine_state and v_detail == pristine_detail

    # 只有 d 过了保留期（认领于 8 天之前），v 认领于一小时之前：读取的清单里只有 v，v 照常补取
    now = _CLOUD_RETENTION_END + timedelta(days=1)
    _state, _v, _stores, events = _cloud_run_with_two_aborted_device_jobs(
        monkeypatch, claimed={"d": _CLOUD_CLAIMED, "v": (now - timedelta(hours=1)).isoformat()})
    _fix_now(monkeypatch, now)
    by = _explain_cloud_scopes(capsys)
    assert events.asked == events.reads == [["v"]]
    assert by["d"]["aborted_hint"] == f"{m.render._ABORTED_NO_SESSIONS_HINT}：{reason}" and by["d"]["sessions_source"] is None
    assert (by["v"]["recovered_steps"], by["v"]["aborted_hint"], by["v"]["sessions_source"]) == (1, None, "verdict")


@pytest.mark.parametrize("claimed", [
    pytest.param({"d": "not-a-time", "v": None}, id="unreadable-and-missing"),
    pytest.param({"d": "2026-09-10T08:06:31", "v": "yesterday"}, id="without-a-time-zone-and-unreadable"),
])
def test_explain_cloud_treats_an_unreadable_claim_time_as_unknown(monkeypatch, capsys, claimed):
    """认领时刻缺失或读不出（不是带时区的 ISO 时刻）：无法确认这个 job 的事件是否已开始过期，按未知处理，不从事件流补取（不进读取的清单），
    原因写明开始执行的时刻读不出；不按没过保留期处理、不按读到的给数。云端起过 worker 的 job 恒带认领时刻，读不出只出自记录被改动。
    没有判定明细的设备 job d 无从确认会话是否已停止，原因之后接到设备控制台核对的一句；有明细的 v 不接。"""
    _state, _v, _stores, events = _cloud_run_with_two_aborted_device_jobs(monkeypatch, claimed=claimed)
    _fix_now(monkeypatch)
    by = _explain_cloud_scopes(capsys)
    d, v = by["d"], by["v"]
    assert events.asked == events.reads == []
    reason = m._CLAIM_UNREADABLE
    assert d["aborted_hint"] == f"{m.render._ABORTED_NO_SESSIONS_HINT}：{reason}；{m._DEVICE_SESSIONS_UNCONFIRMED}"
    assert "claimed_at" in reason and v["aborted_hint"] == f"{m.render._ABORTED_PARTIAL_HINT}：{reason}"
    assert (d["device_observed_s"], d["device_observed_missing"], d["sessions_source"]) == (None, None, None)
    assert (v["device_observed_s"], v["sessions_source"], v["recovered_steps"]) == (120.0, "verdict", 0)


class _RawEntry:
    """`_EventsClient` 里一条按原始形态给出的条目：除分区键与 seq 之外的属性原样交出（造条目形态不合的情形）。"""

    def __init__(self, **attrs) -> None:
        self.attrs = attrs


class _EventsClient:
    """云端 events 表的低层 DynamoDB client 替身，经 `compose._make_ddb_client` 交给真实的 `DdbEventLog`：`query` 按
    ExpressionAttributeValues 里的分区键（`run_id#scope_id`，原始形态）分流，只交出所查 scope 的条目，形态与 worker 写的相同（seq、
    body、expires_at 三项，都带类型标记）。列表的先后即书写序：字符串原样作为 body，字典补上 scopeId 之后写成一行，`_RawEntry` 的属性
    原样交出。`failing` 里的 scope 被查到时抛出给定的异常。所查的分区键依次记在 `queried` 里。"""

    def __init__(self, monkeypatch, lines_by_scope: dict, *, failing: "dict | None" = None):
        self.lines = lines_by_scope
        self.failing = failing or {}
        self.queried: list = []
        monkeypatch.setattr(m.compose, "_make_ddb_client", lambda **kw: self)

    def query(self, **kwargs):
        from gherkai_core.adapters.event_log.ddb import EVENTS_TTL_S

        pk = kwargs["ExpressionAttributeValues"][":pk"]["S"]
        self.queried.append(pk)
        scope_id = pk.split("#", 1)[1]
        if scope_id in self.failing:
            raise self.failing[scope_id]
        items = []
        for i, ln in enumerate(self.lines.get(scope_id, []), start=1):
            key = {"pk": {"S": pk}, "seq": {"N": str(i)}}
            if isinstance(ln, _RawEntry):
                items.append({**key, **ln.attrs})
                continue
            body = ln if isinstance(ln, str) else json.dumps({"scopeId": scope_id, **ln})
            items.append({**key, "body": {"S": body}, "expires_at": {"N": str(EVENTS_TTL_S + i)}})
        return {"Items": items}


@pytest.mark.parametrize("failure", ["unreachable", "defect"])
def test_explain_cloud_read_failure_gives_every_job_of_the_read_the_same_reason(monkeypatch, capsys, failure):
    """读事件是这次查看里的一次读取（ADR 0042 决策七「explain 的用法」）：events 表逐个 scope 查询，先查的 d 读全了，后查的 v 失败
    （连接断开，或读取时意外出错——产品自身的缺陷，这里注入一个与协议无关的异常），这次要补取的各 job 都按补取失败给同一句原因，d 读全
    的那部分不保留；前半句仍按会话的来源给，没有判定明细的设备 job d 在原因之后另接到设备控制台核对的一句。读不到表时原因句带上
    重新执行 explain；意外出错时不带（重新执行仍是同一结果）。经真实的
    `DdbEventLog`：查询中途失败即整次读取失败是它的行为，读取对象的替身照不出它。worker 写的不合协议的条目不在此列，见下一个用例。"""
    from botocore.exceptions import EndpointConnectionError

    real_build = compose.build_cloud_event_log
    both = {"d": _CLOUD_CLAIMED, "v": _CLOUD_CLAIMED}
    _state, _v, _stores, _events = _cloud_run_with_two_aborted_device_jobs(monkeypatch, claimed=both)
    monkeypatch.setattr(m.compose, "build_cloud_event_log", real_build)  # 换回真实的装配，低层 client 由 `_EventsClient` 替身
    _fix_now(monkeypatch)
    d_lines = [_device_opened(), *_ONE_STEP_DONE, _device_closed(300.5)]
    error = (EndpointConnectionError(endpoint_url="https://dynamodb.us-east-1.amazonaws.com") if failure == "unreachable"
             else RuntimeError("读端自身的缺陷"))
    client = _EventsClient(monkeypatch, {"d": d_lines, "v": _ONE_STEP_DONE}, failing={"v": error})
    by = _explain_cloud_scopes(capsys)
    d, v = by["d"], by["v"]
    assert client.queried == ["r#d", "r#v"]  # d 的分区先读全，失败出在 v
    reason = v["aborted_hint"].split("：", 1)[1]
    assert d["aborted_hint"] == f"{m.render._ABORTED_NO_SESSIONS_HINT}：{reason}；{m._DEVICE_SESSIONS_UNCONFIRMED}"
    assert v["aborted_hint"] == f"{m.render._ABORTED_PARTIAL_HINT}：{reason}"
    assert "vfy-events" in reason
    if failure == "unreachable":
        assert "不可达或缺读权限" in reason and reason.endswith("重新执行 explain")
        # 先排除读取失败的原因、再重新执行：原错误之后的那一段恰是这一句
        assert reason.rsplit("。", 1)[1] == "排除网络、凭证与权限问题之后重新执行 explain"
    else:
        assert reason == "云端 events 表 vfy-events 里的事件流记录在补取时意外出错：读端自身的缺陷"
    assert (d["sessions_source"], d["device_observed_s"], d["device_observed_missing"], d["recovered_steps"]) == (
        None, None, None, 0)
    assert (v["sessions_source"], v["device_observed_s"], v["recovered_steps"]) == ("verdict", 120.0, 0)


@pytest.mark.parametrize("bad", ["event-line", "entry-shape"])
def test_explain_cloud_entry_that_breaks_the_protocol_truncates_only_that_job(monkeypatch, capsys, bad):
    """events 表里一条 worker 写的不合协议的条目（事件行是协议里没有的事件类型，或条目形态不合：body 是二进制）：读端在这个 scope 的
    那一条截断（ADR 0034 机制二「事件流截断」小节「读端怎样截断」条），读取不再失败。没有判定明细的 d 补取那一条之前的 step 与会话，
    不按补取失败给原因，说明之后追加截断的事实与核对提示（ADR 0042 决策四「数据来源」段），默认的文本入口显示同一句；同一次读取里的 v
    照常补 step。改期望的原因：读端原先遇到这一条即整次读取失败，各 job 都按补取失败给同一句原因。"""
    from gherkai_core.errors import EventProtocolViolation
    from gherkai_core.wire import event_from_line

    real_build = compose.build_cloud_event_log
    both = {"d": _CLOUD_CLAIMED, "v": _CLOUD_CLAIMED}
    _cloud_run_with_two_aborted_device_jobs(monkeypatch, claimed=both)
    monkeypatch.setattr(m.compose, "build_cloud_event_log", real_build)
    _fix_now(monkeypatch)
    if bad == "event-line":
        entry = {"type": "brand_new_event"}
        with pytest.raises(EventProtocolViolation) as violation:
            event_from_line(json.dumps({"scopeId": "d", **entry}))
        reason = f"worker 异常：{violation.value}"
    else:
        entry = _RawEntry(body={"B": b"\x00\xff"}, expires_at={"N": "1"})
        reason = "worker 异常：事件条目的 body 属性须为字符串，实际类型为 B"
    after = {"type": "step_done", "scenarioId": "features/login.feature:12", "stepIndex": 1, "status": "passed"}
    client = _EventsClient(monkeypatch, {"d": [_device_opened(), *_ONE_STEP_DONE, _device_closed(300.5), entry, after],
                                         "v": _ONE_STEP_DONE})
    by = _explain_cloud_scopes(capsys)
    d, v = by["d"], by["v"]
    assert client.queried == ["r#d", "r#v"]
    assert (d["sessions_source"], d["device_observed_s"], d["recovered_steps"], d["aborted_hint"]) == ("events", 300.5, 1, None)
    assert d["message"] == f"{_ENDED_NO_RESULT}；事件流被截断：{reason}；{TRUNCATION_CHECK_HINT}"
    assert (d["status"], d["error_type"]) == ("aborted", None)  # 不改判、不改归因
    assert (v["sessions_source"], v["recovered_steps"], v["aborted_hint"]) == ("verdict", 1, None)
    rc = m.main(["explain", "r", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1"])
    out = capsys.readouterr().out
    assert rc == 0 and f"事件流被截断：{reason}" in out


def test_explain_scenario_candidates_include_jobs_listed_on_their_definition_skeleton(tmp_path, capsys):
    """`--scenario` 的匹配与一条都没匹配上时列出的候选，范围都是本命令列出的已结束 job，含没有判定明细、按 job 定义列出的 job（由结束写
    结束的 b）：它的 scenario 照样可以选中，候选里也列出它。"""
    from gherkai_core.model import Job, RunMeta, RunState, Scenario, Step

    root = tmp_path / "reports"
    run_id = "20260910T080630Z-9fa263"
    a = _explain_job(scope_id="a")
    b = Job(scope_id="b", scope_name="b", engine="novaact", timeout_s=300.0,
            scenarios=(Scenario(id="features/b.feature:3", name="只在 b 里", steps=(Step(0, "Given", "x"),)),))
    run_store, result_store, _rp, _mk = compose.build_local_stores(report_dir=str(root), lock_holder=compose.process_lock_holder())
    run_store.create_run(RunMeta(run_id=run_id, created_at="2026-09-10T08:06:30Z", jobs=(a, b), deadline_at="2026-01-01T01:00:00+00:00",
                                 worker_protocol_version=WORKER_PROTOCOL_VERSION),
                         RunState(run_id=run_id, status=Status.PENDING, started_at="t0",
                                  jobs={"a": JobState("a", Status.PENDING), "b": JobState("b", Status.PENDING)}))
    rid = _save_detail(result_store, run_id, JobResult(job=a, status=Status.ERROR, error_type="engine_error", message="m"))
    assert run_store.commit_job_states(run_id, [JobState("a", Status.ERROR, result_id=rid)], ended_at="t9") == CommitOutcome.OPEN
    assert run_store.end_run(run_id, RUN_ENDINGS["fail-fast"], ended_at="t9") is True

    rc, out, _err = _explain(capsys, root, run_id, "--scenario", "只在 b")
    assert rc == 0 and "scope b  engine=novaact  status=skipped" in out and "scope a" not in out
    rc, out, err = _explain(capsys, root, run_id, "--scenario", "不存在的标题")
    assert (rc, out) == (2, "") and "可以匹配的是已结束的 job 里的这些 scenario（id  标题  步数）" in err
    assert "features/b.feature:3  只在 b 里  1 step" in err and "features/login.feature:20  锁定账户提示  2 step" in err


def test_explain_named_scope_still_running_while_the_run_is_running_says_not_landed(tmp_path, capsys):
    """后台推进的 run 仍为 running、a 已被认领、仍在执行，还没有判定明细（明细在它得出结果的那一轮、写下终态之前才存下）：点名 a 给
    「判定明细尚未落地」的提示、退出码 0，`--json` 的 scopes 为空，与不点名时的说法相同；不按运行态给出 a 的状态，也不报「未找到
    scope」。"""
    from gherkai_core.model import RunMeta, RunState

    root = tmp_path / "reports"
    run_id = "20260910T080630Z-9fa263"
    a, b = _explain_job(scope_id="a"), _explain_job(scope_id="b")
    run_store, _result_store, _rp, _mk = compose.build_local_stores(report_dir=str(root), lock_holder=compose.process_lock_holder())
    run_store.create_run(RunMeta(run_id=run_id, created_at="2026-09-10T08:06:30Z", jobs=(a, b),
                                 deadline_at="2026-09-10T09:06:30+00:00", worker_protocol_version=WORKER_PROTOCOL_VERSION),
                         RunState(run_id=run_id, status=Status.PENDING, started_at="t0",
                                  jobs={"a": JobState("a", Status.PENDING), "b": JobState("b", Status.PENDING)}))
    assert run_store.try_claim_job(run_id, "a", claimed_at="2026-09-10T08:06:31+00:00") is True
    assert run_store.try_claim_job(run_id, "b", claimed_at="2026-09-10T08:06:31+00:00") is True
    state = run_store.load_run_state(run_id)
    assert state.status == Status.RUNNING and state.jobs["a"].status == Status.RUNNING  # 构造的前提

    rc, out, err = _explain(capsys, root, run_id, "a")
    assert rc == 0 and out == "" and "判定明细尚未落地" in err and "scope a" not in err
    rc, out, err = _explain(capsys, root, run_id, "a", "--json")
    assert rc == 0 and err == ""
    doc = json.loads(out)
    assert doc["run_id"] == run_id and doc["status"] == "running" and doc["scopes"] == []
    rc, out, err = _explain(capsys, root, run_id)
    assert rc == 0 and out == "" and "判定明细尚未落地" in err
    rc, _out, err = _explain(capsys, root, run_id, "c")  # 这个 run 里没有的 scope：一份明细都没有时同样以退出码 2 结束
    assert rc == 2 and "未找到 scope：c" in err


def test_explain_named_scope_still_running_after_another_job_landed_says_not_landed(tmp_path, capsys):
    """run 仍为 running，b 已得出结果（先存明细、再由终态写记下），a 仍在执行：点名 a 给「判定明细尚未落地」的提示、退出码 0，
    `--json` 的 scopes 为空，不因 b 已有明细而报「未找到 scope」；不点名时照常给出 b 的明细；点名这个 run 里没有的 scope 以退出码 2
    结束。"""
    from gherkai_core.model import RunMeta, RunState

    root = tmp_path / "reports"
    run_id = "20260910T080630Z-9fa264"
    a, b = _explain_job(scope_id="a"), _explain_job(scope_id="b")
    run_store, result_store, _rp, _mk = compose.build_local_stores(report_dir=str(root), lock_holder=compose.process_lock_holder())
    run_store.create_run(RunMeta(run_id=run_id, created_at="2026-09-10T08:06:30Z", jobs=(a, b),
                                 deadline_at="2026-09-10T09:06:30+00:00", worker_protocol_version=WORKER_PROTOCOL_VERSION),
                         RunState(run_id=run_id, status=Status.PENDING, started_at="t0",
                                  jobs={"a": JobState("a", Status.PENDING), "b": JobState("b", Status.PENDING)}))
    assert run_store.try_claim_job(run_id, "a", claimed_at="2026-09-10T08:06:31+00:00") is True
    assert run_store.try_claim_job(run_id, "b", claimed_at="2026-09-10T08:06:31+00:00") is True
    rid = _save_detail(result_store, run_id, JobResult(job=b, status=Status.PASSED))
    assert run_store.commit_job_states(run_id, [JobState("b", Status.PASSED, result_id=rid)], ended_at="t5") == CommitOutcome.OPEN
    state = run_store.load_run_state(run_id)
    assert (state.status, state.jobs["a"].status, state.jobs["b"].status) == (  # 构造的前提
        Status.RUNNING, Status.RUNNING, Status.PASSED)

    rc, out, err = _explain(capsys, root, run_id, "a")
    assert rc == 0 and out == "" and "判定明细尚未落地" in err and "未找到 scope" not in err
    rc, out, err = _explain(capsys, root, run_id, "a", "--json")
    assert rc == 0 and err == ""
    doc = json.loads(out)
    assert doc["run_id"] == run_id and doc["status"] == "running" and doc["scopes"] == []
    rc, out, err = _explain(capsys, root, run_id)
    assert rc == 0 and "run 仍在运行，以下为已完成部分" in err and "scope b" in out and "scope a" not in out
    rc, _out, err = _explain(capsys, root, run_id, "c")
    assert rc == 2 and "未找到 scope：c（这个 run 的 scope：a、b）" in err


def test_explain_detached_run_without_job_files_exits_0_with_one_hint(tmp_path, capsys):
    """detached run 还没有 job 得出结果时零判定明细（明细在每个 job 得出结果时才存下）→ 退出码 0 + 一行提示；--json 不打提示、
    stdout 仍只有一个文档（机读侧靠顶层 status 自明）。"""
    from gherkai_core.model import Status as S
    root, run_id = _explain_run(tmp_path, with_results=False, run_status=S.RUNNING)
    rc, out, err = _explain(capsys, root, run_id)
    # 建议命令要能原样运行成功：本机后端必带 --report-dir（默认 reports/ 与本用例的 tmp 根不同，不带即查不到）
    assert rc == 0 and out == "" and "判定明细尚未落地" in err
    assert f"gherkai status {run_id} --backend local --report-dir {root} --wait" in err
    rc, out, err = _explain(capsys, root, run_id, "--json")
    assert rc == 0 and err == ""
    doc = json.loads(out)
    assert doc["status"] == "running" and doc["scopes"] == []


def _explain_two_job_run(tmp_path, run_id: str, scopes=("a", "b")):
    """建一个 run，运行定义按 scopes 的次序列出 job，每个 job 都已认领、在执行；返回 (报告目录, run store, 判定存储, scope_id → Job)。"""
    from gherkai_core.model import RunMeta, RunState

    root = tmp_path / "reports"
    jobs = {sid: _explain_job(scope_id=sid) for sid in scopes}
    run_store, result_store, _rp, _mk = compose.build_local_stores(report_dir=str(root), lock_holder=compose.process_lock_holder())
    run_store.create_run(RunMeta(run_id=run_id, created_at="2026-09-10T08:06:30Z", jobs=tuple(jobs.values()),
                                 deadline_at="2026-09-10T09:06:30+00:00", worker_protocol_version=WORKER_PROTOCOL_VERSION),
                         RunState(run_id=run_id, status=Status.PENDING, started_at="t0",
                                  jobs={sid: JobState(sid, Status.PENDING) for sid in scopes}))
    for sid in scopes:
        assert run_store.try_claim_job(run_id, sid, claimed_at="2026-09-10T08:06:31+00:00") is True
    return root, run_store, result_store, jobs


def test_explain_does_not_show_a_detail_saved_before_its_terminal_write(tmp_path, capsys):
    """判定明细先于终态存下。a 的明细已存下而它的终态还没有写下（运行态里它仍在执行、没有点名），b 已结束并点名了它的那一份：
    explain 先看运行态，不点名 scope 时只给出 b，不把 a 存下的那一份当作已完成的部分展示；点名 a 时按「判定明细尚未落地」提示、
    退出码 0，`--json` 的 scopes 为空、status 是运行态里的 running。"""
    run_id = "20260910T080630Z-9fa265"
    root, run_store, result_store, jobs = _explain_two_job_run(tmp_path, run_id)
    _save_detail(result_store, run_id, JobResult(job=jobs["a"], status=Status.FAILED, error_type="engine_error",
                                                 message="还没有被采用的结果"))
    rid = _save_detail(result_store, run_id, JobResult(job=jobs["b"], status=Status.PASSED))
    assert run_store.commit_job_states(run_id, [JobState("b", Status.PASSED, result_id=rid)], ended_at="t5") == CommitOutcome.OPEN

    rc, out, err = _explain(capsys, root, run_id)
    assert rc == 0 and "以下为已完成部分" in err and "scope b" in out and "scope a" not in out
    assert "还没有被采用的结果" not in out
    rc, out, err = _explain(capsys, root, run_id, "--json")
    assert rc == 0 and err == "" and [sc["scope_id"] for sc in json.loads(out)["scopes"]] == ["b"]
    rc, out, err = _explain(capsys, root, run_id, "a")
    assert rc == 0 and out == "" and "判定明细尚未落地" in err and "已完成部分" not in err
    rc, out, err = _explain(capsys, root, run_id, "a", "--json")
    doc = json.loads(out)
    assert rc == 0 and err == "" and doc["status"] == "running" and doc["scopes"] == []


def test_explain_does_not_show_a_detail_left_by_a_job_the_ending_write_ended(tmp_path, capsys):
    """a 的明细已存下、终态还没有写下时，run 被处置的结束写结束：a 在运行态里记 aborted、不点名，b 先前点名的那一份原样保留。存储里
    a 那份没被点名的明细在两种调用下都不出现：a 以 job 定义为骨架、状态与说明取运行态；它认领过（执行过 worker），从事件流补取，这个
    run 没有事件库时 aborted_hint 写明原因，文本指去看 worker 日志。"""
    from gherkai_core.run_status import RUN_ENDINGS

    ending = RUN_ENDINGS["settle-advancer-exited"]
    run_id = "20260910T080630Z-9fa266"
    root, run_store, result_store, jobs = _explain_two_job_run(tmp_path, run_id)
    rid = _save_detail(result_store, run_id, JobResult(job=jobs["b"], status=Status.PASSED))
    assert run_store.commit_job_states(run_id, [JobState("b", Status.PASSED, result_id=rid)], ended_at="t5") == CommitOutcome.OPEN
    _save_detail(result_store, run_id, JobResult(job=jobs["a"], status=Status.FAILED, error_type="engine_error",
                                                 message="没被采用的结果"))
    assert run_store.end_run(run_id, ending, ended_at="t9") is True
    state = run_store.load_run_state(run_id)
    assert (state.jobs["a"].status, state.jobs["a"].result_id, state.jobs["b"].result_id) == (  # 构造的前提
        Status.ABORTED, None, rid)

    rc, out, _err = _explain(capsys, root, run_id)
    assert rc == 0 and "scope a  engine=novaact  status=aborted" in out and "scope b" in out and "没被采用的结果" not in out
    assert f"判定：aborted  ({ending.aborted_message})" in out and "诊断细节见 worker 日志" in out
    rc, out, _err = _explain(capsys, root, run_id, "--json")
    assert rc == 0 and [sc["scope_id"] for sc in json.loads(out)["scopes"]] == ["a", "b"]
    got = cli_exit(capsys, ["explain", run_id, "a", "--json", "--report-dir", str(root)])
    assert (got.code, json.loads(got.out), got.err) == (0, {"run_id": run_id, "status": "aborted", "scopes": [
        {"scope_id": "a", "engine": "novaact", "status": "aborted", "error_type": None,
         "message": "执行这个 run 的 gherkai 进程已退出，job 没有结果（已记为已结束）", "session_id": None, "report_refs": [],
         "aborted_hint": "无法从事件流补取本 job 已执行 step 的记录、证据与会话记录：本机没有这个 run 的事件流记录（run 目录里没有 events.db）",
         "has_step_records": False, "recovered_steps": 0, "scenarios": _unrecorded_scenarios_json()}]}, "")


def test_explain_reads_the_named_detail_when_a_job_has_several(tmp_path, capsys):
    """同一个 job 存过两份明细（两个推进方各存一份）：运行态点名的是写成终态那一方存下的一份，后到的一方存下的那一份没被点名。两种
    调用读的都是被点名的那一份。"""
    run_id = "20260910T080630Z-9fa267"
    root, run_store, result_store, jobs = _explain_two_job_run(tmp_path, run_id, scopes=("a",))
    named = _save_detail(result_store, run_id, JobResult(job=jobs["a"], status=Status.FAILED, error_type="engine_error",
                                                         message="写成终态那一方的结果"))
    assert run_store.commit_job_states(run_id, [JobState("a", Status.FAILED, result_id=named)],
                                       ended_at="t9") == CommitOutcome.ENDED_RUN
    _save_detail(result_store, run_id, JobResult(job=jobs["a"], status=Status.PASSED))  # 后到的一方：终态已写下，它的这一份不被点名
    assert len(_detail_files(root / run_id)) == 2  # 构造的前提：存放处里有两份
    for flags in ((), ("a",)):
        rc, out, _err = _explain(capsys, root, run_id, *flags, "--json")
        [sc] = json.loads(out)["scopes"]
        assert rc == 0 and (sc["scope_id"], sc["status"], sc["message"]) == ("a", "failed", "写成终态那一方的结果")


def test_explain_lists_named_jobs_and_scope_candidates_by_scope_id(tmp_path, capsys):
    """不点名 scope 时按 scope_id 的次序列出点名了明细的 job，「未找到 scope」的候选同样按 scope_id 排序、取自运行态：两个后端是同一
    种次序，不随运行定义或存放处的次序变化（这里运行定义的次序是 b、a）。"""
    run_id = "20260910T080630Z-9fa268"
    root, run_store, result_store, jobs = _explain_two_job_run(tmp_path, run_id, scopes=("b", "a"))
    finals = [JobState(sid, Status.PASSED, result_id=_save_detail(result_store, run_id, JobResult(job=jobs[sid], status=Status.PASSED)))
              for sid in ("b", "a")]
    assert run_store.commit_job_states(run_id, finals, ended_at="t9") == CommitOutcome.ENDED_RUN
    rc, out, _err = _explain(capsys, root, run_id, "--json")
    assert rc == 0 and [sc["scope_id"] for sc in json.loads(out)["scopes"]] == ["a", "b"]
    rc, out, _err = _explain(capsys, root, run_id)
    assert rc == 0 and out.index("scope a") < out.index("scope b")
    rc, _out, err = _explain(capsys, root, run_id, "c")
    assert rc == 2 and "未找到 scope：c（这个 run 的 scope：a、b）" in err


def test_explain_exits_2_when_the_named_detail_cannot_be_read(tmp_path, capsys):
    """运行态点名的那一份读不到（存放处里那个文件被删掉）：按记录残缺处理，点名与不点名 scope、人读与 `--json` 都以退出码 2 结束，
    标准输出为空，标准错误恰是说明哪个 job 的明细读不到、怎么办的那一句，不当作没有明细给出状态与说明；没受影响的 job 照常可读：
    explain <id> b 以退出码 0 结束、标准错误为空，标准输出是只含 b 的整棵树。运行态被改成指向别的 job 的那一份时同样以退出码 2 结束，
    标准错误恰是说那一份属于 job b 的那一句，不把别的 job 的明细附上。"""
    run_id = "20260910T080630Z-9fa269"
    root, run_store, result_store, jobs = _explain_two_job_run(tmp_path, run_id)
    ra, rb = (_save_detail(result_store, run_id, JobResult(job=jobs[sid], status=Status.PASSED)) for sid in ("a", "b"))
    assert run_store.commit_job_states(run_id, [JobState("a", Status.PASSED, result_id=ra),
                                                JobState("b", Status.PASSED, result_id=rb)], ended_at="t9") == CommitOutcome.ENDED_RUN
    (root / run_id / "jobs" / f"{ra}.json").unlink()
    missing = (f"run {run_id} 中 job a 的判定明细读不到（标识 {ra}）：运行记录指向的那一份不在判定明细的存放处，可能已被删除。"
               "这个 job 的状态仍可用 status 查看；要看它的判定明细，需要重新执行。\n")
    for flags in ((), ("a",), ("--json",), ("a", "--json")):
        assert cli_exit(capsys, ["explain", run_id, *flags, "--report-dir", str(root)]) == Exit(2, "", missing), flags
    got = cli_exit(capsys, ["explain", run_id, "b", "--report-dir", str(root)])
    assert (got.code, parse_output(got.out), got.err) == (0, [Tree([
        (0, f"run {run_id}  status=passed"),
        (1, "scope b  engine=novaact  status=passed"),
        (2, "判定：passed"),
        (2, "诊断细节见 worker 日志"),
        *_unrecorded_scenario_nodes(2),
    ])], "")

    path = root / run_id / "run_state.json"
    st = json.loads(path.read_text(encoding="utf-8"))
    for j in st["jobs"]:
        if j["scope_id"] == "a":
            j["result_id"] = rb  # 绕过写入口改动运行态：a 指向 b 的那一份
    path.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    assert cli_exit(capsys, ["explain", run_id, "a", "--json", "--report-dir", str(root)]) == Exit(2, "", (
        f"run {run_id} 中 job a 的判定明细读不到（标识 {rb}）：运行记录指向的那一份属于 job b，不是这个 job 的，运行记录或判定明细"
        "可能被改动过。这个 job 的状态仍可用 status 查看；要看它的判定明细，需要重新执行。\n"))


def _detail_unreadable_line(run_id: str, scope_id: str) -> str:
    """explain 读到解析不了的判定明细时的那一句，两个后端相同。"""
    return (f"run {run_id} 中 job {scope_id} 的判定明细读不出：内容不完整或形态不对。"
            "这个 job 的状态仍可用 status 查看；要看它的判定明细，需要重新执行。")


def _tamper_scenario_status(d):
    d["scenarios"][0]["status"] = "aborted"  # aborted 只在 job 级与 run 级出现，不是判定明细里 scenario 的取值


def _tamper_step_status(d):
    d["scenarios"][0]["steps"][0]["status"] = "pending"


def _tamper_drop_scenarios(d):
    del d["scenarios"]  # 判定轴上的键：缺键不读成空


def _tamper_session_origin(d):
    d["sessions"] = [{"session_id": "s-1", "name": "browser", "origin": "elsewhere", "release": None}]


def _tamper_job_engine(d):
    d["job"]["engine"] = "selenium"  # 明细里嵌的 job 定义同样按运行定义的读法核


# 判定明细读得到而解析不了的几种写法（ADR 0037 决策 7「读的一方」：判定轴上的键缺席、封闭集合外的取值都按违约处理）
_DETAIL_TAMPERS = [_tamper_scenario_status, _tamper_step_status, _tamper_drop_scenarios, _tamper_session_origin, _tamper_job_engine]


def _failed_detail(job) -> "JobResult":
    from gherkai_core.model import ScenarioResult, StepResult

    return JobResult(job=job, status=Status.FAILED, scenarios=[ScenarioResult(
        scenario_id=job.scenarios[0].id, status=Status.FAILED, steps=[StepResult(index=0, status=Status.FAILED)])])


def _first_step_failed_scenarios_json() -> list[dict]:
    """`_failed_detail(_explain_job(...))` 在 explain --json 里的 scenarios：:12 判 failed，它的第 0 步是明细里的那一条 failed 记录、
    没有证据引用，其余 step 都没有记录。"""
    scenarios = _unrecorded_scenarios_json()
    scenarios[0]["status"] = "failed"
    scenarios[0]["steps"][0].update(status="failed", record_missing=False, record_source="verdict")
    return scenarios


@pytest.mark.parametrize("tamper", [*_DETAIL_TAMPERS, "not-json", "not-utf-8", *NON_STANDARD_DETAIL],
                         ids=lambda t: t if isinstance(t, str) else t.__name__.removeprefix("_tamper_"))
def test_explain_exits_2_with_one_sentence_when_the_named_detail_cannot_be_parsed(tmp_path, capsys, tamper):
    """被点名的那一份读得到而解析不了（被改坏、不合约定、或按标准 JSON 读不成）：点名与不点名 scope、人读与 `--json` 都以退出码 2 结束，
    stderr 只有点名这个 job 的一句，stdout 为空、不打回溯（ADR 0041 决策七「不合约定的记录」①）；没受影响的 job 照常可读。"""
    run_id = "20260910T080630Z-9fa26b"
    root, run_store, result_store, jobs = _explain_two_job_run(tmp_path, run_id)
    ra, rb = (_save_detail(result_store, run_id, _failed_detail(jobs[sid])) for sid in ("a", "b"))
    assert run_store.commit_job_states(run_id, [JobState("a", Status.FAILED, result_id=ra),
                                                JobState("b", Status.FAILED, result_id=rb)], ended_at="t9") == CommitOutcome.ENDED_RUN
    path = root / run_id / "jobs" / f"{ra}.json"
    if tamper == "not-json":
        path.write_text("{", encoding="utf-8")
    elif tamper == "not-utf-8":
        path.write_bytes(b"\xff\xfe")
    elif tamper in NON_STANDARD_DETAIL:
        path.write_text(NON_STANDARD_DETAIL[tamper](path.read_text(encoding="utf-8").rstrip()), encoding="utf-8")
    else:
        d = json.loads(path.read_text(encoding="utf-8"))
        tamper(d)
        path.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    for flags in ((), ("a",), ("--json",), ("a", "--json")):
        assert cli_exit(capsys, ["explain", run_id, *flags, "--report-dir", str(root)]) == Exit(
            2, "", _detail_unreadable_line(run_id, "a") + "\n"), flags
    # 没受影响的 b 照常可读：两种形态都以退出码 0 结束、标准错误为空，标准输出是只含 b 的整份结果，取自 b 的那一份明细；--json 的
    # 文档按值连同类型比
    got = cli_exit(capsys, ["explain", run_id, "b", "--json", "--report-dir", str(root)])
    assert (got.code, _typed(json_doc(got.out)), got.err) == (0, _typed({"run_id": run_id, "status": "failed", "scopes": [
        {"scope_id": "b", "engine": "novaact", "status": "failed", "error_type": None, "message": None, "session_id": None,
         "report_refs": [], "aborted_hint": None, "has_step_records": True, "recovered_steps": 0,
         "scenarios": _first_step_failed_scenarios_json()}]}), "")
    got = cli_exit(capsys, ["explain", run_id, "b", "--report-dir", str(root)])
    assert (got.code, parse_output(got.out), got.err) == (0, [Tree([
        (0, f"run {run_id}  status=failed"),
        (1, "scope b  engine=novaact  status=failed"),
        (2, "scenario features/login.feature:12  密码错误时不放行  failed"),
        (3, 'step 0  Given "https://app.example.com/login"  failed'),
        (4, "无 AI 证据"),
        *_unrecorded_scenario_nodes(2)[2:],
    ])], "")


def _unreadable_file(request, path: Path) -> None:
    """把这个文件的权限改成谁都读不了，用例结束时改回。root 不受文件权限限制，那时跳过。"""
    import os

    if os.geteuid() == 0:
        pytest.skip("root 不受文件权限限制")
    path.chmod(0)
    request.addfinalizer(lambda: path.chmod(0o644))


def _local_read_failure(run_id: str, root: Path, path: Path) -> str:
    """本机读这个 run 的记录本身失败时的那一句（与本机 status 同一句），原错误是对 `path` 的拒绝访问。"""
    import errno
    import os

    return (f"读取 run {run_id} 的记录失败：[Errno {errno.EACCES}] {os.strerror(errno.EACCES)}: '{path}'。"
            f"请检查报告目录 {root.resolve()} 的读权限后重新执行。")


def test_explain_exits_2_with_one_sentence_when_reading_the_named_detail_itself_fails(tmp_path, capsys, request):
    """被点名的那一份明细读取本身失败（文件没有读权限）：与读这个 run 的别的记录失败同一句、以退出码 2 结束，stdout 为空、不打回溯，
    人读与 `--json`、点名与不点名 scope 都一样（ADR 0042 决策四「数据来源」段）；不读那一份的命令照常：explain <id> b 以退出码 0
    结束、标准错误为空，标准输出是只含 b 的整棵树。"""
    run_id = "20260910T080630Z-9fa26a"
    root, run_store, result_store, jobs = _explain_two_job_run(tmp_path, run_id)
    ra, rb = (_save_detail(result_store, run_id, JobResult(job=jobs[sid], status=Status.PASSED)) for sid in ("a", "b"))
    assert run_store.commit_job_states(run_id, [JobState("a", Status.PASSED, result_id=ra),
                                                JobState("b", Status.PASSED, result_id=rb)], ended_at="t9") == CommitOutcome.ENDED_RUN
    detail = root.resolve() / run_id / "jobs" / f"{ra}.json"
    _unreadable_file(request, detail)
    for flags in ((), ("a",), ("--json",), ("a", "--json")):
        assert cli_exit(capsys, ["explain", run_id, *flags, "--report-dir", str(root)]) == Exit(
            2, "", _local_read_failure(run_id, root, detail) + "\n"), flags
    got = cli_exit(capsys, ["explain", run_id, "b", "--report-dir", str(root)])
    assert (got.code, parse_output(got.out), got.err) == (0, [Tree([
        (0, f"run {run_id}  status=passed"),
        (1, "scope b  engine=novaact  status=passed"),
        (2, "判定：passed"),
        (2, "诊断细节见 worker 日志"),
        *_unrecorded_scenario_nodes(2),
    ])], "")


def test_explain_exits_2_with_one_sentence_when_reading_the_submission_record_itself_fails(tmp_path, capsys, request,
                                                                                          monkeypatch):
    """提交记录读取本身失败：读头时就读不了（run_meta.json 没有读权限），与读头之后、读整份运行定义时才读不了（在两次读之间改掉权限），
    都与本机 status 的读取失败同一句、以退出码 2 结束，stdout 为空、不打回溯（ADR 0042 决策四「退出码」）。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore

    root, run_id = _explain_run(tmp_path)
    meta_path = root.resolve() / run_id / "run_meta.json"
    failed = Exit(2, "", _local_read_failure(run_id, root, meta_path) + "\n")
    _unreadable_file(request, meta_path)
    for flags in ((), ("--json",)):
        assert cli_exit(capsys, ["explain", run_id, *flags, "--report-dir", str(root)]) == failed, flags
    assert cli_exit(capsys, ["status", run_id, "--report-dir", str(root)]) == failed  # 与 status 同一句

    meta_path.chmod(0o644)
    real_peek = LocalRunStore.peek_definition_header

    def peek_then_lock(self, rid):
        header = real_peek(self, rid)
        meta_path.chmod(0)  # 读完头之后、读整份运行定义之前
        return header

    monkeypatch.setattr(LocalRunStore, "peek_definition_header", peek_then_lock)
    assert cli_exit(capsys, ["explain", run_id, "--json", "--report-dir", str(root)]) == failed


def test_explain_exits_2_when_the_submission_record_has_a_readable_header_but_malformed_jobs(tmp_path, capsys):
    """提交记录的头读得出、记录格式与本机相同，而 job 定义的形态不对（scenarios 为 null）：以退出码 2 结束、stdout 为空，说明是提交记录
    不完整或形态不对，不说成提交记录不存在（ADR 0042 决策四「数据来源」段）。"""
    root, run_id = _explain_run(tmp_path)
    meta_path = root / run_id / "run_meta.json"
    d = json.loads(meta_path.read_text(encoding="utf-8"))
    d["jobs"][0]["scenarios"] = None
    meta_path.write_text(json.dumps(d), encoding="utf-8")
    for flags in ((), ("--json",)):
        assert cli_exit(capsys, ["explain", run_id, *flags, "--report-dir", str(root)]) == Exit(
            2, "", f"run {run_id} 的提交记录不完整或形态不对，本命令不能显示它。\n"), flags


def test_explain_takes_the_status_of_a_job_with_a_detail_from_the_run_state(tmp_path, capsys):
    """有判定明细的 job，explain 里的状态取运行态，scenario、step、归因与说明仍取明细（ADR 0042 决策四「数据来源」段；状态的权威是运行态，
    ADR 0030 决定三）。这里绕过写入口让明细里的状态与运行态不同，看两种形态各取哪一个。"""
    root, run_id = _explain_run(tmp_path)
    jobs_dir = root / run_id / "jobs"
    [detail_path] = jobs_dir.iterdir()
    detail = json.loads(detail_path.read_text(encoding="utf-8"))
    assert detail["status"] == "failed"
    detail["status"] = "passed"
    detail_path.write_text(json.dumps(detail, ensure_ascii=False), encoding="utf-8")
    rc, out, _err = _explain(capsys, root, run_id, "--json")
    sc = json.loads(out)["scopes"][0]
    assert rc == 0 and sc["status"] == "failed"  # 运行态里的
    assert sc["scenarios"][0]["steps"][2]["message"] == "AI 断言未过多数票（0/1）：页面显示「登录成功」"  # 明细里的
    rc, out, _err = _explain(capsys, root, run_id)
    assert rc == 0 and "scope features/login.feature:6  engine=novaact  status=failed  session=01a0deadbeef" in out


def test_explain_job_without_step_records_gets_a_job_block(tmp_path, capsys):
    """零 step 记录的 job（worker 没起来/起来就被掐）：单独一段 job 判定块（判定 + 归因 + 产物 + 去看 worker 日志），
    骨架仍逐 step 打「无记录」。"""
    root, run_id = _explain_run(tmp_path, job_only=True)
    rc, out, _ = _explain(capsys, root, run_id)
    assert rc == 0
    assert "判定：aborted  (timeout: job 墙钟预算用尽被停)" in out
    assert "诊断细节见 worker 日志" in out
    assert "report（summary）: file:///tmp/summary.json" in out
    # 两条 scenario 各自也没有判定记录（scenario_done 没到）→ 2 条 scenario 行 + 4+2 条 step 行
    assert out.count("无记录（未执行或未上报）") == 8
    assert "scenario features/login.feature:20  锁定账户提示  无记录（未执行或未上报）" in out
    # 被中止且有无记录 step → 要从事件流补取；这个 run 目录里没有 events.db → 提示写明读不到的原因（ADR 0042 决策七）。有判定明细的
    # job：会话取自明细，前半句只说 step 的记录与证据
    got = cli_exit(capsys, ["explain", run_id, "--json", "--report-dir", str(root)])
    assert (got.code, json.loads(got.out), got.err) == (0, {"run_id": run_id, "status": "aborted", "scopes": [
        {"scope_id": "features/login.feature:6", "engine": "novaact", "status": "aborted", "error_type": "timeout",
         "message": "job 墙钟预算用尽被停", "session_id": "01a0deadbeef",
         "report_refs": [{"kind": "summary", "ref": "file:///tmp/summary.json", "label": "summary"}],
         "aborted_hint": "无法从事件流补取本 job 已执行 step 的记录与证据：本机没有这个 run 的事件流记录（run 目录里没有 events.db）",
         "has_step_records": False, "recovered_steps": 0, "scenarios": _unrecorded_scenarios_json()}]}, "")


_CLOUD_RESULT_ID = "0123456789abcdef"  # 假云端运行态里点名的标识


def _explain_cloud_stores(jr, state, *, meta_error: Exception | None = None, definitions=(),
                          recorded_protocol: int = WORKER_PROTOCOL_VERSION):
    """假的云端两 store（explain 只读 RunStore/ResultStore）：验接线与读路径，不连真 AWS。判定存储与真端口一样只有按标识取的读法、
    没有列举入口；jr 存在运行态里这个 job 点名的标识下，别的标识下没有明细。运行定义按运行态里的 job 搭（jr 的那个用它自己的 job 定义，
    `definitions` 里给出的用给出的，其余用 `_explain_job`），记下的 worker 协议版本是 `recorded_protocol`；`meta_error` 给出时读整份
    运行定义即抛它（如取 jobs 对象失败）。各次读记在
    `reads` 里。上面没有定义的入口都按写处理（建 run、认领、执行中与终态的写、结束写、存明细）：只记进两个 store 共用的 `writes`、不执行，
    供用例核对 explain 一次也没有写。"""
    from gherkai_core.model import DefinitionHeader, RunMeta

    named = state.jobs[jr.scope_id].result_id if jr is not None else None
    given = {j.scope_id: j for j in definitions}
    jobs = tuple(jr.job if jr is not None and sid == jr.scope_id else given.get(sid) or _explain_job(scope_id=sid)
                 for sid in state.jobs)
    meta = RunMeta(run_id=state.run_id, created_at="2026-09-10T08:06:30Z", jobs=jobs, deadline_at="2026-01-01T01:00:00+00:00",
                   worker_protocol_version=recorded_protocol)
    writes: list = []

    class _Recording:
        def __getattr__(self, name):
            if name.startswith("_"):
                raise AttributeError(name)
            return lambda *a, **kw: writes.append((name, a, kw))

    _Recording.writes = writes  # 两个 store 共用的这一份

    class _RunStore(_Recording):
        reads: list[str] = []

        def peek_definition_header(self, run_id):
            self.reads.append("header")
            return DefinitionHeader(RUN_RECORD_FORMAT_VERSION, None, None)  # 按 run 比记录格式版本先于运行态读（ADR 0037 决策 7）：本格式、放行

        def load_run_meta(self, run_id):
            self.reads.append("definition")
            if meta_error is not None:
                raise meta_error
            return meta

        def load_run_state(self, run_id):
            self.reads.append("state")
            return state

    class _ResultStore(_Recording):
        def load_job_result(self, run_id, result_id):
            return jr if named is not None and result_id == named else None

    return _RunStore(), _ResultStore(), object()


def _events_db_with_unfinished_scenario(root, run_id, scope_id: str, evidence_uri: str):
    """给 _explain_run 搭的 run 写一份事件流：scenario :12 执行到第三步被中止（两条 step_done、第三步只有 step_started），:20 零事件。"""
    from gherkai_core.adapters.event_log import SqliteEventLog
    log = SqliteEventLog(compose.events_db_path(root, run_id))
    lines = [
        {"type": "scope_started", "scopeId": scope_id, "sessionId": "01a0deadbeef"},
        {"type": "scenario_started", "scenarioId": "features/login.feature:12"},
        {"type": "step_started", "scenarioId": "features/login.feature:12", "stepIndex": 0},
        {"type": "step_done", "scenarioId": "features/login.feature:12", "stepIndex": 0, "status": "passed"},
        {"type": "step_started", "scenarioId": "features/login.feature:12", "stepIndex": 1},
        {"type": "step_done", "scenarioId": "features/login.feature:12", "stepIndex": 1, "status": "failed",
         "votes": {"yes": 0, "total": 1}, "errorType": "assertion_failed", "message": "AI 断言未过多数票（0/1）：页面显示「已登录」",
         "reportRefs": [{"kind": "evidence", "ref": evidence_uri, "label": "evidence"}]},
        {"type": "step_started", "scenarioId": "features/login.feature:12", "stepIndex": 2},
    ]
    for i, d in enumerate(lines, start=1):
        log.append_event(scope_id, i, json.dumps(d, ensure_ascii=False), 1000.0 + i)
    return log


def test_explain_recovers_unfinished_steps_from_the_event_stream(tmp_path, capsys):
    """被中止 job 的 step 记录从事件流补取（ADR 0042 决策七）：没有 scenario_done 的 scenario 标 unfinished、其已执行完的 step 带
    record_source=events 与证据，被中止时正在执行的第三步与没到的第四步仍无记录；aborted_hint 为 null；文本标「记录取自事件流」。"""
    root, run_id = _explain_run(tmp_path, job_only=True)
    ev_uri = f"file://{(root / run_id / 'evidence' / 'evidence.json').resolve()}"  # worker 的写法：file:// 接原样的路径
    _events_db_with_unfinished_scenario(root, run_id, "features/login.feature:6", ev_uri)
    rc, out, err = _explain(capsys, root, run_id, "--json")
    assert rc == 0 and err == ""
    sc = json.loads(out)["scopes"][0]
    assert sc["aborted_hint"] is None and sc["has_step_records"] is False  # 判定明细里仍然零记录，这是 job 的事实
    s12, s20 = sc["scenarios"]
    assert s12["status"] is None and s12["unfinished"] is True
    assert [st["record_source"] for st in s12["steps"]] == ["events", "events", None, None]
    assert [st["record_missing"] for st in s12["steps"]] == [False, False, True, True]
    assert s12["steps"][0]["status"] == "passed" and s12["steps"][1]["status"] == "failed"
    assert s12["steps"][1]["votes"] == {"yes": 0, "total": 1} and s12["steps"][1]["message"].startswith("AI 断言未过")
    assert s12["steps"][1]["evidence"]["schema_version"] == 1 and s12["steps"][1]["evidence_missing"] is None
    assert s12["steps"][0]["duration_ms"] == 1000.0  # step_started 到 step_done 的到达时刻差
    assert s20["status"] is None and s20["unfinished"] is False and all(st["record_missing"] for st in s20["steps"])
    rc, out, _ = _explain(capsys, root, run_id)
    assert "scenario features/login.feature:12  密码错误时不放行  未完成" in out
    assert "step 1  When 输入用户名「alice」与密码「wrong」  failed  votes 0/1" in out and "（记录取自事件流）" in out
    assert out.count("（记录取自事件流）") == 2
    assert m.render._ABORTED_PARTIAL_HINT not in out and m.render._ABORTED_NO_SESSIONS_HINT not in out
    assert "scenario features/login.feature:20  锁定账户提示  无记录（未执行或未上报）" in out


def test_explain_recovers_a_scenario_whose_scenario_done_never_reached_the_verdict(tmp_path, capsys):
    """事件流里有 scenario_done、判定明细却没有这条 scenario（同步 run 在归约前退出）：也补取，scenario 的 status 取事件流里的判定、
    unfinished 为 false，其 step 的 record_source 仍是 events。"""
    from gherkai_core.adapters.event_log import SqliteEventLog
    root, run_id = _explain_run(tmp_path, job_only=True)
    log = SqliteEventLog(compose.events_db_path(root, run_id))
    lines = [
        {"type": "scope_started", "scopeId": "features/login.feature:6"},
        {"type": "scenario_started", "scenarioId": "features/login.feature:20"},
        {"type": "step_done", "scenarioId": "features/login.feature:20", "stepIndex": 0, "status": "passed"},
        {"type": "step_done", "scenarioId": "features/login.feature:20", "stepIndex": 1, "status": "passed"},
        {"type": "scenario_done", "scenarioId": "features/login.feature:20", "status": "passed"},
    ]
    for i, d in enumerate(lines, start=1):
        log.append_event("features/login.feature:6", i, json.dumps(d), 10.0 + i)
    sc = json.loads(_explain(capsys, root, run_id, "--json")[1])["scopes"][0]
    s20 = sc["scenarios"][1]
    assert s20["status"] == "passed" and s20["unfinished"] is False
    assert [st["record_source"] for st in s20["steps"]] == ["events", "events"] and sc["aborted_hint"] is None
    rc, out, _ = _explain(capsys, root, run_id)
    assert "scenario features/login.feature:20  锁定账户提示  passed" in out and out.count("（记录取自事件流）") == 2


@pytest.mark.parametrize("fs_error, told", [
    (None, "file is not a database"),
    (PermissionError(13, "Permission denied", "events.db-wal"), "[Errno 13] Permission denied: 'events.db-wal'"),
], ids=["sqlite-error", "file-system-error"])
def test_explain_unreadable_event_db_degrades_to_the_hint(tmp_path, capsys, monkeypatch, fs_error, told):
    """events.db 是一个内容为「not a sqlite file at all」的文件（SQLite 报 file is not a database），或读方得到文件系统的错误（替身换掉
    读方的读取、抛 PermissionError）：有判定明细、零 step 记录的 job 要补取而读不出。explain --json 以退出码 0 结束、标准错误为空，标准
    输出整份比对：只在这个 job 的 aborted_hint 里写明读取失败与原错误，前半句只说 step 的记录与证据（会话取自明细），原错误之后先说处理
    好原因、再说重新执行 explain（照 ADR 0042 决策七第 3 条手写）；每个 step 都没有记录。文档按值连同类型比。"""
    from gherkai_core.adapters.event_log import SqliteEventReader

    root, run_id = _explain_run(tmp_path, job_only=True)
    compose.events_db_path(root, run_id).write_bytes(b"not a sqlite file at all")
    if fs_error is not None:
        def records_failing_on_the_file_system(self):
            raise fs_error

        monkeypatch.setattr(SqliteEventReader, "records", records_failing_on_the_file_system)
    got = cli_exit(capsys, ["explain", run_id, "--json", "--report-dir", str(root)])
    assert (got.code, _typed(json_doc(got.out)), got.err) == (0, _typed({"run_id": run_id, "status": "aborted", "scopes": [
        {"scope_id": "features/login.feature:6", "engine": "novaact", "status": "aborted", "error_type": "timeout",
         "message": "job 墙钟预算用尽被停", "session_id": "01a0deadbeef",
         "report_refs": [{"kind": "summary", "ref": "file:///tmp/summary.json", "label": "summary"}],
         "aborted_hint": f"无法从事件流补取本 job 已执行 step 的记录与证据：事件流记录读取失败：{told}。处理好原因之后重新执行 explain",
         "has_step_records": False, "recovered_steps": 0, "scenarios": _unrecorded_scenarios_json()}]}), "")


def test_explain_local_event_line_that_breaks_the_protocol_truncates_only_that_job(tmp_path, capsys):
    """本机事件库里有一条按当前的协议核对读不回的记录（这里是协议里没有的事件类型；库被改动过，或写库与读库的发行版本对核对的收紧
    不同时才会出现）：读端在这个 scope 的那一条处截断（ADR 0034 机制二「事件流截断」小节「读端怎样截断」条），读整个事件库不再失败。
    别的 job 照常从事件流取会话与计量；被截断的 job 只补取那一条之前的记录，不按补取失败给原因，说明之后追加截断的事实与核对提示
    （ADR 0042 决策四「数据来源」段）。explain --json 以退出码 0 结束、标准错误为空，标准输出整份比对：d 补到 :12 的第 0 步与会话
    （来源 events，计量 95.0），说明不带截断；w 读到违约那一条之前的四条事件，补到同一个 step，没有会话事件，补取提示只说读到了什么，
    状态与归因不改，说明之后接截断的原因与核对提示。改期望的原因：读端原先遇到这一条即整库读取失败，各 job 都给同一句解析失败的原因，
    推进时同一份库每一轮也随之失败。"""
    from gherkai_core.adapters.event_log import SqliteEventLog

    root, run_id = _run_ended_while_running(tmp_path, [_device_explain_job("d"), _explain_job(scope_id="w")],
                                            claimed={"d": _SESSION_ARN, "w": "bs-1"})
    _write_events(root, run_id, "d", [_device_opened(), *_ONE_STEP_DONE, _device_closed(95.0)])
    _write_events(root, run_id, "w", _ONE_STEP_DONE)
    log = SqliteEventLog(compose.events_db_path(root, run_id))
    log.append_event("w", len(_ONE_STEP_DONE) + 1, json.dumps({"type": "brand_new_event", "scopeId": "w"}), 2000.0)
    got = cli_exit(capsys, ["explain", run_id, "--json", "--report-dir", str(root)])
    ended = "执行这个 run 的 gherkai 进程已退出，job 没有结果（已记为已结束）"
    assert (got.code, json.loads(got.out), got.err) == (0, {"run_id": run_id, "status": "aborted", "scopes": [
        {"scope_id": "d", "engine": "midscene", "status": "aborted", "error_type": None, "message": ended, "session_id": _SESSION_ARN,
         "report_refs": [], "aborted_hint": None, "has_step_records": False, "recovered_steps": 1,
         "sessions": [{"session_id": _SESSION_ARN, "name": "gherkai-r-d", "origin": "created", "release": "confirmed",
                       "observed_s": 95.0, "provider_minutes": None, "device": {"platform": "android", "model": "Pixel 8"}}],
         "device_observed_s": 95.0, "device_observed_missing": 0, "sessions_source": "events", "console_url": _SESSION_CONSOLE,
         "scenarios": _first_step_recovered_scenarios_json()},
        {"scope_id": "w", "engine": "novaact", "status": "aborted", "error_type": None,
         "message": (f"{ended}；事件流被截断：worker 异常：事件的 type 取值未知，收到 \"brand_new_event\"；"
                     "事件记录在这里中断，之后开过的远程会话可能没有记全，需要时请到控制台核对"),
         "session_id": "bs-1", "report_refs": [],
         "aborted_hint": "无法从事件流补取本 job 的会话记录：读到的这个 job 的事件里没有会话记录",
         "has_step_records": False, "recovered_steps": 1, "scenarios": _first_step_recovered_scenarios_json()}]}, "")


def test_explain_appends_the_truncation_even_when_no_event_of_the_job_was_read(tmp_path, capsys):
    """事件流第一条就截断、普通事件与会话事件都是零条（ADR 0042 决策四「数据来源」段要守的样例）：截断这一事实不随「没有读到这个
    job 的事件」那一出口丢掉，说明之后照样追加截断的事实与核对提示；aborted_hint 仍按没有读到事件给原因（前半句连同 step 与会话记录
    一并说明），状态与归因不改。两种来源各一个 job：d 是前台记录器的形态（坏行不进库，退出记录带「事件流截断」一项），w 是库里留着
    一条按当前的核对读不回的行（读端交出截断记录）。默认的文本入口经判定行显示同一句说明。"""
    from gherkai_core.adapters.event_log import SqliteEventLog
    from gherkai_core.errors import EventLineUnparseable, EventProtocolViolation
    from gherkai_core.project import TRUNCATION_CHECK_HINT

    root, run_id = _run_ended_while_running(tmp_path, [_device_explain_job("d"), _explain_job(scope_id="w")],
                                            claimed={"d": _SESSION_ARN, "w": "bs-1"})
    log = SqliteEventLog(compose.events_db_path(root, run_id))
    d_reason = str(EventLineUnparseable("d", EventProtocolViolation("事件行不是 JSON")))
    log.record_exit("d", 0)
    log.record_truncation("d", d_reason)
    log.append_event("w", 1, "{not json", 1001.0)
    [w_reason] = [r.reason for r in log.records() if r.kind == "truncated"]
    assert w_reason.startswith("worker 异常：")
    rc, out, _err = _explain(capsys, root, run_id, "--json")
    by = {sc["scope_id"]: sc for sc in json.loads(out)["scopes"]}
    assert rc == 0
    d, w = by["d"], by["w"]
    d_message = f"{_ENDED_NO_RESULT}；事件流被截断：{d_reason}；{TRUNCATION_CHECK_HINT}"
    w_message = f"{_ENDED_NO_RESULT}；事件流被截断：{w_reason}；{TRUNCATION_CHECK_HINT}"
    assert (d["status"], d["error_type"], d["message"]) == ("aborted", None, d_message)
    assert (w["status"], w["error_type"], w["message"]) == ("aborted", None, w_message)
    assert d["aborted_hint"] == (f"{m.render._ABORTED_NO_SESSIONS_HINT}：{m._NO_EVENTS_FOR_SCOPE}；"
                                 f"{m._DEVICE_SESSIONS_UNCONFIRMED}")
    assert w["aborted_hint"] == f"{m.render._ABORTED_NO_SESSIONS_HINT}：{m._NO_EVENTS_FOR_SCOPE}"
    assert (d["sessions_source"], d["device_observed_s"], d["device_observed_missing"], d["recovered_steps"]) == (
        None, None, None, 0)
    rc, out, _err = _explain(capsys, root, run_id)
    part_d, part_w = out.split("scope w ")
    assert rc == 0 and f"判定：aborted  ({d_message})" in part_d and f"判定：aborted  ({w_message})" in part_w


@pytest.mark.timeout(60)
def test_explain_appends_the_truncation_recorded_by_the_foreground_recorder_of_a_real_worker(tmp_path, capsys):
    """经真实组件：认领之后，前台的事件记录器包着真实的子进程 worker（第一行就不是 JSON、之后紧跟一条合法事件，然后等停止请求），
    读到坏行时截断的异常经记录器交出，写下「事件流截断」一项；停下 worker 之后写下退出信息。随后 run 像处置那样被结束，这个 job 没有
    判定明细。explain 从真实的事件库读到零条普通事件与这一项，说明之后追加截断的原因与核对提示，原因句只说没有读到它的事件。"""
    import os
    import sys

    from gherkai_core.adapters.event_log import SqliteEventLog
    from gherkai_core.adapters.event_log.recording import EventRecordingEngine
    from gherkai_core.adapters.subprocess_engine import SubprocessEngine
    from gherkai_core.errors import EventLineUnparseable
    from gherkai_core.project import TRUNCATION_CHECK_HINT

    job = _explain_job(scope_id="w")
    caught: list = []

    def run_the_worker(root, run_id):
        engine = EventRecordingEngine(
            SubprocessEngine(cmd=[sys.executable, str(_ECHO_WORKER)], env={**os.environ, "WORKER_MODE": "bad_line_first"}),
            SqliteEventLog(compose.events_db_path(root, run_id)))
        handle, events = engine.run_scope(job)
        try:
            with pytest.raises(EventLineUnparseable) as exc:
                for _ in events:
                    pass
            caught.append(str(exc.value))
        finally:
            handle.stop(5.0)

    root, run_id = _run_ended_while_running(tmp_path, [job], claimed={"w": "bs-1"}, while_running=run_the_worker)
    [reason] = caught
    [exited] = [r.exited for r in SqliteEventLog(compose.events_db_path(root, run_id)).records() if r.kind == "exit"]
    assert exited.truncation == reason and exited.exit_code is not None  # 两组都已写下
    [sc] = json.loads(_explain(capsys, root, run_id, "--json")[1])["scopes"]
    message = f"{_ENDED_NO_RESULT}；事件流被截断：{reason}；{TRUNCATION_CHECK_HINT}"
    assert (sc["status"], sc["error_type"], sc["message"]) == ("aborted", None, message)
    assert sc["aborted_hint"] == f"{m.render._ABORTED_NO_SESSIONS_HINT}：{m._NO_EVENTS_FOR_SCOPE}"
    rc, out, _err = _explain(capsys, root, run_id)
    assert rc == 0 and f"判定：aborted  ({message})" in out


def test_explain_puts_the_truncation_before_the_release_hint(tmp_path, capsys):
    """事件流截断过、读到了未确认停止的会话的设备 job：说明之后先接截断的事实与核对提示，再接释放提示，与终结函数的次序相同（ADR 0034
    机制二「事件流被截断过时无论判定为何」条与「U 非空时无论判定为何」条）。会话与计量照常取自事件流。"""
    from gherkai_core.adapters.event_log import SqliteEventLog
    from gherkai_core.errors import EventLineUnparseable, EventProtocolViolation
    from gherkai_core.project import DEVICE_RELEASE_FAILED_HINT, TRUNCATION_CHECK_HINT

    root, run_id = _run_ended_while_running(tmp_path, [_device_explain_job("d")], claimed={"d": _SESSION_ARN})
    _write_events(root, run_id, "d", [_device_opened(), *_ONE_STEP_DONE])
    log = SqliteEventLog(compose.events_db_path(root, run_id))
    reason = str(EventLineUnparseable("d", EventProtocolViolation("step_done 的 status 须为已定义的取值")))
    log.record_truncation("d", reason)  # 前台记录器的两组写入先后不定：这里截断先到、退出信息后到
    log.record_exit("d", 0)
    rc, out, _err = _explain(capsys, root, run_id, "--json")
    [d] = json.loads(out)["scopes"]
    release = f"{DEVICE_RELEASE_FAILED_HINT}；未确认停止的会话：{_DEVICE_SESSION_NAME}"
    message = f"{_ENDED_NO_RESULT}；事件流被截断：{reason}；{TRUNCATION_CHECK_HINT}；{release}"
    assert rc == 0 and (d["status"], d["error_type"], d["message"]) == ("aborted", None, message)
    assert (d["sessions_source"], d["device_observed_s"], d["device_observed_missing"], d["recovered_steps"]) == (
        "events", 0.0, 1, 1)
    assert d["aborted_hint"] is None
    rc, out, _err = _explain(capsys, root, run_id)
    assert rc == 0 and f"判定：aborted  ({message})" in out


def test_explain_does_not_append_the_truncation_to_a_job_with_detail(tmp_path, capsys):
    """有判定明细的 job 为补 step 读了事件流、其中带截断：说明原样取自明细（终结函数已在其中带上截断的两段），不再追加一次；step
    照常补取。"""
    from gherkai_core.adapters.event_log import SqliteEventLog

    root, run_id = _explain_run(tmp_path, job_only=True)
    scope = "features/login.feature:6"
    _events_db_with_unfinished_scenario(root, run_id, scope, "file:///tmp/none.json")
    log = SqliteEventLog(compose.events_db_path(root, run_id))
    log.record_exit(scope, None, timed_out=True)
    log.record_truncation(scope, "worker 异常：事件行不是 JSON")
    sc = json.loads(_explain(capsys, root, run_id, "--json")[1])["scopes"][0]
    assert (sc["message"], sc["aborted_hint"], sc["recovered_steps"]) == ("job 墙钟预算用尽被停", None, 2)


def test_explain_gives_every_job_the_same_reason_when_reading_the_local_events_fails_unexpectedly(
        tmp_path, capsys, monkeypatch):
    """读本机事件库时意外出错（产品自身的缺陷；worker 违约的行由读端截断，不走到这里）：这次要补取的各 job 都给同一句原因，不归咎
    worker、句末不带重新执行 explain（ADR 0042 决策七「explain 的用法」）。explain 经只读的读方读库（`SqliteEventReader`）。"""
    from gherkai_core.adapters.event_log import SqliteEventReader

    root, run_id = _run_ended_while_running(tmp_path, [_explain_job(scope_id="a"), _explain_job(scope_id="b")],
                                            claimed={"a": "bs-a", "b": "bs-b"})
    _write_events(root, run_id, "a", _ONE_STEP_DONE)

    def records_with_a_defect(self):
        raise RuntimeError("读端的缺陷")

    monkeypatch.setattr(SqliteEventReader, "records", records_with_a_defect)
    rc, out, _err = _explain(capsys, root, run_id, "--json")
    by = {sc["scope_id"]: sc for sc in json.loads(out)["scopes"]}
    assert rc == 0
    for sid in ("a", "b"):
        assert by[sid]["aborted_hint"] == f"{m.render._ABORTED_NO_SESSIONS_HINT}：事件流记录在补取时意外出错：读端的缺陷"
        assert by[sid]["recovered_steps"] == 0 and by[sid]["message"] == _ENDED_NO_RESULT


def test_explain_recovery_is_only_attempted_for_aborted_or_error_jobs_with_gaps(tmp_path, capsys, monkeypatch):
    """有完整判定记录的 failed job 不读事件流；判定明细已有的 scenario 不从事件流改写。"""
    root, run_id = _explain_run(tmp_path)  # failed、scenario :12 有判定记录（step 3 无记录）、:20 有判定记录
    _events_db_with_unfinished_scenario(root, run_id, "features/login.feature:6", "file:///tmp/none.json")
    opened = []
    real = compose.build_local_event_log
    monkeypatch.setattr(m.compose, "build_local_event_log", lambda *a, **k: (opened.append(a), real(*a, **k))[1])
    doc = json.loads(_explain(capsys, root, run_id, "--json")[1])
    s12 = doc["scopes"][0]["scenarios"][0]
    assert opened == []  # failed 的 job 不读事件流
    assert s12["status"] == "failed" and s12["unfinished"] is False
    assert [st["record_source"] for st in s12["steps"]] == ["verdict", "verdict", "verdict", None]


def test_explain_reports_when_the_event_stream_has_no_record_for_the_job(tmp_path, capsys):
    """事件库在、却没有读到这个 job 的任何事件（云端过了事件保留期的 job 不读事件，不会走到这一步）：算补取失败，aborted_hint 写明原因，
    只说读到的事实。"""
    from gherkai_core.adapters.event_log import SqliteEventLog
    root, run_id = _explain_run(tmp_path, job_only=True)
    SqliteEventLog(compose.events_db_path(root, run_id))  # 建库但不写任何记录
    sc = json.loads(_explain(capsys, root, run_id, "--json")[1])["scopes"][0]
    assert sc["aborted_hint"] == f"{m.render._ABORTED_PARTIAL_HINT}：{m._NO_EVENTS_FOR_SCOPE}"
    assert "会话记录" not in sc["aborted_hint"]  # 有判定明细的 job：会话取自明细，也不接设备控制台那一句
    assert sc["recovered_steps"] == 0
    rc, out, _ = _explain(capsys, root, run_id)
    assert "诊断细节见 worker 日志" in out  # 判定明细与事件流都没给出 step 时才指去看日志


def test_explain_treats_an_exit_only_event_stream_as_no_record_for_the_job(tmp_path, capsys):
    """事件库里这个 job 只有退出记录、没有任何事件行（worker 没发事件就退出，退出记录不带过期时间）：
    算补取失败并写明原因，不是「补到零条、也不说明」。"""
    from gherkai_core.adapters.event_log import SqliteEventLog
    root, run_id = _explain_run(tmp_path, job_only=True)
    SqliteEventLog(compose.events_db_path(root, run_id)).record_exit("features/login.feature:6", 1)
    sc = json.loads(_explain(capsys, root, run_id, "--json")[1])["scopes"][0]
    assert m._NO_EVENTS_FOR_SCOPE in sc["aborted_hint"] and sc["recovered_steps"] == 0


def test_explain_states_only_what_it_read_and_gives_no_status_word_in_the_hint(tmp_path, capsys):
    """认领之后起 worker 失败的 job（判 error、归因 engine_error，事件库里只有补写的、退出码未知的退出记录）：事件流里没有它的事件，
    原因只说读到的事实，不推断 worker 有没有启动、有没有发出事件（没有读到不作证据）；补取提示的前半句不说状态（这个 job 是 error，
    状态在 scope 行与判定行），不说它被中止（ADR 0042 决策七「explain 的用法」）。"""
    from gherkai_core.adapters.event_log import SqliteEventLog
    from gherkai_core.model import RunMeta, RunState

    job = _explain_job()
    root = tmp_path / "reports"
    run_id = "20260910T080630Z-9fa2d4"
    run_store, result_store, _rp, _mk = compose.build_local_stores(report_dir=str(root), lock_holder=compose.process_lock_holder())
    run_store.create_run(RunMeta(run_id=run_id, created_at="2026-09-10T08:06:30Z", jobs=(job,), deadline_at="2026-09-10T09:06:30+00:00",
                                 worker_protocol_version=WORKER_PROTOCOL_VERSION),
                         RunState(run_id=run_id, status=Status.PENDING, started_at="t0",
                                  jobs={job.scope_id: JobState(job.scope_id, Status.PENDING)}))
    assert run_store.try_claim_job(run_id, job.scope_id, claimed_at="2026-09-10T08:06:31+00:00") is True
    message = "起 worker 失败：[Errno 2] No such file or directory: 'node'"
    rid = _save_detail(result_store, run_id, JobResult(job=job, status=Status.ERROR, error_type="engine_error", message=message))
    assert run_store.commit_job_states(run_id, [JobState(job.scope_id, Status.ERROR, result_id=rid)],
                                       ended_at="t9") == CommitOutcome.ENDED_RUN
    SqliteEventLog(compose.events_db_path(root, run_id)).record_exit(job.scope_id, None)
    [sc] = json.loads(_explain(capsys, root, run_id, "--json")[1])["scopes"]
    assert sc["status"] == "error" and sc["aborted_hint"] == f"{m.render._ABORTED_PARTIAL_HINT}：{m._NO_EVENTS_FOR_SCOPE}"
    assert not any(claim in sc["aborted_hint"] for claim in _CAUSE_CLAIMS)
    rc, out, _ = _explain(capsys, root, run_id)
    assert rc == 0 and f"判定：error  (engine_error: {message})" in out and "被中止" not in out


def test_explain_degrades_when_event_reduction_fails(tmp_path, capsys, monkeypatch):
    """两个要补取的 job（执行中被处置的结束写结束，没有判定明细），事件都合协议：bad 的归约因产品自身的缺陷抛出（这里注入：归约 bad
    的事件时抛错；过得了协议核对的事件在归约里不出错，走到这里的只有产品缺陷，ADR 0042 决策七第 1 条），good 正常。归约出错只记在
    bad：它的 aborted_hint 给出原因与原错误、句末不带重新执行；good 照常补取 step，提示只说它的事件里没有会话记录（与 bad 的归约出错
    无关）。explain 不抛、退出码不变。"""
    from gherkai_core import project

    root, run_id = _run_ended_while_running(tmp_path, [_explain_job(scope_id="bad"), _explain_job(scope_id="good")],
                                            claimed={"bad": "01a0deadbeef", "good": "01a0feedbeef"})
    _write_events(root, run_id, "bad", _ONE_STEP_DONE)
    _write_events(root, run_id, "good", _ONE_STEP_DONE)
    real_reduce = project.reduce_event

    def reduce_with_a_defect(ev, result, *args, **kwargs):
        if result.job.scope_id == "bad":
            raise RuntimeError("归约里的缺陷")
        return real_reduce(ev, result, *args, **kwargs)

    monkeypatch.setattr(project, "reduce_event", reduce_with_a_defect)
    rc, out, _ = _explain(capsys, root, run_id, "--json")
    by = {sc["scope_id"]: sc for sc in json.loads(out)["scopes"]}
    bad, good = by["bad"], by["good"]
    assert rc == 0
    assert bad["aborted_hint"] == f"{m.render._ABORTED_NO_SESSIONS_HINT}：事件流记录在补取时意外出错：归约里的缺陷"
    assert "重新执行" not in bad["aborted_hint"] and "worker" not in bad["aborted_hint"]  # 产品缺陷，不归咎 worker
    assert bad["recovered_steps"] == 0 and all(st["record_missing"] for scen in bad["scenarios"] for st in scen["steps"])
    assert (good["aborted_hint"], good["recovered_steps"]) == (f"{m.render._ABORTED_SESSIONS_HINT}：{m._NO_SESSION_EVENTS}", 1)


@pytest.mark.parametrize("outlet", ["json", "text"])
def test_explain_keeps_the_truncation_read_for_a_job_whose_event_reduction_fails(tmp_path, capsys, monkeypatch, outlet):
    """两个执行中被结束、没有判定明细的 job，各有一条合法事件与带「事件流截断」一项的退出记录（前台记录器的形态）；bad 的归约因产品
    自身的缺陷抛出（注入方式同 test_explain_degrades_when_event_reduction_fails）。截断这一事实取自这次读回的记录、不经归约，所以 bad
    的说明照样追加截断的事实与核对提示，同时它的 aborted_hint 照旧给归约出错的原因；good 照常补取（ADR 0042 决策四「数据来源」段）。
    文本与 --json 两个出口给出同一句说明。归约出错即跳过这个 job 的实现在两个出口都丢掉 bad 的截断。"""
    from gherkai_core import project
    from gherkai_core.adapters.event_log import SqliteEventLog
    from gherkai_core.errors import EventLineUnparseable, EventProtocolViolation

    root, run_id = _run_ended_while_running(tmp_path, [_explain_job(scope_id="bad"), _explain_job(scope_id="good")],
                                            claimed={"bad": "bs-bad", "good": "bs-good"})
    log = SqliteEventLog(compose.events_db_path(root, run_id))
    reasons = {}
    for sid in ("bad", "good"):
        _write_events(root, run_id, sid, _ONE_STEP_DONE[:1])
        reasons[sid] = str(EventLineUnparseable(sid, EventProtocolViolation("事件行不是 JSON")))
        log.record_exit(sid, 0)
        log.record_truncation(sid, reasons[sid])
    real_reduce = project.reduce_event

    def reduce_with_a_defect(ev, result, *args, **kwargs):
        if result.job.scope_id == "bad":
            raise RuntimeError("归约里的缺陷")
        return real_reduce(ev, result, *args, **kwargs)

    monkeypatch.setattr(project, "reduce_event", reduce_with_a_defect)
    message = {sid: f"{_ENDED_NO_RESULT}；事件流被截断：{reasons[sid]}；{TRUNCATION_CHECK_HINT}" for sid in reasons}
    bad_hint = f"{m.render._ABORTED_NO_SESSIONS_HINT}：事件流记录在补取时意外出错：归约里的缺陷"
    good_hint = f"{m.render._ABORTED_SESSIONS_HINT}：{m._NO_SESSION_EVENTS}"
    if outlet == "json":
        rc, out, _err = _explain(capsys, root, run_id, "--json")
        by = {sc["scope_id"]: sc for sc in json.loads(out)["scopes"]}
        assert rc == 0
        assert (by["bad"]["status"], by["bad"]["error_type"], by["bad"]["message"], by["bad"]["aborted_hint"]) == (
            "aborted", None, message["bad"], bad_hint)
        assert (by["good"]["status"], by["good"]["error_type"], by["good"]["message"], by["good"]["aborted_hint"]) == (
            "aborted", None, message["good"], good_hint)
    else:
        rc, out, _err = _explain(capsys, root, run_id)
        part_bad, part_good = out.split("scope good ")
        assert rc == 0
        assert f"判定：aborted  ({message['bad']})" in part_bad and bad_hint in part_bad
        assert f"判定：aborted  ({message['good']})" in part_good and good_hint in part_good


def test_explain_recovered_steps_is_a_job_level_count_so_filtering_does_not_bring_back_the_log_hint(tmp_path, capsys):
    """recovered_steps 按整个 job 统计、不随 --scenario/--step 变化：筛到补回了记录的 job 里一个无记录 step 时，文档仍报补到的步数、
    文本不再打「诊断细节见 worker 日志」（曾按筛后文档数，筛剩无记录 step 就把它当成零记录 job）。"""
    root, run_id = _explain_run(tmp_path, job_only=True)
    _events_db_with_unfinished_scenario(root, run_id, "features/login.feature:6", "file:///tmp/none.json")
    rc, out, _ = _explain(capsys, root, run_id, "--scenario", "12", "--step", "3", "--json")
    sc = json.loads(out)["scopes"][0]
    steps = [st for scen in sc["scenarios"] for st in scen["steps"]]
    assert rc == 0 and sc["recovered_steps"] == 2 and len(steps) == 1 and steps[0]["record_missing"]
    rc, out, _ = _explain(capsys, root, run_id, "--scenario", "12", "--step", "3")
    assert rc == 0 and "诊断细节见 worker 日志" not in out


def test_local_submit_marks_the_run_detached_and_foreground_run_does_not(tmp_path, monkeypatch, inline_children, advanced):
    """本机 submit 的后台推进进程建的 run 的 run_state.json 带顶层 detached 标记（只作描述）；前台 run 产出的没有。"""
    reports = tmp_path / "s"
    assert m.main(["submit", str(_write_feature(tmp_path)), "--report-dir", str(reports)]) == 0
    inline_children.settle()
    run_dir = _submitted_run_dir(reports)
    assert json.loads((run_dir / "run_state.json").read_text(encoding="utf-8"))["detached"] is True
    # 前台 run 真走一遍 `run` 命令（假 schedule，不起 worker）：它建的 run_state.json 不带标记
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    fg = tmp_path / "fg"
    assert m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(fg), "--quiet"]) == 0
    fg_dir = next(d for d in fg.iterdir() if d.is_dir())
    assert "detached" not in json.loads((fg_dir / "run_state.json").read_text(encoding="utf-8"))


# ---- 本机后台推进进程在保存判定明细一直失败、推进中遇到事件库错误或读到解析不了的运行态时的出口 ----
# 真实装配与真实推进步骤，只把引擎换成空表（不起 worker）、把判定存储的等待换成记录；后台推进进程经 `inline_children` 在线程里执行。


def _stage_a_finished_job(reports: Path, meta) -> None:
    """把刚建成、只有一个 job 的 run 摆成推进到一半的样子：这个 job 已认领、在执行，事件库里已有它执行完的事件与退出记录，下一次
    推进即为它存明细、写终态。"""
    from gherkai_core.adapters.event_log import SqliteEventLog
    from gherkai_core.adapters.run_store.local import LocalRunStore

    [job] = meta.jobs
    assert LocalRunStore(reports).try_claim_job(meta.run_id, job.scope_id, claimed_at=compose.now_iso()) is True
    log = SqliteEventLog(compose.events_db_path(reports, meta.run_id))
    lines = [{"type": "scope_started", "scopeId": job.scope_id, "sessionId": "s-1"},
             {"type": "scenario_done", "scenarioId": job.scenarios[0].id, "status": "passed"},
             {"type": "scope_done", "scopeId": job.scope_id}]
    for seq, line in enumerate(lines, start=1):
        log.append_event(job.scope_id, seq, json.dumps(line), float(seq))
    log.record_exit(job.scope_id, 0, exited_at=compose.now())


def _submit_one_job(tmp_path: Path, monkeypatch, inline_children) -> tuple[Path, str, int]:
    """本机 submit 提交一个只有一个 job 的 run（报告目录 tmp_path/reports），等后台推进进程结束；返回 (报告目录, run_id, 后台推进进程
    的退出码)。推进换成什么由调用方先装好；引擎换成空表，真实推进不起 worker。"""
    _fake_locator(monkeypatch, available=("novaact", "midscene"))
    monkeypatch.setattr(m.compose, "build_engines", lambda **kw: {})
    reports = tmp_path / "reports"
    assert m.main(["submit", str(_write_feature(tmp_path)), "--report-dir", str(reports)]) == 0
    inline_children.settle()
    return reports, _submitted_run_dir(reports).name, inline_children.only().returncode


def _assert_left_running(reports: Path, run_id: str) -> None:
    """这个 job 没有写下终态、在记录里仍为 running、不点名，run 没有结束，没有存下任何明细、没有报告。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore

    state = LocalRunStore(reports).load_run_state(run_id)
    assert state.status not in m.TERMINAL_STATUSES and state.ended_at is None
    assert [(js.status, js.result_id) for js in state.jobs.values()] == [(Status.RUNNING, None)]
    assert _detail_files(reports / run_id) == [] and not (reports / run_id / "index.html").exists()


def test_background_advancer_exits_1_with_one_sentence_when_saving_the_detail_keeps_failing(tmp_path, monkeypatch, capsys,
                                                                                            inline_children):
    """后台推进进程保存判定明细一直失败（磁盘写不进）：按 1、2、4 秒退避重试仍失败，进程在 reconcile.log 里打一句说明（发生了什么、记录
    在哪里、用哪条 settle-runs 命令把它记为已结束再重新提交）、不打回溯，以退出码 1 结束；这个 run 没有结束、不做结束写。提交进程此前
    已收到回报，以 0 结束。"""
    from gherkai_core.adapters.result_store.local import LocalResultStore

    reports = tmp_path / "reports"
    real_advance = detached.advance_local_run

    def advance_from_half_way(advancer, meta, **kw):  # 推进开始时这个 job 已由 worker 执行完：下一次推进要为它存明细
        _stage_a_finished_job(reports, meta)
        return real_advance(advancer, meta, **kw)

    monkeypatch.setattr(detached, "advance_local_run", advance_from_half_way)
    waits = _no_wait_save_retry(monkeypatch)
    monkeypatch.setattr(LocalResultStore, "save_job_result", _disk_full)

    reports, run_id, returncode = _submit_one_job(tmp_path, monkeypatch, inline_children)
    cap = capsys.readouterr()
    assert cap.out == f"{run_id}\n" and "已提交（本机后台推进中）" in cap.err
    log = (reports / run_id / "reconcile.log").read_text(encoding="utf-8")
    assert returncode == 1 and "Traceback" not in log and waits == [1.0, 2.0, 4.0]
    assert f"run {run_id} 读写本机的运行记录失败，后台推进已停止：" in log and "No space left on device" in log
    assert f"记录在 {(reports / run_id).resolve()}，出错时执行中的 job 在记录里仍为 running" in log
    assert ("请检查这个目录所在磁盘的剩余空间与读写权限，再用 "
            f"gherkai settle-runs {run_id} --backend local --report-dir {reports} 把这个 run 记为已结束，然后重新提交。") in log
    assert "读写本机的运行记录失败" not in cap.err  # 说明只进日志：提交进程的终端此时早已收到回报、退出
    _assert_left_running(reports, run_id)


def _append_to_state(path: Path, extra: str) -> None:
    """在 run_state.json 末尾的 `}` 之前接上 extra（原样的一段 JSON 文本）。"""
    text = path.read_text(encoding="utf-8").rstrip()
    assert text.endswith("}")
    path.write_text(text[:-1] + extra + "}", encoding="utf-8")


# 按标准 JSON 读不成的运行态（ADR 0037 决策 7「读的一方」的「标准 JSON」条）：id →（在末尾的 `}` 之前接上的一段原样 JSON 文本，读不出的
# 那一句里括号中的说明）。接上的是一个不认识的顶层键，run 级状态照旧未结束
_NON_STANDARD_STATE = {
    "nan": (', "later_key": NaN', "运行态不是合法的 JSON"),
    "lone-surrogate": (', "later_key": "\\ud800"', "运行态里有不成对的代理项"),
    "long-integer": (', "later_key": ' + "1" * 4301, "运行态里有位数超出可读范围的整数"),
}


def test_background_advancer_exits_1_with_one_sentence_when_the_record_breaks_while_advancing(
        tmp_path, monkeypatch, capsys, inline_children):
    """推进中事件库不再是 SQLite 库（读事件得到 sqlite3.DatabaseError，不是 OSError），后台推进进程同样只打一句说明（写进 reconcile.log）、
    不打回溯，以退出码 1 结束，run 停在未结束：读写记录失败的那一句，给出把它记为已结束的 settle-runs 整条命令，再重新提交。"""
    reports = tmp_path / "reports"
    real_advance = detached.advance_local_run

    def advance_after_breaking(advancer, meta, **kw):
        compose.events_db_path(reports, meta.run_id).write_bytes(b"not a sqlite file at all, long enough to be read")
        return real_advance(advancer, meta, **kw)

    monkeypatch.setattr(detached, "advance_local_run", advance_after_breaking)
    reports, run_id, returncode = _submit_one_job(tmp_path, monkeypatch, inline_children)
    log = (reports / run_id / "reconcile.log").read_text(encoding="utf-8")
    assert returncode == 1 and "Traceback" not in log
    assert f"run {run_id} 读写本机的运行记录失败，后台推进已停止：file is not a database。" in log
    assert (f"再用 gherkai settle-runs {run_id} --backend local --report-dir {reports} 把这个 run 记为已结束，然后重新提交。") in log
    from gherkai_core.adapters.run_store.local import LocalRunStore

    assert LocalRunStore(reports).load_run_state(run_id).status not in m.TERMINAL_STATUSES


@pytest.mark.parametrize("record", ["readable", "ended-with-a-damaged-rest"])
def test_background_advancer_lets_a_value_error_that_is_not_about_the_record_through(record, tmp_path, monkeypatch, capsys,
                                                                                     inline_children):
    """推进中抛出的值错误，而运行态照样读得出，或这时 run 已被别处结束、记录随后被改坏（run 级状态已是终态，其余部分解析不了：不算读不出，
    ADR 0054 决策六末条）：不是「运行态读不出」，原样抛出，不打那一句。
    比对的是替身层（`_inline_children`）看得到的几项，不是使用者看到的整份 reconcile.log：submit 的整份出口，后台推进进程的主体抛出的
    异常（确切类型与整句；主体没有返回，没有退出码），与它经 sys.stdout、sys.stderr 写进 reconcile.log 的文字连同 WARNING 及以上的日志
    记录（为空）。真实进程里改接输出把 fd 2 接到 reconcile.log，这个异常的回溯由解释器写到 fd 2、落进那份日志；替身不做 dup2、不打
    回溯，经 os.write 直接写 fd 2 的字节它也看不见。"""
    def advance(advancer, meta, **kw):
        if record == "ended-with-a-damaged-rest":
            path = tmp_path / "reports" / meta.run_id / "run_state.json"
            d = json.loads(path.read_text(encoding="utf-8"))
            d["status"] = "aborted"
            d.pop("jobs")
            path.write_text(json.dumps(d), encoding="utf-8")
        raise ValueError("not about the record")

    monkeypatch.setattr(compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    submitted, reports = _submit_and_advance_one_job(tmp_path, monkeypatch, capsys, inline_children, advance)
    advancer = inline_children.only()
    error = advancer.expect_error(ValueError)
    assert (submitted, Raised(type(error), str(error)), advancer.returncode, _reconcile_log(reports)) == (
        _one_job_submitted(reports), Raised(ValueError, "not about the record"), None, "")


def _session_id_a_number(path: Path) -> None:
    d = json.loads(path.read_text(encoding="utf-8"))
    d["jobs"][0]["session_id"] = 7
    path.write_text(json.dumps(d), encoding="utf-8")


# 把未结束的 run 的运行态改成解析不了的几种改法（JSON 损坏；按标准 JSON 读不成的几种；某个 job 的会话标识是数字），run 级状态照旧未结束
_BREAK_THE_STATE = {
    "json": lambda path: path.write_text("{broken", encoding="utf-8"),
    **{case: (lambda path, extra=extra: _append_to_state(path, extra)) for case, (extra, _) in _NON_STANDARD_STATE.items()},
    "wrongly-typed": _session_id_a_number,
}
# 每种改法下说明里的原错误；scope_id 是那个 job 的 scope
_UNREADABLE_WHY = {
    "json": lambda scope_id: "运行态不是合法的 JSON",  # 解析器的报错原文不进说明
    **{case: (lambda scope_id, why=why: why) for case, (_, why) in _NON_STANDARD_STATE.items()},
    "wrongly-typed": lambda scope_id: f"运行态里 job {scope_id} 的 session_id 须为字符串",
}
_FIXED_RUN_ID = "20300102T030405Z-abcdef"


def _unreadable_stop_line(why: str, *, stopped: str, reports: Path) -> str:
    """推进 run 的进程读到未结束而解析不了的运行态、就此停下时的那一句（含行尾），run 标识为 _FIXED_RUN_ID：stopped 在前台为「执行」，
    在本机后台推进进程为「后台推进」。两处只有这一项与报告目录不同，怎么办都是 settle-runs 对读不出的 run 的那一句，不说可以记为已结束。"""
    return (f"run {_FIXED_RUN_ID} 的运行状态记录读不出，{stopped}已停止：{why}。settle-runs 与 status --wait 不改动这个 run 的记录，"
            f"确认不需要之后可以手工移走 run 目录 {(reports / _FIXED_RUN_ID).resolve()}。\n")


def _foreground_run_breaking_the_state(tmp_path: Path, monkeypatch, capsys, *, when: str, damage: str,
                                       signum: int | None = None) -> tuple:
    """前台 `gherkai run <feature> --report-dir <tmp_path/<when>-reports>`，只有一个 job，run 标识固定，假 schedule 不发进度事件，在 `when`
    那一步之前按 damage 把运行态改坏：schedule 在落库回调写这个 job 的终态之前（job 已由执行中的写记为 running），wrap-up 在 schedule
    返回之后、收尾的结束写之前（job 没有启动，来路是到期）。给了 signum 时假 schedule 先像真 schedule 一样处理一次使用方中断（向本进程
    发信号、回调 on_interrupt(1)），wrap-up 的来路随之是使用方中断。返回 (整份出口, 报告目录, 改坏之后的运行态字节)。"""
    import signal as _signal

    from gherkai_core.model import ScopeStarted

    reports = tmp_path / f"{when}-reports"
    broken: list[bytes] = []

    def fake_schedule(run_meta, engines, sink, opts=None, on_job_complete=None, on_event=None):
        [job] = run_meta.jobs
        path = reports / run_meta.run_id / "run_state.json"
        if signum is not None:
            _signal.raise_signal(signum)
            opts.on_interrupt(1)
        if when == "schedule":
            on_event(job, ScopeStarted(scope_id=job.scope_id))
        _BREAK_THE_STATE[damage](path)
        broken.append(path.read_bytes())
        if when == "schedule":
            on_job_complete(JobResult(job=job, status=Status.PASSED))
        return _execution(run_meta, [], stopped_by="deadline" if signum is None else "interrupt")

    monkeypatch.setattr(compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    monkeypatch.setattr(m, "schedule", fake_schedule)
    got = cli_exit(capsys, ["run", str(_write_feature(tmp_path)), "--report-dir", str(reports)])
    return got, reports, broken[0]


def _submit_and_advance_one_job(tmp_path: Path, monkeypatch, capsys, inline_children, advance) -> tuple[Exit, Path]:
    """本机 `gherkai submit <tmp_path/demo.feature> --report-dir <tmp_path/reports>` 经 cli_exit 进入，提交一个只有一个 job 的 run（run 标识
    由调用方固定）；后台推进进程经 `inline_children` 在线程里执行，推进换成 advance，引擎换成空表（真实推进不起 worker）。等后台推进进程
    结束，返回 (submit 的整份出口, 报告目录)；后台推进进程的退出码与异常由调用方从 `inline_children.only()` 取。

    真实的后台推进进程不配置日志处理器，WARNING 及以上的记录由 logging.lastResort 写到 fd 2，即 reconcile.log。cli_exit 只在 submit 的
    main 执行期间补写这些记录，所以这里让推进等 submit 返回之后才开始，推进期间再用同一个处理器补写：后台推进进程此后写出的记录经按线程
    分流的标准错误落进 reconcile.log，与真实进程一致，两次补写不重叠。"""
    import threading

    from _exits import _LastResortStderr, _handler_on_root  # cli_exit 在 main 执行期间补写日志用的同一个处理器

    submit_returned = threading.Event()

    def advance_after_submit_returned(advancer, meta, **kw):
        assert submit_returned.wait(10), "submit 没有在 10 秒内返回"
        return advance(advancer, meta, **kw)

    monkeypatch.setattr(detached, "advance_local_run", advance_after_submit_returned)
    _fake_locator(monkeypatch, available=("novaact", "midscene"))
    monkeypatch.setattr(m.compose, "build_engines", lambda **kw: {})
    reports = tmp_path / "reports"
    submitted = cli_exit(capsys, ["submit", str(_write_feature(tmp_path)), "--report-dir", str(reports)])
    with _handler_on_root(_LastResortStderr()):
        submit_returned.set()
        inline_children.settle()
    return submitted, reports


def _one_job_submitted(reports: Path) -> Exit:
    """`_write_feature` 写的 feature 经本机 submit 提交、run 标识为 _FIXED_RUN_ID 时 submit 的整份出口。"""
    return Exit(0, f"{_FIXED_RUN_ID}\n", "plan: 1 job(s)  (default_engine=novaact)\n已提交（本机后台推进中）。查进度："
                                       f"gherkai status {_FIXED_RUN_ID} --backend local --report-dir {reports}\n")


def _reconcile_log(reports: Path) -> str:
    """run _FIXED_RUN_ID 的 reconcile.log 的全文（按字节读出再按 UTF-8 解码，不转换行尾）。"""
    return (reports / _FIXED_RUN_ID / "reconcile.log").read_bytes().decode("utf-8")


@pytest.mark.parametrize("damage", list(_BREAK_THE_STATE))
def test_run_stops_with_the_background_sentence_when_the_state_becomes_unreadable(damage, tmp_path, monkeypatch, capsys,
                                                                                  inline_children):
    """前台 run 在执行中（落库回调写终态时）或收尾时（结束写）读到 run 未结束而解析不了的运行态：执行中的 worker 由 schedule 停下（它对
    落库回调抛出的任何异常都先停 worker 再冒泡，core 的 schedule 测试核这一点），stdout 不输出，stderr 在 plan 与开始执行的进度行之后
    只有一句说明、不打回溯，退出码 1；记录不被改写，run 停在未结束，没有报告。本机后台推进进程推进中遇到同一情形时以退出码 1 结束，
    reconcile.log 里只有那一句，提交进程照常收到回报、它的输出里没有多出的行。两句只有停下的那一方不同（「执行已停止」对「后台推进
    已停止」），其余逐字相同（报告目录各自不同），怎么办都是 settle-runs 对读不出的 run 的那一句，不说可以记为已结束。"""
    real_advance = detached.advance_local_run

    def advance_after_breaking(advancer, meta, **kw):
        _BREAK_THE_STATE[damage](tmp_path / "reports" / meta.run_id / "run_state.json")
        return real_advance(advancer, meta, **kw)

    monkeypatch.setattr(compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    submitted, bg_reports = _submit_and_advance_one_job(tmp_path, monkeypatch, capsys, inline_children,
                                                        advance_after_breaking)
    feat = tmp_path / "demo.feature"
    why = _UNREADABLE_WHY[damage](f"{feat}:2")
    assert (submitted, inline_children.only().returncode, _reconcile_log(bg_reports)) == (
        _one_job_submitted(bg_reports), 1, _unreadable_stop_line(why, stopped="后台推进", reports=bg_reports))
    for when in ("schedule", "wrap-up"):
        got, fg_reports, broken = _foreground_run_breaking_the_state(tmp_path, monkeypatch, capsys, when=when, damage=damage)
        assert got == Exit(1, "", _plan_progress(feat, "run") + _run_started_line(_FIXED_RUN_ID)
                           + _unreadable_stop_line(why, stopped="执行", reports=fg_reports)), when
        assert (fg_reports / _FIXED_RUN_ID / "run_state.json").read_bytes() == broken, when  # 不写：run 停在未结束
        # 没有报告；执行中的那一次在写终态之前已为这个 job 存下判定明细（明细先存、终态后写）
        details = ["jobs"] if when == "schedule" else []
        assert sorted(p.name for p in (fg_reports / _FIXED_RUN_ID).iterdir()) == sorted(_RUN_DIR_WITHOUT_REPORT + details), when


@pytest.mark.parametrize("when", ["schedule", "wrap-up"])
def test_run_stopped_on_an_unreadable_state_after_an_interrupt_exits_by_signal(when, tmp_path, monkeypatch, capsys):
    """处理过使用方中断（SIGINT）之后，执行中或收尾时又读到 run 未结束而解析不了的运行态（会话标识是数字）：同一个出口（stdout 为空，
    stderr 在 plan、开始执行与中断提示的进度行之后只有那一句，不打回溯），退出码按信号取 130，与运行期读写记录失败及「已被别处结束」
    两个出口的规则一致；记录不被改写。"""
    import signal as _signal

    got, reports, broken = _foreground_run_breaking_the_state(tmp_path, monkeypatch, capsys, when=when,
                                                              damage="wrongly-typed", signum=_signal.SIGINT)
    feat = tmp_path / "demo.feature"
    assert got == Exit(130, "", _plan_progress(feat, "run") + _run_started_line(_FIXED_RUN_ID) + _FIRST_INTERRUPT_PROMPT
                       + _unreadable_stop_line(f"运行态里 job {feat}:2 的 session_id 须为字符串", stopped="执行", reports=reports))
    assert (reports / _FIXED_RUN_ID / "run_state.json").read_bytes() == broken


@pytest.mark.parametrize("when, message", [
    ("schedule", "not about the record"),
    ("wrap-up", "仍有没有结束的 job，而这次执行没有给出可用于结束它们的来路（None）"),
], ids=["schedule", "wrap-up"])
def test_run_lets_a_value_error_that_is_not_about_the_record_through(when, message, tmp_path, monkeypatch, capsys):
    """前台 run 执行中或收尾时抛出的值错误，而运行态照样读得出：不是「运行态读不出」，main 原样抛出它，stderr 在 plan 与开始执行的进度行
    之后不打那一句，stdout 为空。收尾时的那一种是执行事实不自洽（仍有未结束的 job 而执行没有交来不再启动的来源，结束写无从选说明）。"""
    def fake_schedule(run_meta, engines, sink, opts=None, on_job_complete=None, on_event=None):
        if when == "schedule":
            raise ValueError("not about the record")
        return _execution(run_meta, [], stopped_by=None)

    monkeypatch.setattr(compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    monkeypatch.setattr(m, "schedule", fake_schedule)
    feat = _write_feature(tmp_path)
    raised = outcome(cli_exit, capsys, ["run", str(feat), "--report-dir", str(tmp_path / "reports")])
    cap = capsys.readouterr()
    assert (raised, cap.out, cap.err) == (Raised(ValueError, message), "",
                                          _plan_progress(feat, "run") + _run_started_line(_FIXED_RUN_ID))


@pytest.mark.parametrize("when", ["schedule", "wrap-up"])
def test_run_with_two_faults_names_the_broken_field_of_the_record(when, tmp_path, monkeypatch, capsys):
    """前台 run 执行中或收尾时同时有两个故障：运行态里某个 job 的会话标识是数字（run 未结束而读不出），另有一个与记录无关的值错误（执行
    中抛出，或收尾时执行事实不自洽）。说明里的原错误取确认读不出的那一次读给出的解析错误：那一句点名记录里坏的那个字段，不说另一个
    故障；退出码 1，stdout 为空，stderr 在 plan 与开始执行的进度行之后只有那一句，不打回溯，记录不被改写。"""
    reports = tmp_path / "reports"
    seen: list = []

    def fake_schedule(run_meta, engines, sink, opts=None, on_job_complete=None, on_event=None):
        path = reports / run_meta.run_id / "run_state.json"
        _session_id_a_number(path)
        seen.append(path.read_bytes())
        if when == "schedule":
            raise ValueError("not about the record")
        return _execution(run_meta, [], stopped_by=None)

    monkeypatch.setattr(compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    monkeypatch.setattr(m, "schedule", fake_schedule)
    feat = _write_feature(tmp_path)
    got = cli_exit(capsys, ["run", str(feat), "--report-dir", str(reports)])
    [broken] = seen
    assert got == Exit(1, "", _plan_progress(feat, "run") + _run_started_line(_FIXED_RUN_ID)
                       + _unreadable_stop_line(f"运行态里 job {feat}:2 的 session_id 须为字符串", stopped="执行", reports=reports))
    assert (reports / _FIXED_RUN_ID / "run_state.json").read_bytes() == broken


def test_background_advancer_with_two_faults_names_the_broken_field_of_the_record(tmp_path, monkeypatch, capsys,
                                                                                  inline_children):
    """后台推进进程推进中同时有两个故障：运行态里某个 job 的会话标识是数字（run 未结束而读不出），推进又抛出一个与记录无关的值错误。
    reconcile.log 里只有那一句，原错误取确认读不出的那一次读给出的解析错误，点名记录里坏的那个字段，不说另一个故障；退出码 1，不打
    回溯。"""
    def advance(advancer, meta, **kw):
        _session_id_a_number(tmp_path / "reports" / meta.run_id / "run_state.json")
        raise ValueError("not about the record")

    monkeypatch.setattr(compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    submitted, reports = _submit_and_advance_one_job(tmp_path, monkeypatch, capsys, inline_children, advance)
    why = f"运行态里 job {tmp_path / 'demo.feature'}:2 的 session_id 须为字符串"
    assert (submitted, inline_children.only().returncode, _reconcile_log(reports)) == (
        _one_job_submitted(reports), 1, _unreadable_stop_line(why, stopped="后台推进", reports=reports))


def test_explain_cloud_recovers_from_events_table_and_reports_missing_permission(monkeypatch, capsys):
    """云端：补取经 compose.build_cloud_event_log（events 表 Query）；表读不到或缺权限时只在 aborted_hint 写原因、退出码仍 0。"""
    from gherkai_core.model import JobResult, JobState, RunState
    from gherkai_core.project import EventRecord
    from gherkai_core.wire import event_from_line
    job = _explain_job()
    jr = JobResult(job=job, status=Status.ABORTED, session_id="s-1", error_type="timeout", message="预算用尽")
    state = RunState(run_id="r", status=Status.ABORTED, ended_at="t9",
                     jobs={job.scope_id: JobState(job.scope_id, Status.ABORTED, claimed_at=_CLOUD_CLAIMED, result_id=_CLOUD_RESULT_ID)})
    stub_backend_data_versions(monkeypatch)
    monkeypatch.setattr(m.compose, "build_cloud_stores", lambda **kw: _explain_cloud_stores(jr, state))
    _fix_now(monkeypatch)  # 认领之后一小时，在事件保留期之内
    asked = []

    class _Log:
        def records(self):
            lines = [
                {"type": "scope_started", "scopeId": job.scope_id},
                {"type": "scenario_started", "scenarioId": "features/login.feature:12"},
                {"type": "step_done", "scenarioId": "features/login.feature:12", "stepIndex": 0, "status": "passed"},
            ]
            return [EventRecord(scope_id=job.scope_id, kind="event", seq=i, event=event_from_line(json.dumps(d)), emit_ts=float(i))
                    for i, d in enumerate(lines, start=1)]

    def fake_build(**kw):
        asked.append(kw)
        return _Log()

    monkeypatch.setattr(m.compose, "build_cloud_event_log", fake_build)
    rc = m.main(["explain", "r", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--json"])
    sc = json.loads(capsys.readouterr().out)["scopes"][0]
    assert rc == 0 and asked[0]["events_table"] == "vfy-events" and asked[0]["scope_ids"] == [job.scope_id]
    assert sc["aborted_hint"] is None and sc["scenarios"][0]["unfinished"] is True
    assert sc["scenarios"][0]["steps"][0]["record_source"] == "events"

    class _Denied(Exception):
        pass

    def denied(**kw):
        raise _Denied("AccessDeniedException: Query")

    monkeypatch.setattr(m.compose, "build_cloud_event_log", denied)
    monkeypatch.setattr(m.compose, "is_botocore_error", lambda e: isinstance(e, _Denied))
    rc = m.main(["explain", "r", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--json"])
    sc = json.loads(capsys.readouterr().out)["scopes"][0]
    assert rc == 0 and sc["aborted_hint"].startswith(m.render._ABORTED_PARTIAL_HINT + "：") and "vfy-events" in sc["aborted_hint"]
    assert "会话记录" not in sc["aborted_hint"]  # 有判定明细的 job：会话取自明细
    # 读取失败：先排除原因、再重新执行
    assert "不可达或缺读权限" in sc["aborted_hint"]
    assert sc["aborted_hint"].rsplit("。", 1)[1] == "排除网络、凭证与权限问题之后重新执行 explain"
    assert all(st["record_missing"] for scen in sc["scenarios"] for st in scen["steps"])

    # 读取时意外出错（不是 botocore 异常；产品自身的缺陷，这里注入一个与协议无关的异常）同样降级：explain 不抛、原因写明
    class _BadLog:
        def records(self):
            raise RuntimeError("读端自身的缺陷")

    monkeypatch.setattr(m.compose, "build_cloud_event_log", lambda **kw: _BadLog())
    rc = m.main(["explain", "r", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--json"])
    sc = json.loads(capsys.readouterr().out)["scopes"][0]
    assert rc == 0
    assert sc["aborted_hint"] == f"{m.render._ABORTED_PARTIAL_HINT}：云端 events 表 vfy-events 里的事件流记录在补取时意外出错：读端自身的缺陷"
    assert "重新执行" not in sc["aborted_hint"]  # 意外出错重新执行仍是同一结果，原因句不这样说

    # worker 写的不合协议的条目不是读取失败：读端在那一条截断、交出截断记录，补取读到截断处为止、不给原因。这个 job 有判定明细，截断
    # 的事实不追加进它的说明（明细里的说明是判定时写下的）
    class _TruncatedLog(_Log):
        def records(self):
            return [*super().records(), EventRecord(scope_id=job.scope_id, kind="truncated", seq=4,
                                                    reason="worker 异常：事件行不是 JSON")]

    monkeypatch.setattr(m.compose, "build_cloud_event_log", lambda **kw: _TruncatedLog())
    rc = m.main(["explain", "r", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--json"])
    sc = json.loads(capsys.readouterr().out)["scopes"][0]
    assert rc == 0 and sc["aborted_hint"] is None and sc["message"] == "预算用尽"
    assert sc["scenarios"][0]["steps"][0]["record_source"] == "events"


def test_sync_run_writes_the_event_stream_db_unless_no_report(tmp_path, monkeypatch, capsys):
    """前台 run 也落 <report_dir>/<run_id>/events.db（ADR 0042 决策七）；--no-report 的零落盘运行不写。"""
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    feat = _write_feature(tmp_path)
    report_dir = tmp_path / "reports"
    assert m.main(["run", str(feat), "--json", "--report-dir", str(report_dir)]) == 0
    run_id = json.loads(capsys.readouterr().out)["run_id"]
    assert compose.events_db_path(report_dir, run_id).exists()
    before = sorted(tmp_path.rglob("events.db"))
    monkeypatch.chdir(tmp_path)  # --no-report 不给 --report-dir：若守卫失效，库会落到 cwd/reports 下，chdir 后它在 tmp_path 里才照得出
    assert m.main(["run", str(feat), "--json", "--no-report"]) == 0
    assert sorted(tmp_path.rglob("events.db")) == before  # 零落盘运行没有新建任何事件库


def test_explain_cloud_ends_on_an_interface_version_mismatch_before_any_other_cloud_read(monkeypatch, capsys):
    """云端 explain 开头先比云端后端接口版本（先于任何别的云端读）：不同即以退出码 2 结束，且根本没去装 store。"""
    from gherkai_runtime import names as _nm

    stub_backend_data_versions(monkeypatch, values=with_interface(_nm.BACKEND_INTERFACE_VERSION + 1))
    monkeypatch.setattr(m.compose, "build_cloud_stores",
                        lambda **kw: (_ for _ in ()).throw(AssertionError("比不上之后不该装 store")))
    assert m.main(["explain", "r", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1"]) == 2
    assert "云端后端接口版本不同" in capsys.readouterr().err


@pytest.mark.parametrize("key", ["reports/r/ev.json", "build#4/r/ev.json", "build?4/r/ev.json"])
def test_explain_cloud_reads_evidence_from_s3(monkeypatch, capsys, key):
    """云端后端：判定明细经 ResultStore 读回，证据经注入的 s3 client `get_object` 读回（s3:// 解引用路径）。报告前缀含 `#` 或 `?` 时
    对象键原样交给 client（ADR 0024「事件的读法」条第 8 项），按 URI 拆分时读的是 `build`。"""
    import io

    from gherkai_core.model import JobResult, JobState, ReportRef, RunState, ScenarioResult, StepResult, Votes
    ev = json.dumps(_evidence_fixture(), ensure_ascii=False).encode("utf-8")
    job = _explain_job()
    jr = JobResult(job=job, status=Status.FAILED, session_id="s-1", scenarios=[
        ScenarioResult(scenario_id="features/login.feature:12", status=Status.FAILED, steps=[
            StepResult(index=2, status=Status.FAILED, votes=Votes(yes=0, total=1), message="断言未过",
                       report_refs=(ReportRef(kind="evidence", ref=f"s3://bkt/{key}", label="evidence"),))])])
    state = RunState(run_id="r", status=Status.FAILED, ended_at="t9",
                     jobs={job.scope_id: JobState(job.scope_id, Status.FAILED, claimed_at=_CLOUD_CLAIMED, result_id=_CLOUD_RESULT_ID)})
    stub_backend_data_versions(monkeypatch)
    monkeypatch.setattr(m.compose, "build_cloud_stores", lambda **kw: _explain_cloud_stores(jr, state))
    got = []

    class _S3:
        def get_object(self, Bucket, Key):
            got.append((Bucket, Key))
            return {"Body": io.BytesIO(ev)}

    monkeypatch.setattr(m.compose, "_make_s3_client", lambda **kw: _S3())
    rc = m.main(["explain", "r", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--json"])
    out = capsys.readouterr().out
    assert rc == 0 and got == [("bkt", key)]
    step = json.loads(out)["scopes"][0]["scenarios"][0]["steps"][2]
    assert step["evidence"]["acts"][0]["vote"] is False and step["evidence_missing"] is None


@pytest.mark.parametrize("options, shown", [
    ([], " --report-dir reports"),
    (["--profile", "team dev", "--report-dir", "my reports"], " --profile 'team dev' --report-dir 'my reports'"),
], ids=["defaults", "profile-and-report-prefix-given"])
def test_explain_cloud_not_landed_hint_carries_cloud_locator_flags(monkeypatch, capsys, tmp_path, options, shown):
    """云端后端「判定明细尚未落地」给的 status 命令必带 --backend cloud --prefix 与 --region：照抄要能运行成功，
    否则落回本机后端、报「未找到 run」还把人引去查 --report-dir（方向指错）。prefix 与 region 取已解析的那个；命令行给的 profile 与
    报告前缀照样带上、值带空格时加引号，报告前缀是内建缺省时也带（ADR 0041 决策六「照抄的云端命令」一条）。"""
    from gherkai_core.model import JobState, RunState
    job = _explain_job()
    state = RunState(run_id="r", status=Status.PENDING,
                     jobs={job.scope_id: JobState(job.scope_id, Status.PENDING)})

    class _NothingLanded:
        def load_job_result(self, run_id, result_id):
            raise AssertionError("运行态里没有点名明细的 job，不该读判定存储")

    run_store = _explain_cloud_stores(None, state)[0]
    stub_backend_data_versions(monkeypatch)
    monkeypatch.setattr(m.compose, "build_cloud_stores",
                        lambda **kw: (run_store, _NothingLanded(), object()))
    monkeypatch.delenv("GHERKAI_CONFIG", raising=False)  # 项目配置文件不另给报告前缀
    monkeypatch.chdir(tmp_path)
    rc = m.main(["explain", "r", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", *options])
    err = capsys.readouterr().err
    assert rc == 0
    assert err.splitlines() == [f"判定明细尚未落地，可先用 gherkai status r --backend cloud --prefix vfy- --region us-east-1{shown} "
                                "--wait 等到终态"]


@pytest.mark.parametrize("scope", [None, "features/login.feature:6"], ids=["all-scopes", "one-scope"])
def test_explain_cloud_detail_read_failure_asks_only_for_object_read_permission(monkeypatch, capsys, scope):
    """云端读被点名的那一份失败（缺读对象的权限；没有列举权限时取一个不存在的键同样是拒绝访问）：点名与不点名 scope 都以退出码 2
    结束，说明只要求读桶里对象的权限，不提列举权限；判定存储只按运行态点名的标识取了那一份。"""
    from gherkai_core.model import JobState, RunState

    job = _explain_job()
    state = RunState(run_id="r", status=Status.FAILED, ended_at="t9",
                     jobs={job.scope_id: JobState(job.scope_id, Status.FAILED, claimed_at=_CLOUD_CLAIMED, result_id=_CLOUD_RESULT_ID)})

    class _Denied(Exception):
        pass

    reads: list[str] = []

    class _DeniedStore:
        def load_job_result(self, run_id, result_id):
            reads.append(result_id)
            raise _Denied("AccessDenied: GetObject")

    run_store = _explain_cloud_stores(None, state)[0]
    stub_backend_data_versions(monkeypatch)
    monkeypatch.setattr(m.compose, "build_cloud_stores", lambda **kw: (run_store, _DeniedStore(), object()))
    monkeypatch.setattr(m.compose, "is_botocore_error", lambda e: isinstance(e, _Denied))
    rc = m.main(["explain", "r", *([scope] if scope else []), "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1"])
    err = capsys.readouterr().err
    assert rc == 2 and "explain --backend cloud 读判定明细失败：需要读桶" in err and "里对象的权限" in err
    assert "列举" not in err and "AccessDenied" in err
    assert reads == [_CLOUD_RESULT_ID]


def test_explain_cloud_reads_the_whole_definition_and_lists_a_job_the_ending_write_ended(monkeypatch, capsys):
    """云端 explain 过了记录格式版本的闸之后读整份运行定义（取 jobs 对象），再读运行态（ADR 0042 决策四「数据来源」段）：由结束写结束的
    b（运行态里 aborted、没有点名明细、认领过）以 job 定义为骨架与有明细的 a 一起列出，按 scope_id 排序。"""
    from gherkai_core.model import JobResult, JobState, RunState

    a = _explain_job(scope_id="a")
    jr = JobResult(job=a, status=Status.PASSED)
    state = RunState(run_id="r", status=Status.ABORTED, ended_at="t9", jobs={
        "b": JobState("b", Status.ABORTED, claimed_at=_CLOUD_CLAIMED, message="执行它的进程已退出"),
        "a": JobState("a", Status.PASSED, claimed_at=_CLOUD_CLAIMED, result_id=_CLOUD_RESULT_ID)})
    stores = _explain_cloud_stores(jr, state)
    stores[0].reads.clear()
    stub_backend_data_versions(monkeypatch)
    monkeypatch.setattr(m.compose, "build_cloud_stores", lambda **kw: stores)
    _fix_now(monkeypatch)
    events = _CloudEvents(monkeypatch, {})
    rc = m.main(["explain", "r", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--json"])
    doc = json.loads(capsys.readouterr().out)
    assert rc == 0 and stores[0].reads == ["header", "definition", "state"] and events.asked == events.reads == [["b"]]
    assert [sc["scope_id"] for sc in doc["scopes"]] == ["a", "b"]
    b = doc["scopes"][1]
    assert (b["status"], b["message"], b["engine"], b["has_step_records"]) == ("aborted", "执行它的进程已退出", "novaact", False)
    assert all(st["record_missing"] for scen in b["scenarios"] for st in scen["steps"]) and len(b["scenarios"]) == 2


def test_explain_does_not_recover_or_point_at_worker_logs_for_a_job_that_never_started(monkeypatch, capsys):
    """运行态里没有认领时刻的 job 没有启动过 worker（ADR 0042 决策四「记录缺口的两种情形」条）：运行定义不可用时由 pending 记 error 的 b
    不从事件流补取、没有补取失败的提示，文本只给状态与说明、不指去看 worker 日志；认领过、被结束写记 aborted 的 c 照常补取，事件流里
    没有读到它的事件时写明原因并指去看 worker 日志。"""
    from gherkai_core.model import JobState, RunState

    state = RunState(run_id="r", status=Status.ERROR, ended_at="t9", jobs={
        "b": JobState("b", Status.ERROR, message="提交记录不完整"),
        "c": JobState("c", Status.ABORTED, claimed_at=_CLOUD_CLAIMED, message="已超过允许运行的时间")})
    asked: list = []

    def build_log(**kw):
        asked.append(kw["scope_ids"])
        return type("L", (), {"records": lambda self: []})()

    stub_backend_data_versions(monkeypatch)
    monkeypatch.setattr(m.compose, "build_cloud_stores", lambda **kw: _explain_cloud_stores(None, state))
    monkeypatch.setattr(m.compose, "build_cloud_event_log", build_log)
    _fix_now(monkeypatch)  # c 认领之后一小时：在事件保留期之内，读过事件流才给出「没有读到」这一句
    rc = m.main(["explain", "r", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--json"])
    b, c = json.loads(capsys.readouterr().out)["scopes"]
    assert rc == 0 and asked == [["c"]]
    assert (b["scope_id"], b["aborted_hint"], c["scope_id"]) == ("b", None, "c") and m._NO_EVENTS_FOR_SCOPE in c["aborted_hint"]
    rc = m.main(["explain", "r", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1"])
    part_b, part_c = capsys.readouterr().out.split("scope c ")
    assert rc == 0 and "判定：error  (提交记录不完整)" in part_b and "诊断细节见 worker 日志" not in part_b
    assert "诊断细节见 worker 日志" in part_c


@pytest.mark.parametrize("failure", ["access_denied", "missing"])
def test_explain_cloud_exits_2_without_a_partial_result_when_the_jobs_object_cannot_be_read(monkeypatch, capsys, failure):
    """取不到 jobs 对象时（最小权限下缺读对象的权限或缺键都是拒绝访问；部署方另授了列举权限时缺键得到「键不存在」）不论错误码都以
    退出码 2 结束、stdout 为空，不显示半份结果；说明与处置方取不到它时同一句（ADR 0042 决策四「数据来源」段，ADR 0030 决定六「jobs
    对象取不到时」一项）。读运行态与判定明细都不再发生。"""
    from gherkai_core.adapters.run_store.jobs_object import JobsObjectFailure, JobsObjectUnreadable
    from gherkai_core.model import JobResult, JobState, RunState

    job = _explain_job()
    state = RunState(run_id="r", status=Status.FAILED, ended_at="t9",
                     jobs={job.scope_id: JobState(job.scope_id, Status.FAILED, claimed_at=_CLOUD_CLAIMED, result_id=_CLOUD_RESULT_ID)})
    ref = "s3://vfy-artifacts/definitions/r/jobs-0123.json"
    error = JobsObjectUnreadable("r", ref, JobsObjectFailure(failure), "AccessDenied" if failure == "access_denied" else "NoSuchKey",
                                 "x")
    stores = _explain_cloud_stores(JobResult(job=job, status=Status.FAILED), state, meta_error=error)
    stores[0].reads.clear()

    class _Untouched:
        def load_job_result(self, run_id, result_id):
            raise AssertionError("取不到 jobs 对象时不读判定明细")

    stub_backend_data_versions(monkeypatch)
    monkeypatch.setattr(m.compose, "build_cloud_stores", lambda **kw: (stores[0], _Untouched(), object()))
    rc = m.main(["explain", "r", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--json"])
    cap = capsys.readouterr()
    assert (rc, cap.out) == (2, "") and stores[0].reads == ["header", "definition"]
    assert cap.err.strip() == (f"读取 run r 的记录失败：取不到这个 run 的提交记录里的 job 列表（{ref}）。本命令不能显示它；"
                               "请检查凭证、权限与 region 后重新执行；权限无误时，可能是这个 run 的提交记录已不完整。")


def test_explain_filter_to_unrecorded_step_does_not_fake_job_verdict_block(tmp_path, capsys):
    """--scenario/--step 筛到一个无记录的 step 时，「零 step 记录的 job 判定块」不能凭筛后视图误打：
    has_step_records 是 job 级事实、按未筛判定树算（ADR 0042 决策四）。"""
    root, run_id = _explain_run(tmp_path)
    rc, out, _ = _explain(capsys, root, run_id, "--scenario", "密码", "--step", "3")
    assert rc == 0 and "step 3  When 点击「退出」  无记录（未执行或未上报）" in out
    assert "诊断细节见 worker 日志" not in out and "判定：" not in out
    rc, out, _ = _explain(capsys, root, run_id, "--scenario", "密码", "--step", "3", "--json")
    doc = json.loads(out)
    assert doc["scopes"][0]["has_step_records"] is True
    assert [s["record_missing"] for s in doc["scopes"][0]["scenarios"][0]["steps"]] == [True]


def test_explain_to_dict_drops_unmatched_scopes_and_keeps_job_fact():
    """多 scope 下 --scenario 只命中其一：未命中的 scope 不产空壳条目（文本与 JSON 规则一致）；命中的 scope 的
    has_step_records 不随筛选变化。"""
    from gherkai_core.model import Job, JobResult, Scenario, ScenarioResult, Status as S, Step, StepResult
    from gherkai_cli import render
    j1 = _explain_job(scope_id="a.feature:6")
    j2 = Job(scope_id="b.feature:6", scope_name="b", engine="novaact",  # 与 a 无共同 scenario → 筛 :12 时整个未命中
             scenarios=(Scenario(id="features/other.feature:5", name="其它", steps=(Step(0, "Given", "x"),)),), timeout_s=300.0)
    jr1 = JobResult(job=j1, status=S.FAILED, scenarios=[ScenarioResult(
        scenario_id="features/login.feature:12", status=S.FAILED,
        steps=[StepResult(index=0, status=S.PASSED), StepResult(index=1, status=S.FAILED, message="x")])])
    jr2 = JobResult(job=j2, status=S.PASSED, scenarios=[ScenarioResult(
        scenario_id="features/other.feature:5", status=S.PASSED, steps=[StepResult(index=0, status=S.PASSED)])])
    reader = lambda refs: (None, "no_ref")
    # 全量：两个 scope 都在
    verdict = {"a.feature:6": "verdict", "b.feature:6": "verdict"}  # 两个都是有判定明细的 job
    full = render.explain_to_dict(run_id="r", status="failed", results=[jr1, jr2], evidence_reader=reader, session_sources=verdict)
    assert [s["scope_id"] for s in full["scopes"]] == ["a.feature:6", "b.feature:6"]
    assert all(s["has_step_records"] for s in full["scopes"])
    # 只命中 a 里的 scenario:12 且筛到无记录的 step 3 → b 整个不出现；a 的 has_step_records 仍 True
    doc = render.explain_to_dict(run_id="r", status="failed", results=[jr1, jr2], evidence_reader=reader, session_sources=verdict,
                                 scenario_ids={"features/login.feature:12"}, step_index=3)
    assert [s["scope_id"] for s in doc["scopes"]] == ["a.feature:6"]
    assert doc["scopes"][0]["has_step_records"] is True
    text = render.render_explain_text(doc)
    assert "诊断细节见 worker 日志" not in text and "b.feature:6" not in text


def test_explain_scenario_matcher_digits_are_line_numbers_only():
    """纯数字 / :数字 只当行号、不回落标题子串（与 run/plan 规则一致）；标题子串、id 全等照常。"""
    from gherkai_core.model import Scenario
    sc = Scenario(id="f.feature:12", name="重试3次后放行", steps=())
    hit = m._explain_scenario_matches
    assert hit(sc, ["3"]) is False          # 标题含 3，但 3 不是行号 → 不命中
    assert hit(sc, [":12"]) and hit(sc, ["12"]) and hit(sc, ["重试"]) and hit(sc, ["f.feature:12"])
    assert hit(sc, ["3", "重试"]) is True   # 或


def test_help_hides_internal_entry_points(capsys):
    """`gherkai --help` 不列内部入口：_reconcile / _tunnel_watch 是 submit 在后台启动的子进程入口，不供直接使用。
    argparse 对子命令传 help=SUPPRESS 会漏出「==SUPPRESS==」，故实现是「不传 help + 收窄 metavar」；本测试守住两条。"""
    import pytest

    with pytest.raises(SystemExit) as e:
        m.main(["--help"])
    assert e.value.code == 0
    out = capsys.readouterr().out
    assert "_reconcile" not in out and "_tunnel_watch" not in out and "SUPPRESS" not in out, out
    assert "submit" in out and "status" in out  # 公开命令仍在
    # 隐藏不等于禁用：内部入口照常可解析（submit 启动的后台进程靠它）
    with pytest.raises(SystemExit) as e2:
        m.main(["_reconcile", "--help"])
    assert e2.value.code == 0


def test_complete_definition_entry_points_run_the_pre_write_check(capsys):
    """两个填完入口（ADR 0048 决策 3）：没有设备请求的设备 job 在本机与云端入口都以退出码 2 被拒，校验在入口内部、调用方不另调。"""
    from types import SimpleNamespace

    from gherkai_cli import config as cfgmod
    from gherkai_cli import submission
    from gherkai_core.model import Job, Scenario, Step, Target

    scs = (Scenario(id="f:1", name="n", steps=(Step(0, "When", "x"),)),)
    device = Job(scope_id="d", scope_name="d", engine="midscene", scenarios=scs, timeout_s=1500.0, target=Target(device="android", ui_kind="web"))
    args = SimpleNamespace(region=None, profile=None, project_config=cfgmod.NO_CONFIG)
    assert submission.complete_local_definition(args, submission.Prepared(jobs=[device], steps_dir=None)) == 2
    assert "设备请求" in capsys.readouterr().err
    assert submission.complete_cloud_definition(args, None, submission.Prepared(jobs=[device], steps_dir=None), [device]) == 2
    assert "设备请求" in capsys.readouterr().err


def test_plan_marks_hit_without_handle_on_scope_target_as_ai(tmp_path, monkeypatch, capsys):
    """命中了确定性 step、但它在该 scope 的目标上没有实现（句柄声明与 worker 支持的交集不含该目标，ADR 0049 决策 3、6；0050 决策 1）：
    plan 不标「确定性」、--json 里 deterministic 为 null、stderr 说明将由 AI 执行；同引擎里在该目标上有实现的 step 照常标注。"""
    def fake_match(engine, items, *, cli_version, steps_dir=None):
        return [({"pattern": "设备专用", "description": "只有设备句柄"} if "设备专用" in it["text"]
                 else {"pattern": "p", "description": "URL 断言"} if "页面地址" in it["text"] else None) for it in items]

    def fake_caps(engine, *, steps_dir=None, **kw):
        return {"schema_version": 2, "engine": engine, "min_grace_s": 0, "model_id": "m",
                "targets": [{"device": "desktop", "ui_kinds": ["web"]}],
                "deterministic_steps": [
                    {"pattern": "设备专用", "description": "只有设备句柄", "example": "e", "keywords": ["Given", "When", "Then"],
                     "targets": [{"device": "android", "ui_kinds": ["app"]}]},
                    {"pattern": "p", "description": "URL 断言", "example": "e", "keywords": ["Given", "When", "Then"],
                     "targets": [{"device": "desktop", "ui_kinds": ["web"]}]}]}

    monkeypatch.setattr(m.compose, "match_deterministic", fake_match)
    monkeypatch.setattr(m.compose, "query_capabilities", fake_caps)
    f = tmp_path / "d.feature"
    f.write_text('Feature: d\n  Scenario: s\n    When 设备专用 x\n    Then 页面地址匹配 "x"\n', encoding="utf-8")
    assert m.main(["plan", str(f)]) == 0
    captured = capsys.readouterr()
    assert "← 确定性: URL 断言" in captured.out and captured.out.count("← 确定性") == 1
    assert "设备专用" in captured.err and "由 AI 执行" in captured.err
    assert "在桌面网页上没有实现" in captured.err  # 点名的是这个 scope 的目标（没有声明设备的 scope 是桌面网页）
    assert m.main(["plan", str(f), "--json"]) == 0
    steps = json.loads(capsys.readouterr().out)["jobs"][0]["scenarios"][0]["steps"]
    assert steps[0]["deterministic"] is None and steps[1]["deterministic"] == {"pattern": "p", "description": "URL 断言"}


def test_plan_degrades_target_check_with_a_note_when_capabilities_unavailable(tmp_path, monkeypatch, capsys):
    """能力自述超时（取不到）时按目标核对那一步降级（命中仍标确定性），stderr 有降级提示而不是静默；match 查询照发。取不到这一结果
    在本次 plan 内复用：自述只问一次，标注阶段不再重问（ADR 0036 决策 4）。标准输出解析出的整棵树与整个标准错误逐字比；经真实 worker
    子进程走到这一路的情形（自述超时、输出不是 JSON，匹配查询由本仓库的 Nova worker 回答）见 test_engine_availability.py。"""
    monkeypatch.setattr(m.compose, "match_deterministic",
                        lambda engine, items, *, cli_version, steps_dir=None: [({"pattern": "p", "description": "URL 断言"} if "页面地址" in it["text"] else None) for it in items])
    asked: list[str] = []

    def boom(engine, *, steps_dir=None, **kw):
        asked.append(engine)
        raise compose.WorkerUnavailableError(engine, f"引擎 {engine} 的能力自述超时（60s）")  # compose 给超时的写法

    monkeypatch.setattr(m.compose, "query_capabilities", boom)
    feat = _det_feature(tmp_path)
    got = cli_exit(capsys, ["plan", str(feat)])
    tree = Tree([(0, "plan（用例预检，未执行）  1 job(scope)  ·  1 scenario  ·  远程访问会话 0  ·  default_engine=novaact"),
                 (1, f"job scope='{feat}:2' (name='s') engine=novaact target=desktop/web"), (2, f"scenario '{feat}:2'  (2 step)"),
                 (3, '[0] When "做点啥"'), (3, '[1] Then 页面地址匹配 "x"  ← 确定性: URL 断言')])
    assert (got.code, parse_output(got.out), got.err, asked) == (
        0, [tree], "（标注降级）引擎 novaact 的能力自述取不到，命中的确定性 step 不按 scope 目标核对、一律标为确定性：引擎 novaact 的能力自述"
                   "超时（60s）\n", ["novaact"])


# ---- 使用方中断（ADR 0024 终止契约「使用方中断」条；退出码见 ADR 0031 决定五）----

def _interrupting_schedule_factory(signum, acted: bool = True):
    """假 schedule：在等待 job 的位置模拟使用方中断——向本进程发 signum（CLI 装的只置标志的处理器把它记下来），
    断言 opts.interrupt() 轮询到级别 1；acted 时像真 schedule 一样回调 on_interrupt(1) 并把 job 判 aborted。"""
    import signal as _signal

    def fake_schedule(run_meta, engines, sink, opts=None, on_job_complete=None, on_event=None):
        _signal.raise_signal(signum)
        assert opts.interrupt() == 1, "CLI 装的处理器应把一次信号记成级别 1"
        status = Status.ABORTED if acted else Status.PASSED
        if acted:
            opts.on_interrupt(1)
        results = []
        for j in run_meta.jobs:
            jr = JobResult(job=j, status=status)
            results.append(jr)
            if on_job_complete is not None:
                on_job_complete(jr)
        return _execution(run_meta, results)

    return fake_schedule


@pytest.mark.parametrize(("signum", "rc"), [(__import__("signal").SIGINT, 130), (__import__("signal").SIGTERM, 143)])
def test_run_interrupted_exits_by_signal_prints_hint_and_restores_handlers(tmp_path, monkeypatch, capsys, signum, rc):
    import signal as _signal

    monkeypatch.setattr(m, "schedule", _interrupting_schedule_factory(signum))
    before = (_signal.getsignal(_signal.SIGINT), _signal.getsignal(_signal.SIGTERM))
    code = m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(tmp_path / "reports")])
    assert code == rc  # 128 + 信号号，不按判定
    err = capsys.readouterr().err
    assert "正在停止 worker 并释放会话" in err
    assert "再按一次 Ctrl-C" in err and "继续计费" in err and "释放宽限为" in err  # 首次中断提示：可以再按、但会话可能释放不掉
    assert (_signal.getsignal(_signal.SIGINT), _signal.getsignal(_signal.SIGTERM)) == before  # 处理器已还原


def test_run_interrupt_not_acted_on_exits_by_verdict(tmp_path, monkeypatch, capsys):
    """中断到达时 schedule 已没有可处置的 job（on_interrupt 未被调）：退出码按判定给、不打中断提示。"""
    import signal as _signal

    monkeypatch.setattr(m, "schedule", _interrupting_schedule_factory(_signal.SIGINT, acted=False))
    code = m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(tmp_path / "reports")])
    assert code == 0
    assert "收到中断信号" not in capsys.readouterr().err


def test_run_second_interrupt_prints_release_warning(tmp_path, monkeypatch, capsys):
    """再次中断（级别 2）：提示会话可能未释放、到 AWS 控制台核对（设备目标看 Device Farm，桌面目标看 AgentCore）。"""
    import signal as _signal

    def fake_schedule(run_meta, engines, sink, opts=None, on_job_complete=None, on_event=None):
        _signal.raise_signal(_signal.SIGINT)
        _signal.raise_signal(_signal.SIGINT)
        assert opts.interrupt() == 2
        opts.on_interrupt(1)
        opts.on_interrupt(2)
        return _execution(run_meta, [], stopped_by="interrupt")  # 一个 job 都没有启动：由中断那一行的结束写记 skipped

    monkeypatch.setattr(m, "schedule", fake_schedule)
    code = m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(tmp_path / "reports")])
    assert code == 130
    err = capsys.readouterr().err
    assert "会话可能未释放" in err and "Device Farm" in err and "AgentCore" in err


def test_interrupt_prompts_by_level():
    """两级提示：首次说宽限秒数与「再按一次 Ctrl-C 会立即结束 worker」，第二级说立即结束 worker 并指向控制台核对两类会话。"""
    first = m._interrupt_prompt(1, grace=63.5)
    assert "释放宽限为 63.5 秒" in first and "再按一次 Ctrl-C" in first and "继续计费" in first
    second = m._interrupt_prompt(2, grace=63.5)
    assert second.startswith("再次收到中断信号，立即结束 worker") and "Device Farm" in second and "AgentCore" in second


# ---- 零 scenario 批（ADR 0041 决策一）----

@pytest.mark.parametrize("cmd", ["plan", "run", "submit"])
def test_zero_scenario_batch_is_rejected_with_exit_2(tmp_path, cmd, monkeypatch, capsys):
    """不加筛选、plan 产出零个 job 的批（只有 Feature 头）与筛空一样以退出码 2 拒绝：消息点名文件，run 不进入执行、
    submit 不落 run 记录——零 job 的 run 判 passed、退出码 0 是空洞的成功。"""
    import subprocess

    feat = tmp_path / "empty.feature"
    feat.write_text("Feature: 只有标题\n", encoding="utf-8")
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("零 scenario 批不该进入执行"))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("零 scenario 批不该起后台推进进程"))
    reports = tmp_path / "reports"
    argv = [cmd, str(feat)] + ([] if cmd == "plan" else ["--report-dir", str(reports)])
    assert m.main(argv) == 2
    err = capsys.readouterr().err
    assert "没有可执行的 scenario" in err and str(feat) in err
    assert not reports.exists()


# ---- plan 预告确定性 step 的运行期前提（ADR 0048 决策 6、ADR 0049 决策 6）----

def test_plan_shows_step_requires_only_on_targets_that_declare_it(tmp_path, monkeypatch, capsys):
    """命中条目在该 scope 目标上带运行期前提：设备网页目标的文本标注追加前提说明、--json 的 deterministic 带 requires；
    同一条 step 在桌面网页与设备应用目标上没有前提，输出不变（不带 requires 键）。"""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "app.apk").write_bytes(b"x")  # plan 只核对安装包存在
    (tmp_path / "gherkai.toml").write_text("[apps.wiki]\nandroid = { file = 'app.apk', package = 'org.wikipedia' }\n",
                                           encoding="utf-8")

    def fake_caps(engine, *, steps_dir=None, **kw):
        return {"schema_version": 2, "engine": engine, "min_grace_s": 0, "model_id": "m",
                "targets": [{"device": "desktop", "ui_kinds": ["web"]}, {"device": "android", "ui_kinds": ["web", "app"]}],
                "deterministic_steps": [
                    {"pattern": "p", "description": "URL 断言", "example": "e", "keywords": ["Given", "When", "Then"],
                     "targets": [{"device": "desktop", "ui_kinds": ["web"]},
                                 {"device": "android", "ui_kinds": ["app"]},
                                 {"device": "android", "ui_kinds": ["web"], "requires": ["web_context"]}]}]}

    monkeypatch.setattr(m.compose, "match_deterministic",
                        lambda engine, items, *, cli_version, steps_dir=None: [({"pattern": "p", "description": "URL 断言"}
                                                                if "页面地址" in it["text"] else None) for it in items])
    monkeypatch.setattr(m.compose, "query_capabilities", fake_caps)
    note = "（需要网页上下文；设备不提供时记为错误）"
    cases = [("", False), ("@device:android\n", True), ("@device:android @app:wiki\n", False)]
    for i, (tags, has_requires) in enumerate(cases):
        f = tmp_path / f"t{i}.feature"
        f.write_text(f'{tags}Feature: d\n  Scenario: s\n    Then 页面地址匹配 "x"\n', encoding="utf-8")
        assert m.main(["plan", str(f)]) == 0
        out = capsys.readouterr().out
        assert "← 确定性: URL 断言" in out and (note in out) is has_requires, tags
        assert m.main(["plan", str(f), "--json"]) == 0
        det = json.loads(capsys.readouterr().out)["jobs"][0]["scenarios"][0]["steps"][0]["deterministic"]
        expected = {"pattern": "p", "description": "URL 断言"}
        assert det == ({**expected, "requires": ["web_context"]} if has_requires else expected), tags


# ---- AWS 身份解析失败（ADR 0030 决定七：凭证与 region 不可用以退出码 2 结束、不冒 traceback）----

_NO_SUCH_PROFILE = "gherkai-no-such-profile"


def _no_such_profile_env(tmp_path, monkeypatch) -> None:
    """profile 名不存在、region 不从任何来源给出：解析 region 时要读这个 profile 的配置，boto3 在构造期抛 ProfileNotFound。
    AWS 配置指向空文件（不读本机真实的 ~/.aws），工作目录换到 tmp（不读仓库里的 gherkai.toml）。"""
    for k in ("AWS_REGION", "AWS_DEFAULT_REGION", "AWS_PROFILE", "AWS_DEFAULT_PROFILE", "GHERKAI_CONFIG"):
        monkeypatch.delenv(k, raising=False)
    empty = tmp_path / "aws-empty"
    empty.write_text("", encoding="utf-8")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(empty))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(empty))
    monkeypatch.chdir(tmp_path)


def _assert_identity_error(capsys) -> None:
    err = capsys.readouterr().err
    assert "AWS 身份不可用" in err and _NO_SUCH_PROFILE in err and "Traceback" not in err


def test_missing_profile_exits_2_before_side_effects_on_run_and_local_submit(tmp_path, monkeypatch, capsys):
    """run 与本机 submit：profile 读不出来时在起隧道、上传与落库之前以退出码 2 结束，submit 不留没有推进进程的 run 记录。"""
    import subprocess

    _no_such_profile_env(tmp_path, monkeypatch)
    feat = _write_feature(tmp_path)
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("身份解析失败不该进入执行"))
    monkeypatch.setattr(m, "_setup_tunnel", lambda *a, **k: pytest.fail("身份解析失败不该起隧道"))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("身份解析失败不该起后台推进进程"))
    reports = tmp_path / "reports"
    assert m.main(["run", str(feat), "--report-dir", str(reports), "--profile", _NO_SUCH_PROFILE]) == 2
    _assert_identity_error(capsys)
    assert m.main(["submit", str(feat), "--report-dir", str(reports), "--profile", _NO_SUCH_PROFILE]) == 2
    _assert_identity_error(capsys)
    assert not reports.exists()


@pytest.mark.parametrize("cmd", ["status", "explain"])
def test_missing_profile_exits_2_on_cloud_queries(tmp_path, cmd, monkeypatch, capsys):
    _no_such_profile_env(tmp_path, monkeypatch)
    monkeypatch.setattr(m, "_cloud_data_versions_gate", lambda *a, **k: pytest.fail("身份解析失败不该读云端"))
    assert m.main([cmd, "r1", "--backend", "cloud", "--profile", _NO_SUCH_PROFILE]) == 2
    _assert_identity_error(capsys)


def test_missing_profile_exits_2_on_cloud_submit_before_any_cloud_read(tmp_path, monkeypatch, capsys):
    """云端 submit 在数据版本比对之前以退出码 2 结束。本机 status（含 --wait）不解析身份，见 test_settle_runs 里的同名用例。"""
    _no_such_profile_env(tmp_path, monkeypatch)
    monkeypatch.setattr(m, "_cloud_data_versions_gate", lambda *a, **k: pytest.fail("身份解析失败不该读云端"))
    assert m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud", "--profile", _NO_SUCH_PROFILE]) == 2
    _assert_identity_error(capsys)


# ---- 打给使用方照抄执行的 status 命令（ADR 0042 决策四）----

def test_status_hints_quote_report_dir_with_spaces(tmp_path, monkeypatch, capsys, inline_children, advanced):
    """submit 的查进度提示、explain 的 --wait 提示与记录写下之后准备执行用的文件失败时给出的 settle-runs 整条命令都对 --report-dir 加
    shell 引号：项目路径带空格时，shlex 切回来的 --report-dir 与原路径相等，命令能原样粘贴执行。"""
    import shlex
    import sqlite3

    from gherkai_core.adapters import event_log

    reports = tmp_path / "My Project" / "reports"
    assert m.main(["submit", str(_write_feature(tmp_path)), "--report-dir", str(reports)]) == 0
    inline_children.settle()
    cap = capsys.readouterr()
    run_id = cap.out.strip()
    hints = [("status", run_id, re.search(r"查进度：(gherkai status .*)$", cap.err, re.M).group(1))]
    assert m.main(["explain", run_id, "--report-dir", str(reports)]) == 0
    hints.append(("status", run_id, re.search(r"可先用 (gherkai status .*? --wait) 等到终态", capsys.readouterr().err).group(1)))

    def broken_event_log(path):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(event_log, "SqliteEventLog", broken_event_log)
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("准备执行用的文件失败时不该开始执行"))
    assert m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(reports)]) == 2
    err = capsys.readouterr().err
    failed = re.search(r"run (\S+) 的记录已经写下", err).group(1)
    hints.append(("settle-runs", failed, re.search(r"再用 (gherkai settle-runs .*?) 把这个 run 记为已结束", err).group(1)))
    for verb, rid, hint in hints:
        argv = shlex.split(hint)
        assert argv[:3] == ["gherkai", verb, rid], hint
        assert argv[argv.index("--report-dir") + 1] == str(reports), hint


# ---- list-runs ----

# 用例里本机的发行版本，也是 `_seed_run` 默认写进提交记录头的写出版本。只作事实：进 --json 顶层的 cli_version 与表格上方讲记录格式
# 不同的那一句，不参与判断哪一行能不能查看
_LR_CLI = "1.5.0"
# 人读表格上方的两种说明（本机的发行版本取 `_LR_CLI`）与没有提示列时的表头
_LR_NOTE_OTHER = "本机 gherkai 1.5.0 读写的 run 记录格式版本是 2；记录格式版本与之不同的 run，本机的 gherkai 不能查看细节或处置。"
_LR_NOTE_UNKNOWN = "标为记录格式未知的 run，它的提交记录不存在或读不出，能否查看与处置以 status 与 settle-runs 给出的为准。"
_LR_HEADER = ["run_id", "状态", "开始（本地）", "结束（本地）", "已运行", "允许运行至（本地）", "job", "版本"]


def _seed_run(root: Path, run_id: str, status, job_statuses=(), *, detached: bool = False, cli_version: "str | None" = _LR_CLI,
              started_at: str = "2026-11-10T08:00:00+00:00", ended_at: "str | None" = None, message: "str | None" = None) -> None:
    """用真 LocalRunStore 在 root 下写一个 run（run_meta.json 头带写出版本，run_state.json 按 detached 带标记）。生命期锁交给
    这个用例的持有者（conftest 的 `lock_holder`），用例结束时放开。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore
    from gherkai_core.model import Job, JobState, RunMeta, RunState, Scenario, Step

    jobs = {f"f.feature:{i}": JobState(f"f.feature:{i}", s) for i, s in enumerate(job_statuses)}
    # 运行定义至少要有一个 job（建 run 的入口拒绝没有 job 的运行定义）；列举只读运行态里的 job，不看这里的定义
    defined = tuple(Job(scope_id=sid, scope_name=sid, engine="novaact", timeout_s=300.0,
                        scenarios=(Scenario(id=sid, name="s", steps=(Step(index=0, keyword="Given", text="x"),)),))
                    for sid in (jobs or {"f.feature:0": None}))
    LocalRunStore(root, detached=detached, lock_holder=compose.process_lock_holder()).create_run(
        RunMeta(run_id=run_id, created_at=started_at, jobs=defined, cli_version=cli_version, deadline_at="2026-01-01T01:00:00+00:00",
                worker_protocol_version=WORKER_PROTOCOL_VERSION),
        RunState(run_id=run_id, status=status, jobs=jobs, started_at=started_at, ended_at=ended_at, message=message))


def _seed_raw_run_state(root: Path, run_id: str, text: str) -> None:
    """只写一份原样的 run_state.json（损坏的、或 run 级状态不在七个取值之内的），不写 run_meta.json。"""
    (root / run_id).mkdir(parents=True, exist_ok=True)
    (root / run_id / "run_state.json").write_text(text, encoding="utf-8")


def _seed_listing_fixture(root: Path) -> None:
    """三个终态、两个未结束（一个 submit 的、一个前台的）、一个运行态损坏、一个 run 级状态不在七个取值之内、一个不是 run 的目录。"""
    S = Status
    _seed_run(root, "20261110T080000Z-a00001", S.PASSED, [S.PASSED, S.PASSED], ended_at="2026-11-10T08:05:00+00:00")
    _seed_run(root, "20261110T090000Z-a00002", S.FAILED, [S.PASSED, S.FAILED], ended_at="2026-11-10T09:05:00Z",
              cli_version="1.4.0")
    _seed_run(root, "20261110T100000Z-a00003", S.ERROR, [S.PENDING], detached=True, ended_at="2026-11-10T10:00:05+00:00",
              message="提交记录不完整", cli_version=None)
    _seed_run(root, "20261110T070000Z-b00001", S.PENDING, [S.PENDING], detached=True)
    _seed_run(root, "20261110T060000Z-b00002", S.RUNNING, [S.RUNNING, S.PENDING])
    _seed_raw_run_state(root, "20261110T050000Z-c00001", "{broken")
    _seed_raw_run_state(root, "20261110T040000Z-c00002",
                        json.dumps({"run_id": "20261110T040000Z-c00002", "status": "paused", "jobs": []}))
    (root / "20261110T030000Z-d00001").mkdir()  # 没有 run_state.json：不是 run 目录，跳过


def _list_runs_json(capsys, *argv) -> dict:
    assert m.main(["list-runs", *argv, "--json"]) == 0, capsys.readouterr().err
    return json.loads(capsys.readouterr().out)


def _table_row(out: str, run_id: str) -> list[str]:
    """人读表格里 run_id 所在那一行的各格（去掉框线与两侧空白）。"""
    line = next(ln for ln in out.splitlines() if run_id in ln)
    return [c.strip() for c in line.split("│")[1:-1]]


def test_list_runs_local_default_lists_all_ongoing_and_newest_finished_first(tmp_path, monkeypatch, capsys):
    """默认清单：全部未结束的 run、最近 N 条已结束的 run（按 run_id 即创建时间，不按结束时间），run 级状态读不出的找到即列出、不占 N 的
    名额，整体按 run_id 降序；没有 run_state.json 的目录不列。"""
    monkeypatch.setattr(m, "_installed_version", lambda: _LR_CLI)
    root = tmp_path / "reports"
    _seed_listing_fixture(root)
    # 早创建、晚结束：在已结束的 run 里创建得最早，结束得最晚
    _seed_run(root, "20261110T075000Z-a00000", Status.PASSED, [Status.PASSED], started_at="2026-11-10T07:50:00+00:00",
              ended_at="2026-11-10T12:00:00+00:00")
    doc = _list_runs_json(capsys, "--report-dir", str(root))
    assert [r["run_id"] for r in doc["runs"]] == [
        "20261110T100000Z-a00003", "20261110T090000Z-a00002", "20261110T080000Z-a00001", "20261110T075000Z-a00000",
        "20261110T070000Z-b00001", "20261110T060000Z-b00002", "20261110T050000Z-c00001", "20261110T040000Z-c00002"]
    # --limit 只约束已结束的部分，按创建时间取最近的：留下 a00003、a00002，结束得最晚的 a00000 不在其中
    doc = _list_runs_json(capsys, "--report-dir", str(root), "--limit", "2")
    assert [r["run_id"] for r in doc["runs"]] == [
        "20261110T100000Z-a00003", "20261110T090000Z-a00002", "20261110T070000Z-b00001", "20261110T060000Z-b00002",
        "20261110T050000Z-c00001", "20261110T040000Z-c00002"]


def test_list_runs_local_limit_does_not_cut_ongoing_runs(tmp_path, monkeypatch, capsys):
    """未结束的 run 多于 --limit 时全部列出：--limit 只截已结束的部分（夹具里未结束的有两条，--limit 1）。"""
    monkeypatch.setattr(m, "_installed_version", lambda: _LR_CLI)
    root = tmp_path / "reports"
    _seed_listing_fixture(root)
    doc = _list_runs_json(capsys, "--report-dir", str(root), "--limit", "1")
    assert [r["run_id"] for r in doc["runs"]] == [
        "20261110T100000Z-a00003", "20261110T070000Z-b00001", "20261110T060000Z-b00002",
        "20261110T050000Z-c00001", "20261110T040000Z-c00002"]


def test_list_runs_local_status_filter_keeps_unreadable_rows_and_limit_only_on_finished(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(m, "_installed_version", lambda: _LR_CLI)
    root = tmp_path / "reports"
    _seed_listing_fixture(root)
    doc = _list_runs_json(capsys, "--report-dir", str(root), "--status", "running", "--status", "failed")
    assert [(r["run_id"], r.get("status")) for r in doc["runs"]] == [
        ("20261110T090000Z-a00002", "failed"), ("20261110T060000Z-b00002", "running"),
        ("20261110T050000Z-c00001", None), ("20261110T040000Z-c00002", None)]
    doc = _list_runs_json(capsys, "--report-dir", str(root), "--status", "passed", "--status", "failed", "--status", "error",
                          "--limit", "2")
    assert [r["run_id"] for r in doc["runs"] if not r.get("unreadable")] == [
        "20261110T100000Z-a00003", "20261110T090000Z-a00002"]


@pytest.mark.parametrize("release", [_LR_CLI, None])
def test_list_runs_local_json_shape_and_version_keys(release, tmp_path, monkeypatch, capsys):
    """在某目录下以相对路径列出：顶层恰为所查的落点（解析后的绝对路径）、执行这次清单的发行版本 cli_version（取不到为 null，例如未装成
    包）、本机的 run 记录格式版本与 runs。每项的键按出现条件给出，cli_version（写出这个 run 的发行版本，读不到为 null）与
    run_record_format_version（这个 run 的记录格式版本，头读不到为 null）恒有，无法读取的项同样带，不随执行这次清单的发行版本变化。
    退出码 0、标准错误为空；文档按值连同类型比。发行版本定在包元数据这一层，取不到的一格即 gherkai 没有装成包。"""
    installed_as(monkeypatch, release)
    monkeypatch.chdir(tmp_path)
    _seed_listing_fixture(tmp_path / "reports")
    got = cli_exit(capsys, ["list-runs", "--report-dir", "reports", "--json"])
    started, deadline = "2026-11-10T08:00:00+00:00", "2026-01-01T01:00:00+00:00"  # 期限取自提交记录
    assert (got.code, _typed(json_doc(got.out)), got.err) == (0, _typed({
        "backend": "local", "report_dir": str((tmp_path / "reports").resolve()), "cli_version": release,
        "run_record_format_version": 2, "runs": [
            {"run_id": "20261110T100000Z-a00003", "status": "error", "started_at": started, "ended_at": "2026-11-10T10:00:05+00:00",
             "message": "提交记录不完整", "job_counts": {"pending": 1}, "deadline_at": deadline, "detached": True, "cli_version": None,
             "run_record_format_version": 2},
            # 写出版本与本机的发行版本不同、记录格式相同：只是事实，项的形态与本机写出的相同
            {"run_id": "20261110T090000Z-a00002", "status": "failed", "started_at": started, "ended_at": "2026-11-10T09:05:00Z",
             "job_counts": {"passed": 1, "failed": 1}, "deadline_at": deadline, "detached": False, "cli_version": "1.4.0",
             "run_record_format_version": 2},
            {"run_id": "20261110T080000Z-a00001", "status": "passed", "started_at": started, "ended_at": "2026-11-10T08:05:00+00:00",
             "job_counts": {"passed": 2}, "deadline_at": deadline, "detached": False, "cli_version": "1.5.0",
             "run_record_format_version": 2},
            {"run_id": "20261110T070000Z-b00001", "status": "pending", "started_at": started, "job_counts": {"pending": 1},
             "deadline_at": deadline, "detached": True, "cli_version": "1.5.0", "run_record_format_version": 2},
            {"run_id": "20261110T060000Z-b00002", "status": "running", "started_at": started, "job_counts": {"pending": 1, "running": 1},
             "deadline_at": deadline, "detached": False, "cli_version": "1.5.0", "run_record_format_version": 2},
            # 运行态解析不了的项只有 run_id、unreadable 与两个版本键（没有 run_meta.json：两者都读不到）
            {"run_id": "20261110T050000Z-c00001", "unreadable": True, "cli_version": None, "run_record_format_version": None},
            {"run_id": "20261110T040000Z-c00002", "unreadable": True, "cli_version": None, "run_record_format_version": None},
        ]}), "")


def test_list_runs_local_wrongly_typed_fields_are_unreadable_rows_and_unknown_versions(tmp_path, monkeypatch, capsys, request):
    """运行态里清单要输出的字段类型不对（起始时刻是数字、run 级 message 是对象、job 状态值不合法）列为无法读取；别的格式写出而写出
    版本是数字的行只经公共部分读：版本列显示「未知」接它的记录格式、机读为 null，不带后台执行标记与期限。--json 不带出非字符串的值，
    人读表格照常输出，两种形态都退出码 0、标准错误为空；--json 的文档按值连同类型比。"""
    monkeypatch.setattr(m, "_installed_version", lambda: _LR_CLI)
    import time as _time
    monkeypatch.setenv("TZ", "Asia/Shanghai")  # 时刻按本机时区显示：钉在 UTC+8
    _time.tzset()
    request.addfinalizer(lambda: (monkeypatch.undo(), _time.tzset()))
    root = tmp_path / "reports"
    bad_states = {"20261110T080000Z-e00001": {"started_at": 1731225600},
                  "20261110T080000Z-e00002": {"message": {"text": "m"}},
                  "20261110T080000Z-e00003": {"jobs": [{"scope_id": "s", "status": 3}]}}
    for run_id, bad in bad_states.items():
        _seed_raw_run_state(root, run_id, json.dumps({"run_id": run_id, "status": "passed", "jobs": [], **bad}))
    numeric_other = "20261110T090000Z-e00005"
    _seed_run(root, numeric_other, Status.PASSED, [Status.PASSED], detached=True, ended_at="2026-11-10T09:05:00+00:00")
    _rewrite_record_format(root, numeric_other, 1, 17)
    bad_ids = ["20261110T080000Z-e00003", "20261110T080000Z-e00002", "20261110T080000Z-e00001"]

    got = cli_exit(capsys, ["list-runs", "--report-dir", str(root), "--json"])
    assert (got.code, _typed(json_doc(got.out)), got.err) == (0, _typed({
        "backend": "local", "report_dir": str(root.resolve()), "cli_version": "1.5.0", "run_record_format_version": 2, "runs": [
            {"run_id": numeric_other, "status": "passed", "started_at": "2026-11-10T08:00:00+00:00",
             "ended_at": "2026-11-10T09:05:00+00:00", "job_counts": {"passed": 1}, "cli_version": None, "run_record_format_version": 1},
            *({"run_id": run_id, "unreadable": True, "cli_version": None, "run_record_format_version": None} for run_id in bad_ids),
        ]}), "")
    got = cli_exit(capsys, ["list-runs", "--report-dir", str(root)])
    # 没有提交记录的行标为记录格式未知；没有任何提示：提示列不出现
    assert (got.code, parse_output(got.out), got.err) == (0, [_LR_NOTE_OTHER, _LR_NOTE_UNKNOWN, Table(_LR_HEADER, [
        [numeric_other, "passed", "2026-11-10 16:00:00", "2026-11-10 17:05:00", "1h05m", "-", "1", "未知（记录格式 1）"],
        *([run_id, "无法读取（记录格式未知）", "-", "-", "-", "-", "-", "未知（记录格式未知）"] for run_id in bad_ids),
    ])], "")


def test_list_runs_local_text_table_marks_version_and_unreadable(tmp_path, monkeypatch, capsys, request):
    monkeypatch.setattr(m, "_installed_version", lambda: _LR_CLI)
    # 时刻列换算到本机时区显示：把本机时区钉在 UTC+8，断言才不随执行测试的机器变化
    import time as _time
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    _time.tzset()
    request.addfinalizer(lambda: (monkeypatch.undo(), _time.tzset()))
    root = tmp_path / "reports"
    _seed_listing_fixture(root)
    # 夹具的期限是 2026-01-01T01:00:00Z：钉住墙钟在它加 300 秒之后，未结束的 run 都给期限提示
    from datetime import datetime, timezone
    monkeypatch.setattr(m.compose, "now", lambda: datetime(2026, 11, 10, 12, tzinfo=timezone.utc))
    got = cli_exit(capsys, ["list-runs", "--report-dir", str(root)])
    overdue = "已超过允许运行的时间（可用 settle-runs 或 status --wait 记为已结束）"
    until = "2026-01-01 09:00:00"
    # 夹具里只有没有提交记录的两行标出记录格式（记录格式未知）：表格上方只有讲这种行的一句。时刻换算到本机时区（UTC 08:00 → 本机 16:00）。
    # 已结束的 run「已运行」是总时长，未结束的是到现在（开始于 UTC 08:00，现在 UTC 12:00），括注已超过期限多久。job 的状态都与 run 的
    # 状态相同时只给总数，有不同的（含只有一种而与 run 不同的）括注各状态的个数。写出版本与本机不同而记录格式相同：只给版本串、不加
    # 标注。后台执行标记只作描述：未结束而已过期限加 300 秒的前台 run 与 submit 的 run 给同一句期限提示，已结束的不给。没有
    # run_state.json 的 d00001 不列
    assert (got.code, parse_output(got.out), got.err) == (0, [_LR_NOTE_UNKNOWN, Table([*_LR_HEADER, "提示"], [
        ["20261110T100000Z-a00003", "error", "2026-11-10 16:00:00", "2026-11-10 18:00:05", "2h00m", until, "1（pending 1）", "未知",
         "提交记录不完整"],
        ["20261110T090000Z-a00002", "failed", "2026-11-10 16:00:00", "2026-11-10 17:05:00", "1h05m", until, "2（passed 1 · failed 1）",
         "1.4.0", ""],
        ["20261110T080000Z-a00001", "passed", "2026-11-10 16:00:00", "2026-11-10 16:05:00", "5m00s", until, "2", "1.5.0", ""],
        ["20261110T070000Z-b00001", "pending", "2026-11-10 16:00:00", "-", "4h00m（超过期限 313d11h）", until, "1", "1.5.0", overdue],
        ["20261110T060000Z-b00002", "running", "2026-11-10 16:00:00", "-", "4h00m（超过期限 313d11h）", until,
         "2（pending 1 · running 1）", "1.5.0", overdue],
        ["20261110T050000Z-c00001", "无法读取（记录格式未知）", "-", "-", "-", "-", "-", "未知（记录格式未知）", ""],
        ["20261110T040000Z-c00002", "无法读取（记录格式未知）", "-", "-", "-", "-", "-", "未知（记录格式未知）", ""],
    ])], "")


@pytest.mark.parametrize("case", list(_NON_STANDARD_STATE))
def test_list_runs_lists_a_run_whose_state_is_not_standard_json_as_unreadable(case, tmp_path, monkeypatch, capsys):
    """一个已结束（passed）的 run 的运行态里一个不认识的键按标准 JSON 读不成：list-runs 与运行态损坏同一种列法，两种形态都以 0 结束、
    标准错误为空。--json 的整份文档里那一项只有 run_id、unreadable 与两个版本键（提交记录读得出，版本取自它）；人读表格恰是表头与这一行，
    状态列写无法读取、其余各格为 -，表格之外没有别的行。"""
    monkeypatch.setattr(m, "_installed_version", lambda: _LR_CLI)
    root = tmp_path / "reports"
    rid = "20261110T080000Z-a00001"
    _seed_run(root, rid, Status.PASSED, [Status.PASSED], ended_at="2026-11-10T08:05:00+00:00")
    _append_to_state(root / rid / "run_state.json", _NON_STANDARD_STATE[case][0])
    rc = m.main(["list-runs", "--report-dir", str(root), "--json"])
    cap = capsys.readouterr()
    assert (rc, cap.err) == (0, "")
    assert json.loads(cap.out) == {
        "backend": "local", "report_dir": str(root.resolve()), "cli_version": _LR_CLI,
        "run_record_format_version": RUN_RECORD_FORMAT_VERSION,
        "runs": [{"run_id": rid, "unreadable": True, "cli_version": _LR_CLI, "run_record_format_version": RUN_RECORD_FORMAT_VERSION}]}
    rc = m.main(["list-runs", "--report-dir", str(root)])
    cap = capsys.readouterr()
    assert (rc, cap.err) == (0, "")
    lines = cap.out.splitlines()
    # 表格逐格比内容，不比排版：带竖线的是表头与各行，其余只有上、中、下三条框线
    assert [[c.strip() for c in ln.split("│")[1:-1]] for ln in lines if "│" in ln] == [
        ["run_id", "状态", "开始（本地）", "结束（本地）", "已运行", "允许运行至（本地）", "job", "版本"],
        [rid, "无法读取（记录可能已损坏）", "-", "-", "-", "-", "-", _LR_CLI],
    ]
    assert [ln[:1] for ln in lines if "│" not in ln] == ["╭", "├", "╰"]


# ---- 期限提示（ADR 0041 决策七「人读形态」）：list-runs 的提示列与不带 --wait 的 status 同一句、同一个判断，只给人读输出 ----

_SEED_DEADLINE_S = 1767229200  # _seed_run 写下的期限 2026-01-01T01:00:00Z


def _pin_now(monkeypatch, seconds_after_deadline: float) -> None:
    from datetime import datetime, timezone
    monkeypatch.setattr(m.compose, "now", lambda: datetime.fromtimestamp(_SEED_DEADLINE_S + seconds_after_deadline, tz=timezone.utc))


@pytest.mark.parametrize("after, hinted", [(299, False), (300, False), (301, True)])
def test_overdue_hint_only_after_deadline_plus_300_seconds_in_list_runs_and_status(tmp_path, monkeypatch, capsys, after,
                                                                                    hinted):
    """未结束而当前时刻已过期限加 300 秒（严格晚于）的 run 给「已超过允许运行的时间（可用 settle-runs 或 status --wait 记为已结束）」，
    list-runs 的提示列与不带 --wait 的 status 同一句；没到不给。已结束的 run 不给。"""
    monkeypatch.setattr(m, "_installed_version", lambda: _LR_CLI)
    root = tmp_path / "reports"
    _seed_run(root, "20261110T060000Z-b00002", Status.RUNNING, [Status.RUNNING])
    _seed_run(root, "20261110T080000Z-a00001", Status.PASSED, [Status.PASSED], ended_at="2026-11-10T08:05:00+00:00")
    _pin_now(monkeypatch, after)
    assert m.main(["list-runs", "--report-dir", str(root)]) == 0
    out = capsys.readouterr().out
    # 提示的原句是 ADR 0041 决策七与用户指南写定的那一句，不只与常量自身比对
    assert m.render.OVERDUE_HINT == "已超过允许运行的时间（可用 settle-runs 或 status --wait 记为已结束）"
    if hinted:
        assert _table_row(out, "20261110T060000Z-b00002")[-1] == m.render.OVERDUE_HINT
        assert _table_row(out, "20261110T080000Z-a00001")[-1] == ""
    else:
        assert m.render.OVERDUE_HINT not in out and "提示" not in _table_row(out, "run_id")
    assert m.main(["status", "20261110T060000Z-b00002", "--report-dir", str(root)]) == 0
    err = capsys.readouterr().err
    assert (m.render.OVERDUE_HINT in err.splitlines()) is hinted
    assert m.main(["status", "20261110T080000Z-a00001", "--report-dir", str(root)]) == 0
    assert m.render.OVERDUE_HINT not in capsys.readouterr().err


def test_list_runs_elapsed_and_allowed_until_columns(tmp_path, monkeypatch, capsys, request):
    """「已运行」与「允许运行至」两列（ADR 0041 决策七「人读形态」）：未结束的 run 是开始到现在的时长，读得到期限时括注还剩多久或已超过
    多久；已结束的 run 是总时长；「允许运行至」是期限换算到本机时区，读不到期限时为 -，「已运行」随之不带括注。各行共用这次清单读的
    一个墙钟读数；--json 每项带 deadline_at，读不到时省略。"""
    import time as _time
    from datetime import datetime, timedelta, timezone

    monkeypatch.setattr(m, "_installed_version", lambda: _LR_CLI)
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    _time.tzset()
    request.addfinalizer(lambda: (monkeypatch.undo(), _time.tzset()))
    root = tmp_path / "reports"
    deadline = datetime.fromtimestamp(_SEED_DEADLINE_S, tz=timezone.utc)
    started = (deadline - timedelta(hours=1)).isoformat()
    running, ended, unknown = "20261110T060000Z-b00002", "20261110T050000Z-b00001", "20261110T040000Z-b00000"
    fresh = "20261110T070000Z-b00003"
    _seed_run(root, running, Status.RUNNING, [Status.RUNNING], started_at=started)
    _seed_run(root, fresh, Status.RUNNING, [Status.RUNNING], started_at=(deadline - timedelta(seconds=642)).isoformat())
    _seed_run(root, ended, Status.PASSED, [Status.PASSED], started_at=started,
              ended_at=(deadline - timedelta(minutes=58, seconds=30)).isoformat())
    _seed_run(root, unknown, Status.RUNNING, [Status.RUNNING], started_at=started)
    meta = json.loads((root / unknown / "run_meta.json").read_text(encoding="utf-8"))
    (root / unknown / "run_meta.json").write_text(json.dumps({**meta, "deadline_at": "不是时刻"}), encoding="utf-8")
    reads = []

    def now():
        reads.append(1)
        return clock["now"]

    clock = {"now": deadline - timedelta(seconds=600)}
    monkeypatch.setattr(m.compose, "now", now)
    assert m.main(["list-runs", "--report-dir", str(root)]) == 0
    out = capsys.readouterr().out
    assert len(reads) == 1  # 每次清单只读一次墙钟
    assert _table_row(out, running)[4:6] == ["50m00s（还剩 10m00s）", "2026-01-01 09:00:00"]
    assert _table_row(out, fresh)[4] == "42s（还剩 10m00s）"  # 不足一分钟只写秒
    assert _table_row(out, ended)[4:6] == ["1m30s", "2026-01-01 09:00:00"]
    assert _table_row(out, unknown)[4:6] == ["50m00s", "-"]
    clock["now"] = deadline  # 恰在期限上：还剩 0 秒，不算超过
    assert m.main(["list-runs", "--report-dir", str(root)]) == 0
    assert _table_row(capsys.readouterr().out, running)[4] == "1h00m（还剩 0s）"
    clock["now"] = deadline + timedelta(seconds=125)
    assert m.main(["list-runs", "--report-dir", str(root)]) == 0
    assert _table_row(capsys.readouterr().out, running)[4] == "1h02m（超过期限 2m05s）"
    by = {r["run_id"]: r for r in _list_runs_json(capsys, "--report-dir", str(root))["runs"]}
    assert by[running]["deadline_at"] == by[ended]["deadline_at"] == "2026-01-01T01:00:00+00:00"
    assert "deadline_at" not in by[unknown]


def test_overdue_hint_is_not_given_in_json_output(tmp_path, monkeypatch, capsys):
    # --json 下不给人读提示（ADR 0041 决策三）：list-runs 与 status 的标准错误都没有它，JSON 文档里也没有这一句
    monkeypatch.setattr(m, "_installed_version", lambda: _LR_CLI)
    root = tmp_path / "reports"
    _seed_run(root, "20261110T060000Z-b00002", Status.RUNNING, [Status.RUNNING])
    _pin_now(monkeypatch, 3600)
    assert m.main(["list-runs", "--report-dir", str(root), "--json"]) == 0
    cap = capsys.readouterr()
    assert m.render.OVERDUE_HINT not in cap.out + cap.err
    assert m.main(["status", "20261110T060000Z-b00002", "--report-dir", str(root), "--json"]) == 0
    cap = capsys.readouterr()
    assert m.render.OVERDUE_HINT not in cap.out + cap.err


def test_status_json_carries_the_deadline_from_the_submission_record(tmp_path, monkeypatch, capsys):
    """`status --json` 顶层带取自提交记录的运行期限 `deadline_at`（ADR 0041 决策三），与 `list-runs --json` 那一项同一值；期限读不出
    （不是带时区的时刻）时省键，status 照常显示、以 0 结束。不另给由期限推出的键。"""
    monkeypatch.setattr(m, "_installed_version", lambda: _LR_CLI)
    root = tmp_path / "reports"
    run_id = "20261110T060000Z-b00002"
    _seed_run(root, run_id, Status.RUNNING, [Status.RUNNING])
    _pin_now(monkeypatch, 3600)
    assert m.main(["status", run_id, "--report-dir", str(root), "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["deadline_at"] == "2026-01-01T01:00:00+00:00"
    [listed] = _list_runs_json(capsys, "--report-dir", str(root))["runs"]
    assert listed["deadline_at"] == doc["deadline_at"]
    from gherkai_core.serialize import run_state_to_dict
    state = compose.build_local_stores(report_dir=root)[0].load_run_state(run_id)
    assert set(doc) - set(run_state_to_dict(state)) == {"deadline_at", "artifacts"}  # 不另给由期限推出的键
    meta = json.loads((root / run_id / "run_meta.json").read_text(encoding="utf-8"))
    (root / run_id / "run_meta.json").write_text(json.dumps({**meta, "deadline_at": "2026-01-01T01:00:00"}), encoding="utf-8")
    assert m.main(["status", run_id, "--report-dir", str(root), "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert "deadline_at" not in doc and doc["status"] == "running"


@pytest.mark.parametrize("raw", ["9999-12-31T23:59:00+00:00", "9999-12-31T20:00:00-10:00", "0001-01-01T00:00:00+05:00"])
def test_a_deadline_whose_derived_times_are_out_of_range_reads_as_no_deadline(raw, tmp_path, monkeypatch, capsys, request):
    """提交记录里的期限本身解析得出，换算到 UTC 或加 300 秒时越出可表示的范围（损坏或被改动的记录）：list-runs 与不带 --wait 的
    status 两种形态都按读不到期限处理、以 0 结束、不打回溯，期限那一列为 -、`--json` 省 `deadline_at`，清单里别的 run 照常列出
    （ADR 0041 决策七「写出版本的标记」：整条命令不因个别 run 失效）。本机时区取 UTC+8，人读的本地时刻换算同样会越界。"""
    import time as _time

    monkeypatch.setattr(m, "_installed_version", lambda: _LR_CLI)
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    _time.tzset()
    request.addfinalizer(lambda: (monkeypatch.undo(), _time.tzset()))
    root = tmp_path / "reports"
    bad, good = "20261110T060000Z-b00002", "20261110T050000Z-b00001"
    _seed_run(root, bad, Status.RUNNING, [Status.RUNNING])
    _seed_run(root, good, Status.RUNNING, [Status.RUNNING])
    meta = json.loads((root / bad / "run_meta.json").read_text(encoding="utf-8"))
    (root / bad / "run_meta.json").write_text(json.dumps({**meta, "deadline_at": raw}), encoding="utf-8")
    _pin_now(monkeypatch, 3600)

    rc, cap = m.main(["list-runs", "--report-dir", str(root)]), capsys.readouterr()
    assert rc == 0 and "Traceback" not in cap.err
    assert _table_row(cap.out, bad)[5] == "-" and _table_row(cap.out, good)[5] == "2026-01-01 09:00:00"
    by = {r["run_id"]: r for r in _list_runs_json(capsys, "--report-dir", str(root))["runs"]}
    assert "deadline_at" not in by[bad] and by[good]["deadline_at"] == "2026-01-01T01:00:00+00:00"
    rc, cap = m.main(["status", bad, "--report-dir", str(root)]), capsys.readouterr()
    assert rc == 0 and cap.out.startswith(f"run {bad}: running") and "Traceback" not in cap.err
    assert m.render.OVERDUE_HINT not in cap.err
    rc, cap = m.main(["status", bad, "--report-dir", str(root), "--json"]), capsys.readouterr()
    assert rc == 0 and "deadline_at" not in json.loads(cap.out)


def test_overdue_hint_needs_a_readable_deadline(tmp_path, monkeypatch, capsys):
    # 期限读不出（不是带时区的时刻）时不给期限提示，status 照常显示、不因此失败
    monkeypatch.setattr(m, "_installed_version", lambda: _LR_CLI)
    root = tmp_path / "reports"
    run_id = "20261110T060000Z-b00002"
    _seed_run(root, run_id, Status.RUNNING, [Status.RUNNING])
    meta = json.loads((root / run_id / "run_meta.json").read_text(encoding="utf-8"))
    meta["deadline_at"] = "2026-01-01T01:00:00"
    (root / run_id / "run_meta.json").write_text(json.dumps(meta), encoding="utf-8")
    _pin_now(monkeypatch, 3600)
    assert m.main(["list-runs", "--report-dir", str(root)]) == 0
    assert m.render.OVERDUE_HINT not in capsys.readouterr().out
    assert m.main(["status", run_id, "--report-dir", str(root)]) == 0
    assert m.render.OVERDUE_HINT not in capsys.readouterr().err


def _rewrite_record_format(root: Path, run_id: str, record_format: int, cli_version) -> None:
    """把一个已建好的 run 的提交记录改成别的记录格式写出的：头里的记录格式版本与写出版本换成给出的值，其余照旧。"""
    path = root / run_id / "run_meta.json"
    meta = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**meta, "schema_version": record_format, "cli_version": cli_version}), encoding="utf-8")


def test_list_runs_local_unreadable_rows_say_why_and_still_carry_both_versions(tmp_path, monkeypatch, capsys):
    """运行态解析失败、提交记录头部读得到的 run：机读项照常带写出版本与记录格式版本，人读版本列照常给出。状态列按记录格式写两种：
    与本机相同的写「无法读取（记录可能已损坏）」，别的格式写出的写「无法读取（记录格式 N）」、版本列同样标出；无法读取的别的格式的行
    同样让表格上方给出讲别的格式的那一句。两种形态都退出码 0、标准错误为空；--json 的文档按值连同类型比。"""
    monkeypatch.setattr(m, "_installed_version", lambda: _LR_CLI)
    root = tmp_path / "reports"
    mine, older, other = "20261110T090000Z-g00001", "20261110T080000Z-g00002", "20261110T070000Z-g00003"
    _seed_run(root, mine, Status.PASSED, [Status.PASSED])
    _seed_run(root, older, Status.PASSED, [Status.PASSED], cli_version="1.4.0")
    _seed_run(root, other, Status.PASSED, [Status.PASSED])
    _rewrite_record_format(root, other, 1, "1.4.9")
    for run_id in (mine, older, other):
        (root / run_id / "run_state.json").write_text("{broken", encoding="utf-8")
    got = cli_exit(capsys, ["list-runs", "--report-dir", str(root), "--json"])
    assert (got.code, _typed(json_doc(got.out)), got.err) == (0, _typed({
        "backend": "local", "report_dir": str(root.resolve()), "cli_version": "1.5.0", "run_record_format_version": 2, "runs": [
            {"run_id": mine, "unreadable": True, "cli_version": "1.5.0", "run_record_format_version": 2},
            {"run_id": older, "unreadable": True, "cli_version": "1.4.0", "run_record_format_version": 2},
            {"run_id": other, "unreadable": True, "cli_version": "1.4.9", "run_record_format_version": 1},
        ]}), "")
    got = cli_exit(capsys, ["list-runs", "--report-dir", str(root)])
    assert (got.code, parse_output(got.out), got.err) == (0, [_LR_NOTE_OTHER, Table(_LR_HEADER, [
        [mine, "无法读取（记录可能已损坏）", "-", "-", "-", "-", "-", "1.5.0"],
        [older, "无法读取（记录可能已损坏）", "-", "-", "-", "-", "-", "1.4.0"],
        [other, "无法读取（记录格式 1）", "-", "-", "-", "-", "-", "1.4.9（记录格式 1）"],
    ])], "")


def test_list_runs_local_text_table_gives_an_out_of_range_time_as_is(tmp_path, monkeypatch, capsys, request):
    """时刻换算到本机时区后越出可表示的范围：该格原样给出 ISO 时刻，整张表照常输出、退出码 0。"""
    monkeypatch.setattr(m, "_installed_version", lambda: _LR_CLI)
    import time as _time
    monkeypatch.setenv("TZ", "Asia/Shanghai")  # UTC+8：9999-12-31 23:59:59 UTC 换算后落在 10000 年
    _time.tzset()
    request.addfinalizer(lambda: (monkeypatch.undo(), _time.tzset()))
    root = tmp_path / "reports"
    edge = "9999-12-31T23:59:59+00:00"
    _seed_run(root, "20261110T090000Z-f00001", Status.PASSED, [Status.PASSED], started_at=edge,
              ended_at="2026-11-10T08:05:00+00:00")
    _seed_run(root, "20261110T080000Z-f00002", Status.PASSED, [Status.PASSED], ended_at="2026-11-10T08:05:00+00:00")
    assert m.main(["list-runs", "--report-dir", str(root)]) == 0
    out = capsys.readouterr().out
    assert _table_row(out, "20261110T090000Z-f00001")[2:4] == [edge, "2026-11-10 16:05:00"]
    assert _table_row(out, "20261110T080000Z-f00002")[2] == "2026-11-10 16:00:00"


@pytest.mark.parametrize("zone, started, ended, naive_started, until", [
    pytest.param("Asia/Shanghai", "2026-11-10 16:00:00", "2026-11-10 16:05:09", "2026-11-10 15:00:00", "2026-01-01 09:00:00",
                 id="east8"),
    pytest.param("UTC", "2026-11-10 08:00:00", "2026-11-10 08:05:09", "2026-11-10 07:00:00", "2026-01-01 01:00:00", id="utc"),
])
def test_list_runs_writes_its_times_in_the_local_zone(tmp_path, monkeypatch, capsys, request, zone, started, ended,
                                                      naive_started, until):
    """list-runs 的「开始」「结束」「允许运行至」三列（ADR 0041 决策七「人读形态」，写法见 ADR 0047「渲染面单点」条）：运行态里的时刻与
    提交记录里的期限换算到本机时区、写到秒，不足一秒的部分舍去；运行态里不带时区的时刻按 UTC 读。本机时区东八区与 UTC 各一组。整份
    标准输出逐行比（表格比各格），标准错误为空、退出码 0；`--json` 保留记录里的原值。"""
    import time as _time
    from datetime import datetime, timezone

    monkeypatch.setattr(m, "_installed_version", lambda: _LR_CLI)
    monkeypatch.setenv("TZ", zone)
    _time.tzset()
    request.addfinalizer(lambda: (monkeypatch.undo(), _time.tzset()))
    root = tmp_path / "reports"
    passed, running = "20261110T080000Z-a00001", "20261110T070000Z-b00001"
    _seed_run(root, passed, Status.PASSED, [Status.PASSED], started_at="2026-11-10T08:00:00Z",
              ended_at="2026-11-10T16:05:09.750000+08:00")
    _seed_run(root, running, Status.RUNNING, [Status.RUNNING], started_at="2026-11-10T07:00:00")
    monkeypatch.setattr(m.compose, "now", lambda: datetime(2026, 11, 10, 12, tzinfo=timezone.utc))
    assert m.main(["list-runs", "--report-dir", str(root)]) == 0
    cap = capsys.readouterr()
    shown = [[c.strip() for c in line.strip("│").split("│")] if line.startswith("│") else line
             for line in cap.out.splitlines() if not line.startswith(("╭", "├", "╰"))]
    assert shown == [
        ["run_id", "状态", "开始（本地）", "结束（本地）", "已运行", "允许运行至（本地）", "job", "版本", "提示"],
        [passed, "passed", started, ended, "5m09s", until, "1", "1.5.0", ""],
        [running, "running", naive_started, "-", "5h00m（超过期限 313d11h）", until, "1", "1.5.0",
         "已超过允许运行的时间（可用 settle-runs 或 status --wait 记为已结束）"],
    ]
    assert cap.err == ""
    listed = {r["run_id"]: (r["started_at"], r.get("ended_at"), r["deadline_at"])
              for r in _list_runs_json(capsys, "--report-dir", str(root))["runs"]}
    assert listed == {passed: ("2026-11-10T08:00:00Z", "2026-11-10T16:05:09.750000+08:00", "2026-01-01T01:00:00+00:00"),
                      running: ("2026-11-10T07:00:00", None, "2026-01-01T01:00:00+00:00")}


def test_list_runs_local_empty_hints_name_the_directory_and_tell_missing_from_empty(tmp_path, monkeypatch, capsys):
    """空清单只打一行：目录不存在、目录下没有 run、没有所给状态的 run 三种说法，都点名解析后的目录、提示核对定位参数，以退出码 0 结束、
    标准错误为空；--json 下没有提示，只有落点、本机的发行版本与记录格式版本和空数组，文档按值连同类型比。"""
    monkeypatch.setattr(m, "_installed_version", lambda: _LR_CLI)
    check = "请核对 --report-dir 是否与执行 run 或 submit 时所用的一致。"
    missing = tmp_path / "nope"
    assert cli_exit(capsys, ["list-runs", "--report-dir", str(missing)]) == Exit(
        0, f"本机后端的报告目录 {missing.resolve()} 不存在，这里还没有 run。{check}\n", "")
    empty = tmp_path / "reports"
    empty.mkdir()
    assert cli_exit(capsys, ["list-runs", "--report-dir", str(empty)]) == Exit(
        0, f"本机后端的报告目录 {empty.resolve()} 下没有任何 run。{check}\n", "")
    _seed_run(empty, "20261110T080000Z-a00001", Status.PASSED, [Status.PASSED], ended_at="t")
    assert cli_exit(capsys, ["list-runs", "--report-dir", str(empty), "--status", "failed", "--status", "error"]) == Exit(
        0, f"本机后端的报告目录 {empty.resolve()} 下没有状态为 failed、error 的 run。{check}\n", "")
    got = cli_exit(capsys, ["list-runs", "--report-dir", str(missing), "--json"])
    assert (got.code, _typed(json_doc(got.out)), got.err) == (0, _typed({
        "backend": "local", "report_dir": str(missing.resolve()), "cli_version": "1.5.0", "run_record_format_version": 2,
        "runs": []}), "")


def test_list_runs_local_unreadable_report_dir_exits_2(tmp_path, capsys):
    import os
    if os.geteuid() == 0:
        pytest.skip("root 不受目录权限约束")
    root = tmp_path / "reports"
    _seed_run(root, "20261110T080000Z-a00001", Status.PASSED, [Status.PASSED], ended_at="t")
    root.chmod(0)
    try:
        rc = m.main(["list-runs", "--report-dir", str(root)])
    finally:
        root.chmod(0o755)
    cap = capsys.readouterr()
    assert rc == 2 and cap.out == "" and str(root.resolve()) in cap.err and "Traceback" not in cap.err


@pytest.mark.parametrize("argv", [["--limit", "0"], ["--limit", "-3"], ["--limit", "x"], ["--status", "paused"]])
def test_list_runs_rejects_bad_limit_and_status_with_exit_2(argv, capsys):
    with pytest.raises(SystemExit) as ei:
        m.main(["list-runs", *argv])
    assert ei.value.code == 2
    assert ("须为正整数" in capsys.readouterr().err) is (argv[0] == "--limit")


def test_list_runs_reads_report_dir_from_the_project_config_file(tmp_path, monkeypatch, capsys):
    """定位参数的取值来源与 status 相同，含配置文件那一层（路径相对配置文件所在目录）。"""
    monkeypatch.delenv("GHERKAI_CONFIG", raising=False)
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "gherkai.toml").write_text('[common]\nreport-dir = "out"\n', encoding="utf-8")
    _seed_run(proj / "out", "20261110T080000Z-a00001", Status.PASSED, [Status.PASSED], ended_at="t")
    monkeypatch.chdir(tmp_path)
    doc = _list_runs_json(capsys, "--config", str(proj / "gherkai.toml"))
    assert doc["report_dir"] == str((proj / "out").resolve()) and len(doc["runs"]) == 1


# 云端：开头读数据版本记一笔、runs 表句柄与 DescribeTable 是替身、DynamoDBRunStore 换成按调用参数返回预置清单的替身

def _listing(run_id: str, status, *, displayable: bool = True, detached: bool = True,
             header=(RUN_RECORD_FORMAT_VERSION, _LR_CLI), jobs=(), deadline_at=None):
    """一个列举项，各字段的取法与 run store 给出的相同（`serialize.listing_row`）：status 是读回的 run 级状态（None 即公共部分读不出）；
    displayable=False 时这一行状态读得出而显示不了。header 缺省是本机的记录格式与本 CLI 的版本；记录格式与本机不同或头读不到（标出
    记录格式的行）时没有后台执行标记与运行期限，传入的 detached 与 deadline_at 不用。"""
    from gherkai_core.model import JobState, RunListing, RunState
    this_format = header is not None and header[0] == RUN_RECORD_FORMAT_VERSION
    state = None if status is None or not displayable else RunState(
        run_id=run_id, status=status, jobs={f"s{i}": JobState(f"s{i}", s) for i, s in enumerate(jobs)},
        started_at="2026-11-10T08:00:00+00:00")
    return RunListing(run_id=run_id, status=status, state=state,
                      detached=detached if state is not None and this_format else None, header=header,
                      deadline_at=deadline_at if this_format else None)


def _cloud_list_runs_env(monkeypatch, tmp_path, *, index_status="ACTIVE", index_list=True, parts=None, list_error=None,
                         backend_values=None):
    """把云端 list-runs 的 AWS 边界换成替身，返回记录调用顺序的列表。index_status：状态分组索引的状态，None 表示表上没有
    这个索引；index_list=False 时 DescribeTable 的响应里没有索引清单这个字段（表上没有任何索引）。parts：状态元组 → 该次
    端口调用返回的列举项，值为异常时该次调用抛出它（只让某一次调用失败）；list_error：每次调用都抛出的异常。
    backend_values：后端记下的三个数据版本，缺省与本方相同；读数据版本参数与版本戳各记一笔（`_backend_data_versions`）。"""
    from types import SimpleNamespace

    from gherkai_core.adapters.run_store import ddb as _ddb
    from gherkai_runtime import names as _nm

    for k in ("AWS_RESOURCE_PREFIX", "AWS_PROFILE", "GHERKAI_CONFIG"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(m, "_installed_version", lambda: _LR_CLI)
    calls: list = []
    stub_backend_data_versions(monkeypatch, values=backend_values, reads=calls)

    def make_table(table, *, region, profile):
        def describe_table(*, TableName):
            calls.append(("describe", TableName))
            if not index_list:
                return {"Table": {"TableName": TableName}}
            # 清单里排在前面的另一个索引恒为 ACTIVE：就绪判定只看状态分组索引，它缺失或未就绪时不被这个索引顶替
            gsis = [{"IndexName": "other-index", "IndexStatus": "ACTIVE"}]
            if index_status is not None:
                gsis.append({"IndexName": _nm.RUNS_STATUS_GROUP_GSI, "IndexStatus": index_status})
            return {"Table": {"TableName": TableName, "GlobalSecondaryIndexes": gsis}}
        return SimpleNamespace(name=table, meta=SimpleNamespace(client=SimpleNamespace(describe_table=describe_table)))

    class FakeStore:
        def __init__(self, table, **kw):
            calls.append(("store", table.name, kw.get("list_index_name")))

        def list_runs(self, statuses, *, limit):
            calls.append(("list", [s.value for s in statuses], limit))
            if list_error is not None:
                raise list_error
            got = (parts or {}).get(tuple(s.value for s in statuses), [])
            if isinstance(got, Exception):
                raise got
            return list(got)

    monkeypatch.setattr(compose, "_make_ddb_table", make_table)
    monkeypatch.setattr(_ddb, "DynamoDBRunStore", FakeStore)
    return calls


_TERMINAL_VALUES = ["passed", "failed", "error", "skipped", "aborted"]


@pytest.mark.parametrize("extra", [[], ["--report-dir", "whatever"]], ids=["plain", "with-report-dir"])
def test_list_runs_cloud_checks_data_versions_then_index_then_lists_ongoing_before_finished(extra, tmp_path, monkeypatch, capsys):
    """调用顺序：读数据版本比接口版本 → DescribeTable 判索引就绪 → 装配注入状态分组索引名 → 先非终态（不截断）后终态（截 N）；
    --report-dir 在云端被忽略、不报错；--json 顶层恰为前缀、region、由前缀推出的表名、本机的发行版本与记录格式版本和 runs（按值连同
    类型比），退出码 0、标准错误为空。"""
    from gherkai_runtime import names as _nm

    calls = _cloud_list_runs_env(monkeypatch, tmp_path)
    got = cli_exit(capsys, ["list-runs", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", *extra, "--json"])
    table = "vfy-runs"
    assert calls == [("data-versions", "vfy-", "us-east-1", None), ("describe", table), ("store", table, _nm.RUNS_STATUS_GROUP_GSI),
                     ("list", ["pending", "running"], None), ("list", _TERMINAL_VALUES, 20)]
    # 给了 --report-dir 时，整份文档里同样没有它的值
    assert (got.code, _typed(json_doc(got.out)), got.err) == (0, _typed({
        "backend": "cloud", "prefix": "vfy-", "region": "us-east-1", "ddb_table": "vfy-runs", "cli_version": "1.5.0",
        "run_record_format_version": 2, "runs": []}), "")


def test_list_runs_cloud_merge_keeps_the_later_read_filters_by_read_back_status_and_cuts_finished(tmp_path, monkeypatch, capsys):
    """端口不复筛：非终态那次读回已是终态的 run 归入终态部分、同受 --limit 截取；两次都有的 run 保留后一次读回的；
    run 级状态读不出的找到即列出；--status 只含一侧时只做那一次调用，读回状态不在请求里的行被滤掉。"""
    S = Status
    parts = {
        ("pending", "running"): [_listing("20261110T120000Z-a", S.PENDING), _listing("20261110T110000Z-c", S.RUNNING),
                                 _listing("20261110T100000Z-b", S.RUNNING), _listing("20261110T095000Z-x", S.PASSED)],
        tuple(_TERMINAL_VALUES): [_listing("20261110T100000Z-b", S.PASSED), _listing("20261110T090000Z-d", S.FAILED),
                                  _listing("20261110T080000Z-e", S.ERROR), _listing("20261110T070000Z-u", None)],
    }
    _cloud_list_runs_env(monkeypatch, tmp_path, parts=parts)
    doc = _list_runs_json(capsys, "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--limit", "2")
    assert [(r["run_id"], r.get("status")) for r in doc["runs"]] == [
        ("20261110T120000Z-a", "pending"), ("20261110T110000Z-c", "running"), ("20261110T100000Z-b", "passed"),
        ("20261110T095000Z-x", "passed"), ("20261110T070000Z-u", None)]

    calls = _cloud_list_runs_env(monkeypatch, tmp_path, parts={("running",): [
        _listing("20261110T110000Z-c", S.RUNNING), _listing("20261110T100000Z-y", S.PASSED)]})
    doc = _list_runs_json(capsys, "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--status", "running")
    assert [r["run_id"] for r in doc["runs"]] == ["20261110T110000Z-c"]
    assert [c for c in calls if c[0] == "list"] == [("list", ["running"], None)]

    calls = _cloud_list_runs_env(monkeypatch, tmp_path)
    _list_runs_json(capsys, "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--status", "aborted",
                    "--status", "passed", "--limit", "5")
    assert [c for c in calls if c[0] == "list"] == [("list", ["passed", "aborted"], 5)]  # 状态按固定顺序，不按给出的顺序


def test_list_runs_merge_filters_undisplayable_rows_by_their_run_status_and_does_not_count_them(tmp_path, monkeypatch, capsys):
    """显示不了的行按读回的 run 级状态过滤（与可读的行同一条规则），终态的不占 --limit 的名额、过滤之后全部保留；run 级状态读不出的行
    不参与过滤与截取（ADR 0041 决策七「CLI 的合并」）。"""
    S = Status
    parts = {
        ("pending", "running"): [_listing("20261110T120000Z-a", S.RUNNING, displayable=False),
                                 _listing("20261110T110000Z-b", S.PENDING, displayable=False)],
        tuple(_TERMINAL_VALUES): [_listing("20261110T100000Z-c", S.PASSED, displayable=False),
                                  _listing("20261110T090000Z-d", S.PASSED), _listing("20261110T080000Z-e", S.FAILED),
                                  _listing("20261110T070000Z-f", S.FAILED, displayable=False),
                                  _listing("20261110T060000Z-u", None)],
    }
    _cloud_list_runs_env(monkeypatch, tmp_path, parts=parts)
    doc = _list_runs_json(capsys, "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--limit", "1")
    # 可读的终态只留最新的 d；显示不了的 c、f 与没有状态可归的 u 都不占名额、全部保留
    assert [(r["run_id"], r.get("unreadable", False)) for r in doc["runs"]] == [
        ("20261110T120000Z-a", True), ("20261110T110000Z-b", True), ("20261110T100000Z-c", True),
        ("20261110T090000Z-d", False), ("20261110T070000Z-f", True), ("20261110T060000Z-u", True)]

    parts = {("running",): [_listing("20261110T120000Z-a", S.RUNNING, displayable=False),
                            _listing("20261110T110000Z-b", S.PENDING, displayable=False),
                            _listing("20261110T095000Z-x", S.PASSED, displayable=False),
                            _listing("20261110T060000Z-u", None)]}
    _cloud_list_runs_env(monkeypatch, tmp_path, parts=parts)
    doc = _list_runs_json(capsys, "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--status", "running")
    assert [r["run_id"] for r in doc["runs"]] == ["20261110T120000Z-a", "20261110T060000Z-u"]


def test_list_runs_cloud_limit_does_not_cut_ongoing_runs(tmp_path, monkeypatch, capsys):
    """未结束的 run 多于 --limit 时全部列出：合并只截读回为终态的部分（三条未结束、两条已结束，--limit 1）。"""
    S = Status
    parts = {
        ("pending", "running"): [_listing("20261110T120000Z-a", S.PENDING), _listing("20261110T110000Z-b", S.PENDING),
                                 _listing("20261110T100000Z-c", S.RUNNING)],
        tuple(_TERMINAL_VALUES): [_listing("20261110T090000Z-d", S.PASSED), _listing("20261110T080000Z-e", S.FAILED)],
    }
    _cloud_list_runs_env(monkeypatch, tmp_path, parts=parts)
    doc = _list_runs_json(capsys, "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--limit", "1")
    assert [r["run_id"] for r in doc["runs"]] == [
        "20261110T120000Z-a", "20261110T110000Z-b", "20261110T100000Z-c", "20261110T090000Z-d"]


# 请部署方重新部署的那一句：部署命令带部署 provider 名与这条 list-runs 解析出的前缀与 region（没有解析出 profile）
_REDEPLOY_VFY_RUN_LIST_INDEX = "请部署方重新执行 gherkai deploy --provider aws --prefix vfy- --region us-east-1 …。"


@pytest.mark.parametrize("index_status, index_list, said", [
    # 响应里没有索引清单
    (None, False, f"云端后端还没有 run 清单索引，不能列出 run。{_REDEPLOY_VFY_RUN_LIST_INDEX}"),
    # 表上只有另一个 ACTIVE 的索引
    (None, True, f"云端后端还没有 run 清单索引，不能列出 run。{_REDEPLOY_VFY_RUN_LIST_INDEX}"),
    ("CREATING", True, "云端后端的 run 清单索引还在建立，暂时不能列出 run。请稍后重试；长时间仍是这样时，请部署方检查索引的建立进度。"),
    ("DELETING", True, f"云端后端的 run 清单索引正在被删除，不能列出 run。{_REDEPLOY_VFY_RUN_LIST_INDEX}"),
], ids=["no-index-list", "only-other-index-active", "creating", "deleting"])
def test_list_runs_cloud_index_missing_or_not_ready_exits_2_before_any_query(index_status, index_list, said, tmp_path,
                                                                             monkeypatch, capsys):
    """索引缺失或未就绪：退出码 2、提示点名表与索引，不装配 store、不发查询。整份输出逐字比：请部署方重新部署的两种状态里，部署命令带
    这条 list-runs 解析出的前缀与 region；索引还在建立的不请人重新部署，只比关键词照不出这个出口另补的、不带命令的重新部署建议。"""
    calls = _cloud_list_runs_env(monkeypatch, tmp_path, index_status=index_status, index_list=index_list)
    rc = m.main(["list-runs", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--json"])
    cap = capsys.readouterr()
    assert rc == 2
    assert (cap.out, cap.err) == ("", f"{said}（表 vfy-runs，索引 status_group-run_id-index）\n")
    assert [c[0] for c in calls] == ["data-versions", "describe"]


def test_list_runs_cloud_index_updating_is_let_through(tmp_path, monkeypatch, capsys):
    _cloud_list_runs_env(monkeypatch, tmp_path, index_status="UPDATING")
    assert _list_runs_json(capsys, "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1")["runs"] == []


def test_list_runs_cloud_interface_mismatch_exits_2_before_reading_the_table(tmp_path, monkeypatch, capsys):
    from gherkai_runtime import names as _nm

    calls = _cloud_list_runs_env(monkeypatch, tmp_path, backend_values=with_interface(_nm.BACKEND_INTERFACE_VERSION + 1))
    assert m.main(["list-runs", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--json"]) == 2
    cap = capsys.readouterr()
    assert cap.out == "" and "云端后端接口版本不同" in cap.err
    assert calls == [("data-versions", "vfy-", "us-east-1", None), ("version", "vfy-", "us-east-1", None)]


def test_list_runs_cloud_read_failures_exit_2_without_a_partial_list(tmp_path, monkeypatch, capsys):
    """AWS 错误（无权限一类）与批量读回重试耗尽都以退出码 2 结束、stdout 没有清单；不打印回溯。"""
    from botocore.exceptions import ClientError

    from gherkai_core.adapters.run_store.ddb import RunListingIncomplete

    denied = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "not authorized"}}, "Query")
    _cloud_list_runs_env(monkeypatch, tmp_path, list_error=denied)
    assert m.main(["list-runs", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1"]) == 2
    cap = capsys.readouterr()
    assert cap.out == "" and "读不到运行状态表 vfy-runs" in cap.err and "AccessDeniedException" in cap.err
    _cloud_list_runs_env(monkeypatch, tmp_path, list_error=RunListingIncomplete("vfy-runs", 3, 5))
    assert m.main(["list-runs", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1"]) == 2
    cap = capsys.readouterr()
    assert cap.out == "" and "没有读回" in cap.err and "Traceback" not in cap.err


@pytest.mark.parametrize("code", ["ResourceNotFoundException", "AccessDeniedException"])
def test_list_runs_cloud_index_check_failure_tells_a_missing_table_from_an_unreadable_one(code, tmp_path, monkeypatch, capsys):
    """核对索引的 DescribeTable 得到 AWS 错误：表不存在时只说用 --prefix 拼出的运行状态表不存在；别的错误（拒绝访问）带上原错误、
    说读不到它，不说成不存在（与不给 run 标识的云端 settle-runs 同一句）。不列举。"""
    from botocore.exceptions import ClientError

    calls = _cloud_list_runs_env(monkeypatch, tmp_path)

    def describe_fails(table):
        raise ClientError({"Error": {"Code": code, "Message": "x"}}, "DescribeTable")

    monkeypatch.setattr(compose, "check_run_list_index", describe_fails)
    assert m.main(["list-runs", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1"]) == 2
    err = capsys.readouterr().err
    if code == "ResourceNotFoundException":
        assert err.splitlines() == ["--backend cloud 的后端缺少一项资源：用 --prefix='vfy-' 拼出的运行状态表 vfy-runs 不存在。"]
    else:
        assert "读不到运行状态表 vfy-runs" in err and code in err and "不存在" not in err
    assert not [c for c in calls if c[0] == "list"]


@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize("error_kind", ["denied", "incomplete"])
def test_list_runs_cloud_failure_in_the_finished_part_gives_no_partial_list(error_kind, as_json, tmp_path, monkeypatch, capsys):
    """非终态那次已读到 run、终态那次失败：同样以退出码 2 结束，stdout 不输出已读到的那部分（人读与 --json 都一样）。"""
    from botocore.exceptions import ClientError

    from gherkai_core.adapters.run_store.ddb import RunListingIncomplete

    error = (ClientError({"Error": {"Code": "AccessDeniedException", "Message": "not authorized"}}, "Query")
             if error_kind == "denied" else RunListingIncomplete("vfy-runs", 3, 5))
    calls = _cloud_list_runs_env(monkeypatch, tmp_path, parts={
        ("pending", "running"): [_listing("20261110T120000Z-a", Status.RUNNING)], tuple(_TERMINAL_VALUES): error})
    argv = ["list-runs", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1"] + (["--json"] if as_json else [])
    assert m.main(argv) == 2
    cap = capsys.readouterr()
    assert cap.out == "" and "20261110T120000Z-a" not in cap.err and "Traceback" not in cap.err
    assert ("AccessDeniedException" if error_kind == "denied" else "没有读回") in cap.err
    assert [c for c in calls if c[0] == "list"] == [("list", ["pending", "running"], None), ("list", _TERMINAL_VALUES, 20)]


def test_list_runs_cloud_gives_the_same_overdue_hint_as_local(tmp_path, monkeypatch, capsys):
    """云端清单的期限提示与本机同一句、同一个判断（列举项带的运行期限，ADR 0041 决策七「人读形态」）：未结束而已过期限加 300 秒的
    给提示，期限之内的与读不到期限的不给。"""
    from datetime import datetime, timezone

    deadline = datetime.fromtimestamp(_SEED_DEADLINE_S, tz=timezone.utc)
    _cloud_list_runs_env(monkeypatch, tmp_path, parts={("pending", "running"): [
        _listing("20261110T120000Z-a", Status.RUNNING, deadline_at=deadline),
        _listing("20261110T110000Z-b", Status.RUNNING, deadline_at=datetime.fromtimestamp(_SEED_DEADLINE_S + 3600, tz=timezone.utc)),
        _listing("20261110T100000Z-c", Status.PENDING)]})
    _pin_now(monkeypatch, 301)
    assert m.main(["list-runs", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1"]) == 0
    out = capsys.readouterr().out
    assert _table_row(out, "20261110T120000Z-a")[-1] == m.render.OVERDUE_HINT
    assert _table_row(out, "20261110T110000Z-b")[-1] == "" and _table_row(out, "20261110T100000Z-c")[-1] == ""


def test_list_runs_cloud_empty_hint_names_prefix_region_and_table(tmp_path, monkeypatch, capsys):
    _cloud_list_runs_env(monkeypatch, tmp_path)
    assert m.main(["list-runs", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1"]) == 0
    out = capsys.readouterr().out.strip()
    assert out == ("云端后端里没有任何 run（前缀 vfy-，region us-east-1，运行状态表 vfy-runs）。"
                   "请核对 --prefix、--region 与 --profile 是否与执行 submit 时所用的一致。")


def test_list_runs_cloud_missing_profile_exits_2_before_reading_the_cloud(tmp_path, monkeypatch, capsys):
    _no_such_profile_env(tmp_path, monkeypatch)
    monkeypatch.setattr(m, "_cloud_data_versions_gate", lambda *a, **k: pytest.fail("身份解析失败不该读云端"))
    assert m.main(["list-runs", "--backend", "cloud", "--profile", _NO_SUCH_PROFILE]) == 2
    _assert_identity_error(capsys)
