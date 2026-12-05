"""按 run 比记录格式版本在 CLI 的接线（ADR 0037 决策 7「各入口比什么」表「查看」一行）：status / explain 读任何别的东西之前先比这个
run 的 run 记录格式版本与本机的，不同即以退出码 2 结束，说明陈述两边的号、写出版本与本机的发行版本（句子在 core 一处拼出，写法与截断见
core 的 test_run_status.py）；云端只读 META 顶层三个属性。提交记录读得到而读不出（编码不对、不是 JSON 对象、形态违约）走同一个出口，
说明只陈述它读不出。等待中的 status --wait 只拦别的格式写出的 run，提交记录不存在或内容不合法的按期限读不出接着等待、可以被处置，处置
之后按不带 --wait 的显示规则结束。本机后台推进进程用自己生成的那份运行定义推进、不从记录读回，所以没有「读不到可用的运行定义」这一种
情形。"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from gherkai_cli import __main__ as m
from gherkai_core.adapters.run_store.local import LocalRunStore
from gherkai_core.data_versions import DATA_VERSIONS_MUST_MATCH, gherkai_release
from gherkai_core.model import Status
from gherkai_core.serialize import RUN_RECORD_FORMAT_VERSION
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from gherkai_runtime import detached

from _exits import AwsRequest, Exit, aws_requests, cli_exit
from _inline_children import inline_children  # noqa: F401 —— 夹具：本机 submit 启动的后台推进进程在线程里执行
from test_backend_cloud import _patch_cloud_handles, _write_feature
from test_main import _fake_schedule_factory, advanced  # noqa: F401 —— advanced 是夹具
from test_settle_cloud import CLOUD, PAST, R5, _written_in_another_format, cloud  # noqa: F401 —— cloud 是夹具


def _seed_local_run(tmp_path: Path, monkeypatch) -> tuple[Path, str]:
    """用假 schedule 真实执行一次本机 run，落下本机这个 run 记录格式版本的 run_meta.json；返回 (报告目录, run_id)。"""
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    reports = tmp_path / "reports"
    assert m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(reports), "--quiet"]) == 0
    run_dir = next(d for d in reports.iterdir() if d.is_dir())
    return reports, run_dir.name


def _rewrite_schema(reports: Path, run_id: str, version, cli_version="9.9.0") -> None:
    """改写 run_meta.json 头里的两项：version 为 None 即删去 schema_version，cli_version 为 `...` 即删去 cli_version。"""
    path = reports / run_id / "run_meta.json"
    d = json.loads(path.read_text(encoding="utf-8"))
    if version is None:
        d.pop("schema_version")
    else:
        d["schema_version"] = version
    if cli_version is ...:
        d.pop("cli_version")
    else:
        d["cli_version"] = cli_version
    path.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


def _as_detached_run_in_progress(reports: Path, run_id: str) -> Path:
    """把前台 run 产出的 seed 改成 submit 提交、推进到一半的形态：带后台执行的标记，run 与各 job 都在执行、没有结束时刻（模拟后台推进
    进程中途被结束），执行中的 job 也就没有点名判定明细。返回运行态文件的路径。"""
    path = reports / run_id / "run_state.json"
    st = json.loads(path.read_text(encoding="utf-8"))
    st["status"] = "running"
    st["detached"] = True
    st.pop("ended_at", None)
    for job in st["jobs"]:
        job["status"] = "running"
        job.pop("result_id", None)
    path.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    return path


def _drop_a_target_key(reports: Path, run_id: str) -> None:
    """同版本下的形态违约：真的从 run_meta.json 删掉一个 job 的 target 键。"""
    path = reports / run_id / "run_meta.json"
    d = json.loads(path.read_text(encoding="utf-8"))
    d["jobs"][0].pop("target")
    path.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


def test_fresh_run_writes_current_schema_and_status_explain_read_it(tmp_path, monkeypatch, capsys):
    """前台 run 写下的运行定义带本机的记录格式版本与本 CLI 的 worker 协议版本（ADR 0037 决策 7「运行定义记下 worker_protocol_version」）。"""
    reports, run_id = _seed_local_run(tmp_path, monkeypatch)
    d = json.loads((reports / run_id / "run_meta.json").read_text(encoding="utf-8"))
    assert d["schema_version"] == RUN_RECORD_FORMAT_VERSION and "cli_version" in d and d["session_warmup_url"] is None
    assert d["worker_protocol_version"] == WORKER_PROTOCOL_VERSION
    assert m.main(["status", run_id, "--report-dir", str(reports)]) == 0
    assert m.main(["explain", run_id, "--report-dir", str(reports)]) == 0


def test_local_submit_records_this_cli_worker_protocol_in_the_definition(tmp_path, capsys, inline_children, advanced):
    """本机 submit 的后台推进进程建 run 时，运行定义记下本 CLI 的 worker 协议版本：写下的与交给推进的是同一份。"""
    reports = tmp_path / "reports"
    assert m.main(["submit", str(_write_feature(tmp_path)), "--report-dir", str(reports)]) == 0
    inline_children.settle()
    run_id = capsys.readouterr().out.strip()
    d = json.loads((reports / run_id / "run_meta.json").read_text(encoding="utf-8"))
    assert d["worker_protocol_version"] == WORKER_PROTOCOL_VERSION
    assert [meta.worker_protocol_version for meta in advanced] == [WORKER_PROTOCOL_VERSION]


@pytest.mark.parametrize("value", [..., None, str(WORKER_PROTOCOL_VERSION), float(WORKER_PROTOCOL_VERSION), True],
                         ids=["absent", "null", "a-string", "a-float", "a-bool"])
def test_a_worker_protocol_version_that_is_absent_or_not_an_integer_is_a_malformed_definition(tmp_path, monkeypatch, capsys,
                                                                                             value):
    """运行定义里的 worker_protocol_version 缺键、为 null 或不是整数，是读整份运行定义时才发现的形态违约（ADR 0037 决策 7 总则 1、
    「查看与处置的出口」）：explain 以退出码 2 结束、说明这条提交记录读不出，不当作协议版本不同、也不落进补取的提示；只读头的 status
    不读它，照常显示。"""
    reports, run_id = _seed_local_run(tmp_path, monkeypatch)
    path = reports / run_id / "run_meta.json"
    d = json.loads(path.read_text(encoding="utf-8"))
    if value is ...:
        del d["worker_protocol_version"]
    else:
        d["worker_protocol_version"] = value
    path.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    capsys.readouterr()
    assert m.main(["explain", run_id, "--report-dir", str(reports)]) == 2
    cap = capsys.readouterr()
    assert cap.out == "" and cap.err.splitlines() == [m._definition_contract_message(run_id)]
    assert m.main(["status", run_id, "--report-dir", str(reports)]) == 0
    assert "Traceback" not in capsys.readouterr().err


def _other_format_sentence(run_id: str, found: int, writer: str) -> str:
    """查看与等待遇到别的格式写出的 run 时那一句（`run_status.format_mismatch_view_message` 的样例形态），本机的发行版本取 CLI 自己的。"""
    return (f"run {run_id} 的记录格式版本是 {found}（由 {gherkai_release(writer, '写出')}），"
            f"本机 {gherkai_release(m._installed_version(), '读写的是')} {RUN_RECORD_FORMAT_VERSION}，没有读取它的其余记录。"
            f"{DATA_VERSIONS_MUST_MATCH}")


@pytest.mark.parametrize("argv_head", [["status"], ["status", "--json"], ["status", "--wait"], ["status", "--wait", "--json"],
                                       ["explain"]],
                         ids=["status", "status-json", "status-wait", "status-wait-json", "explain"])
@pytest.mark.parametrize("version, found", [(RUN_RECORD_FORMAT_VERSION + 1, RUN_RECORD_FORMAT_VERSION + 1),
                                            (RUN_RECORD_FORMAT_VERSION - 1, RUN_RECORD_FORMAT_VERSION - 1), (None, 0)],
                         ids=["higher", "lower", "missing-key"])
def test_a_run_in_another_format_exits_2_with_one_sentence_whatever_the_direction(tmp_path, monkeypatch, capsys, argv_head,
                                                                                 version, found):
    """记录格式版本与本机不同（比本机大、比本机小、缺这个号读作 0）：三个查看入口都以退出码 2 结束，标准输出为空，标准错误恰是同一句：
    这个 run 的号与写出版本、本机的发行版本与号，末尾加固定话；不分方向，不给升级或换用版本的命令。带 --json 时同样只有标准错误这一句。"""
    reports, run_id = _seed_local_run(tmp_path, monkeypatch)
    capsys.readouterr()
    _rewrite_schema(reports, run_id, version, cli_version="9.9.0")
    cmd, *rest = argv_head
    assert m.main([cmd, run_id, *rest, "--report-dir", str(reports)]) == 2
    cap = capsys.readouterr()
    assert cap.out == "" and cap.err.splitlines() == [_other_format_sentence(run_id, found, "9.9.0")]


def _damage_the_submission_record(reports: Path, run_id: str, damage: str) -> None:
    """把 run_meta.json 改成 damage：higher / lower 的记录格式版本为 3 / 1、missing-key 删去这个号（写出版本都写 9.9.0）；not-json 写坏、
    not-utf-8 写进非 UTF-8 的字节、a-string 把号写成字符串 "2"。"""
    path = reports / run_id / "run_meta.json"
    if damage in ("higher", "lower", "missing-key"):
        _rewrite_schema(reports, run_id, {"higher": 3, "lower": 1, "missing-key": None}[damage], cli_version="9.9.0")
    elif damage == "not-json":
        path.write_text("{not json", encoding="utf-8")
    elif damage == "not-utf-8":
        path.write_bytes(b'{"schema_version": 2, "cli_version": "\xff\xfe"}')
    else:
        assert damage == "a-string", damage
        _rewrite_schema(reports, run_id, "2")


@pytest.mark.parametrize("flags", [(), ("--json",)], ids=["text", "json"])
@pytest.mark.parametrize("damage, found", [("higher", 3), ("lower", 1), ("missing-key", 0), ("not-json", None),
                                           ("not-utf-8", None), ("a-string", None)])
def test_explain_and_explain_json_say_the_one_sentence_of_the_submission_record(tmp_path, monkeypatch, capsys, flags, damage,
                                                                                found):
    """本机 explain 与 explain --json 遇到别的格式写出的 run（记录格式版本比本机的 2 大、小或缺号读作 0）与读得到而读不出的提交记录
    （不是 JSON、不是 UTF-8、号是字符串）：两种形态都以退出码 2 结束，标准输出为空，标准错误恰是那一句（ADR 0037 决策 7「说明的要点」表
    「查看或等待：记录格式不同」一行、「查看与处置的出口」）。--json 不把这一句换成别的输出，调用方据它分得清版本不合与提交记录损坏。
    期望的整句照 ADR 手写，本机的发行版本经 `_installed_version` 定为 1.5.0。"""
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")
    reports, run_id = _seed_local_run(tmp_path, monkeypatch)
    capsys.readouterr()
    _damage_the_submission_record(reports, run_id, damage)
    rc = m.main(["explain", run_id, *flags, "--report-dir", str(reports)])
    cap = capsys.readouterr()
    if found is None:
        told = f"run {run_id} 的提交记录不完整或形态不对，本命令不能显示它。\n"
    else:
        told = (f"run {run_id} 的记录格式版本是 {found}（由 gherkai 9.9.0 写出），本机 gherkai 1.5.0 读写的是 2，没有读取它的其余记录。"
                "数据版本相同的两方才能一起使用。\n")
    assert (rc, cap.out, cap.err) == (2, "", told)


@pytest.mark.parametrize("cmd", ["status", "explain"])
@pytest.mark.parametrize("writer", [None, 17], ids=["null", "a-number"])
def test_a_writer_version_that_is_not_a_string_is_written_as_unknown(tmp_path, monkeypatch, capsys, cmd, writer):
    """头里的写出版本不是字符串（含 null）算取不到，说明里写「未知」（ADR 0037 决策 7「提交记录里另记的两项」）；它不算头的形态违约：
    记录格式与本机相同时 status 与 explain 照常显示（读整份运行定义的 explain 同样不因它拒绝），不同时给的仍是记录格式版本那一句。"""
    reports, run_id = _seed_local_run(tmp_path, monkeypatch)
    _rewrite_schema(reports, run_id, RUN_RECORD_FORMAT_VERSION, cli_version=writer)
    capsys.readouterr()
    assert m.main([cmd, run_id, "--report-dir", str(reports)]) == 0
    assert "Traceback" not in capsys.readouterr().err
    _rewrite_schema(reports, run_id, RUN_RECORD_FORMAT_VERSION + 1, cli_version=writer)
    assert m.main([cmd, run_id, "--report-dir", str(reports)]) == 2
    assert capsys.readouterr().err.splitlines() == [_other_format_sentence(run_id, RUN_RECORD_FORMAT_VERSION + 1, None)]


@pytest.mark.parametrize("cmd", ["status", "explain"])
def test_a_header_without_the_writer_version_key_is_written_as_unknown(tmp_path, monkeypatch, capsys, cmd):
    """头里没有 cli_version 这个键同样算写出版本取不到（ADR 0037 决策 7「提交记录里另记的两项」）：记录格式与本机不同时，读头的
    status 与 explain 都给记录格式版本那一句、在原位写「未知」，不因缺这个键出错。"""
    reports, run_id = _seed_local_run(tmp_path, monkeypatch)
    _rewrite_schema(reports, run_id, RUN_RECORD_FORMAT_VERSION + 1, cli_version=...)
    capsys.readouterr()
    assert m.main([cmd, run_id, "--report-dir", str(reports)]) == 2
    cap = capsys.readouterr()
    assert cap.out == "" and cap.err.splitlines() == [_other_format_sentence(run_id, RUN_RECORD_FORMAT_VERSION + 1, None)]


@pytest.mark.parametrize("damage", ["newer-schema", "not-json", "deleted"])
def test_background_advancer_advances_the_definition_it_generated_without_reading_it_back(tmp_path, monkeypatch, capsys,
                                                                                         inline_children, advanced, damage):
    """本机后台推进进程用自己生成的那份运行定义推进，不从记录读回（ADR 0035 决策 3「本机 `submit`」）：建 run 之后记录里的运行定义被
    改成别的记录格式版本、写坏或删去，它照常回报建成，交给推进的仍是写下时的那一份，运行态不被改写成结束。"""
    reports = tmp_path / "reports"
    real_assemble = detached.assemble_local_run
    written: list = []

    def assemble_then_damage(meta, report_dir, **kw):
        parts = real_assemble(meta, report_dir, **kw)
        written.append(LocalRunStore(reports).load_run_meta(meta.run_id))  # 建 run 写下的那一份
        path = reports / meta.run_id / "run_meta.json"
        if damage == "newer-schema":
            _rewrite_schema(reports, meta.run_id, RUN_RECORD_FORMAT_VERSION + 1)
        elif damage == "not-json":
            path.write_text("{", encoding="utf-8")
        else:
            path.unlink()
        return parts

    monkeypatch.setattr(detached, "assemble_local_run", assemble_then_damage)
    assert m.main(["submit", str(_write_feature(tmp_path)), "--report-dir", str(reports)]) == 0
    inline_children.settle()
    [meta] = written
    assert capsys.readouterr().out == f"{meta.run_id}\n"
    assert inline_children.only().returncode == 0 and advanced == [meta]
    state = LocalRunStore(reports).load_run_state(meta.run_id)
    assert (state.status, state.message, state.ended_at) == (Status.PENDING, None, None)


# 云端查看与等待的六种入口（ADR 0037 决策 7「各入口比什么」表「查看」一行）
_CLOUD_VIEWS = {"status": [], "status-json": ["--json"], "status-wait": ["--wait"], "status-wait-json": ["--wait", "--json"],
                "explain": [], "explain-json": ["--json"]}


@pytest.mark.parametrize("view", list(_CLOUD_VIEWS))
@pytest.mark.parametrize("version, found", [(3, 3), (1, 1), (None, 0)], ids=["higher", "lower", "missing"])
def test_cloud_views_of_a_run_in_another_format_say_one_sentence_after_reading_only_the_header(cloud, monkeypatch, capsys, view,
                                                                                            version, found):
    """云端（moto）META 顶层与 meta_json 里的记录格式版本同为 3、同为 1 或都删去（读作 0），写出版本 9.9.0：status、status --json、
    status --wait、status --wait --json、explain、explain --json 都以退出码 2 结束，标准输出为空，标准错误恰是那一句（与本机同式，期望照
    ADR 手写，本机的发行版本定为 1.5.0）。发出的请求整份比对：开头读一次后端的数据版本，再读一次 META——status 与 explain 只取头里的
    三项（记录格式版本、写出版本、期限），status --wait 读整个 META；没有对 STATE 与状态分组索引的读，没有对产物桶的请求，不进入等待，
    记录不变。"""
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")
    cloud.run(R5, PAST)
    _written_in_another_format(cloud, R5, version)
    before = {kind: cloud.item(R5, kind) for kind in ("META", "STATE")}
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("别的格式写出的 run 不进入等待"))
    requests = aws_requests(monkeypatch)
    cmd = view.split("-")[0]

    assert cli_exit(capsys, [cmd, R5, *CLOUD, *_CLOUD_VIEWS[view]]) == Exit(
        2, "", f"run {R5} 的记录格式版本是 {found}（由 gherkai 9.9.0 写出），本机 gherkai 1.5.0 读写的是 2，没有读取它的其余记录。"
               "数据版本相同的两方才能一起使用。\n")
    meta_read = {"TableName": "gherkai-runs", "Key": {"run_id": R5, "item_type": "META"}, "ConsistentRead": True}
    if "wait" not in view:
        meta_read.update(ProjectionExpression="#sv, #cv, #dl",
                         ExpressionAttributeNames={"#sv": "schema_version", "#cv": "cli_version", "#dl": "deadline_at"})
    assert list(requests) == [AwsRequest("ssm", "GetParameter", {"Name": "/gherkai-backend/data-versions"}),
                              AwsRequest("dynamodb", "GetItem", meta_read)]
    assert {kind: cloud.item(R5, kind) for kind in ("META", "STATE")} == before
    assert cloud.lam.calls == []


def test_schema_gate_runs_before_the_state_file_is_parsed(tmp_path, monkeypatch, capsys):
    """别的格式写出的 run 目录连运行态的形状都不保证：先比记录格式版本，再读运行态——否则那一句会变成一个解析异常。"""
    reports, run_id = _seed_local_run(tmp_path, monkeypatch)
    _rewrite_schema(reports, run_id, RUN_RECORD_FORMAT_VERSION + 1)
    state = reports / run_id / "run_state.json"
    d = json.loads(state.read_text(encoding="utf-8"))
    d["status"] = "teleported"
    state.write_text(json.dumps(d), encoding="utf-8")
    for cmd in ("status", "explain"):
        assert m.main([cmd, run_id, "--report-dir", str(reports)]) == 2
        assert capsys.readouterr().err.splitlines()[-1] == _other_format_sentence(run_id, RUN_RECORD_FORMAT_VERSION + 1, "9.9.0")


def _release_on_the_second_poll(monkeypatch, lock_holder) -> list:
    """把等待中的轮询间隔换成不真等的函数：间隔分成的每一小段都不超过 0.2 秒，凑满一个轮询间隔记一次（记下这个间隔的长度）；第二个间隔
    凑满时放开 seed 那次 run 留下的锁（等于执行它的进程已退出）。"""
    import time as _time

    polls: list = []
    slices: list = []

    def sleep(s):
        assert 0 < s <= 0.2, s
        slices.append(s)
        if round(sum(slices), 6) >= m._LOCAL_WAIT_POLL_S:
            polls.append(round(sum(slices), 6))
            slices.clear()
            if len(polls) == 2:
                lock_holder.close_all()

    monkeypatch.setattr(_time, "sleep", sleep)
    return polls


def test_status_wait_settles_a_run_with_a_contract_violating_definition_and_then_shows_like_status(
        tmp_path, monkeypatch, capsys, lock_holder):
    """`status --wait` 遇到同版本下形态违约的提交记录（不是别的版本写出，这里是一个 job 少了 target 键）：期限读不出、只凭锁，说明一次
    之后接着等待；执行它的进程退出（锁放开）即处置，先说已记为已结束、报告没有生成，再按不带 --wait 的 status 的显示规则显示：显示只核
    提交记录的头，头读得出，所以照常显示终态、以 1 结束，不打回溯（ADR 0054 决策八「等待中的 status --wait」）。"""
    reports, run_id = _seed_local_run(tmp_path, monkeypatch)
    capsys.readouterr()
    _drop_a_target_key(reports, run_id)
    _as_detached_run_in_progress(reports, run_id)
    report = (reports / run_id / "index.html").read_bytes()  # seed 那次前台 run 结束时写的报告
    polls = _release_on_the_second_poll(monkeypatch, lock_holder)
    assert m.main(["status", run_id, "--wait", "--report-dir", str(reports)]) == 1
    cap = capsys.readouterr()
    lines = cap.err.splitlines()
    assert "Traceback" not in cap.err and polls == [1.0, 1.0]
    assert lines[0].startswith(f"run {run_id} 的提交记录不完整或形态不对，不知道它允许运行到什么时候")
    assert lines[1].startswith(f"本命令已把 run {run_id} 记为已结束：执行它的 gherkai 进程已退出；报告没有生成：")
    assert not any(ln.startswith("报告:") for ln in lines)  # 报告没有生成：不给报告的位置
    assert cap.out.splitlines()[0] == f"run {run_id}: aborted"
    state = LocalRunStore(reports).load_run_state(run_id)
    assert (state.status, state.message) == (Status.ABORTED, "执行这个 run 的 gherkai 进程已退出（已记为已结束）")
    assert (reports / run_id / "index.html").read_bytes() == report  # 运行定义读不出：处置没有生成新的报告


@pytest.mark.parametrize("damage, told, shown", [("not-json", "提交记录不完整或形态不对", 2), ("deleted", "提交记录不存在", 1)])
def test_status_wait_settles_a_run_whose_definition_is_unreadable_or_gone(tmp_path, monkeypatch, capsys, lock_holder,
                                                                          damage, told, shown):
    """提交记录不是合法 JSON，或已被删去：不是别的版本写出，期限读不出、只凭锁；等待中说明一次，执行它的进程退出即处置。之后显示时
    沿用不带 --wait 的 status 的规则：提交记录不完整的以 2 结束，不存在的照常显示、按终态（aborted）以 1 结束。不出现读写记录失败的那一句、
    不打回溯，报告没有生成。"""
    reports, run_id = _seed_local_run(tmp_path, monkeypatch)
    capsys.readouterr()
    _as_detached_run_in_progress(reports, run_id)
    path = reports / run_id / "run_meta.json"
    if damage == "not-json":
        path.write_text("{", encoding="utf-8")
    else:
        path.unlink()
    _release_on_the_second_poll(monkeypatch, lock_holder)
    assert m.main(["status", run_id, "--wait", "--report-dir", str(reports)]) == shown
    err = capsys.readouterr().err
    assert "Traceback" not in err and "读写" not in err
    assert err.splitlines()[0].startswith(f"run {run_id} 的{told}，不知道它允许运行到什么时候")
    assert "报告没有生成" in err.splitlines()[1]
    assert LocalRunStore(reports).load_run_state(run_id).status is Status.ABORTED

@pytest.mark.parametrize("argv_head", [["status"], ["status", "--wait"], ["explain"]], ids=["status", "status-wait", "explain"])
def test_header_stage_contract_violation_exits_2_and_leaves_the_run_untouched(tmp_path, monkeypatch, capsys, argv_head):
    """读头阶段的形态违约（记录格式版本不是整数）：三个本机读端都以退出码 2 结束并说明这条提交记录读不出，不是裸异常；说明不带读端的
    异常文字，也不说用写出它的版本查看；运行态不被改动、不写 run 级消息（本机读端有退出码可交）。"""
    reports, run_id = _seed_local_run(tmp_path, monkeypatch)
    _rewrite_schema(reports, run_id, True)
    before = (reports / run_id / "run_state.json").read_text(encoding="utf-8")
    capsys.readouterr()
    cmd, *rest = argv_head
    assert m.main([cmd, run_id, *rest, "--report-dir", str(reports)]) == 2
    assert capsys.readouterr().err.splitlines() == [f"run {run_id} 的提交记录不完整或形态不对，本命令不能显示它。"]
    assert (reports / run_id / "run_state.json").read_text(encoding="utf-8") == before


@pytest.mark.parametrize("cmd", ["status", "explain"])
def test_a_submission_record_that_is_not_utf8_exits_2_without_a_traceback(tmp_path, monkeypatch, capsys, cmd):
    """本机 run_meta.json 不是合法的 UTF-8：读到了内容而解析不了，与不是 JSON 同走「提交记录读不出」的出口（ADR 0037 决策 7「查看与
    处置的出口」），以退出码 2 结束、说明那一句，不打出解码错误的回溯。"""
    reports, run_id = _seed_local_run(tmp_path, monkeypatch)
    (reports / run_id / "run_meta.json").write_bytes(b'{"schema_version": 2, "cli_version": "\xff\xfe"}')
    capsys.readouterr()
    assert m.main([cmd, run_id, "--report-dir", str(reports)]) == 2
    cap = capsys.readouterr()
    assert "Traceback" not in cap.err and cap.err.splitlines() == [f"run {run_id} 的提交记录不完整或形态不对，本命令不能显示它。"]


def test_cloud_status_and_explain_report_header_contract_violation_with_exit_2(monkeypatch, capsys):
    """云端两个读端读 META 头时的形态违约（记录格式版本不是整数）：以退出码 2 结束并说明，不是裸异常；之后不再读运行态。"""
    reads: list = []

    class _Table:
        def get_item(self, **kw):
            reads.append(kw["Key"]["item_type"])
            if kw["Key"]["item_type"] == "META":
                return {"Item": {"run_id": "r1", "item_type": "META", "schema_version": True, "cli_version": "1.5.0"}}
            raise AssertionError("头读不出来时不该再读运行态")

    _patch_cloud_handles(monkeypatch, [])
    monkeypatch.setattr(m.compose, "_make_ddb_table", lambda table, *, region, profile: _Table())
    for argv in (["status", "r1", "--backend", "cloud", "--region", "us-east-1"], ["explain", "r1", "--backend", "cloud", "--region", "us-east-1"]):
        reads.clear()
        assert m.main(argv) == 2
        assert capsys.readouterr().err.splitlines()[-1] == "run r1 的提交记录不完整或形态不对，本命令不能显示它。" and reads == ["META"]
