"""`list-runs` 对记录格式的标注在两个后端上的人读与机读输出（ADR 0041 决策七「人读形态」「机读形态」「写出版本的标记」）。

同一组原始记录分别写进本机的报告目录与 moto 上的 runs 表（取 `test_settle_cloud` 的 `cloud` 夹具：带状态分组索引的表、写着本方三个
数据版本的参数、可调的墙钟），两边各经真实的运行存储与命令入口列出，断言两个后端给出相同的行与相同的表格上方说明。记录覆盖版本列与
状态列的各种写法：与本机同格式、写出版本不是字符串、别的记录格式写出、头里没有记录格式版本（读作 0）、没有提交记录、头里的记录格式版本
不是整数（头读不到），以及三种无法读取的行。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import gherkai_cli.__main__ as m
from gherkai_core.adapters.run_store import ddb as ddb_module
from gherkai_core.model import Status
from gherkai_core.serialize import RUN_RECORD_FORMAT_VERSION

from test_main import _table_row
from test_settle_cloud import CLOUD, cloud  # noqa: F401 —— cloud 是夹具

_RELEASE = "1.5.0"  # 本机的发行版本
_DEADLINE = "2030-01-02T00:00:00+00:00"  # 各提交记录里的运行期限（只对与本机同格式的 run 读）
_THIS = (RUN_RECORD_FORMAT_VERSION, _RELEASE)
_OTHER = (1, "1.4.9")
_NO_NUMBER = "no-number"  # 头里没有记录格式版本与写出版本（1.5 之前写出的形态）


def _state(run_id: str, status, jobs, **extra) -> dict:
    """本机形态的原始运行态（run_state.json 的内容），jobs 是（scope_id, 状态）的序列。"""
    return {"run_id": run_id, "status": status, "started_at": "2030-01-01T10:00:00+00:00", "claim_count": 0,
            "jobs": [{"scope_id": sid, "status": st} for sid, st in jobs], **extra}


# 自新到旧：每项是（运行态, 头, 云端的状态分组）；头为 None 时没有提交记录，状态分组为 None 时取由 run 级状态派生的值
_RECORDS = [
    (_state("20300101T000009Z-t00001", "passed", [("a", "passed")], detached=True, ended_at="2030-01-01T10:05:00+00:00"),
     _THIS, None),
    (_state("20300101T000008Z-t00002", "running", [("a", "running"), ("b", "pending")]), (RUN_RECORD_FORMAT_VERSION, 17), None),
    (_state("20300101T000007Z-o00001", "failed", [("a", "failed")], ended_at="2030-01-01T10:30:00+00:00",
            message="后端写下的说明", future={"x": 1}), _OTHER, None),
    (_state("20300101T000006Z-z00001", "passed", [("a", "passed")], ended_at="2030-01-01T11:00:00+00:00"), _NO_NUMBER, None),
    (_state("20300101T000005Z-n00001", "running", [("a", "running")]), None, None),
    (_state("20300101T000004Z-u00001", "running", [("a", "running")]), ("x", _RELEASE), None),  # 头读不到，头里另有合法的期限
    (_state("20300101T000004Z-b00001", "passed", [("a", "paused")]), _THIS, None),             # 本格式，job 状态不认识
    (_state("20300101T000003Z-b00002", "passed", [("a", "passed")], message={"t": 1}), _OTHER, None),  # 别的格式，说明不是字符串
    (_state("20300101T000002Z-b00003", "paused", [("a", "passed")]), None, "passed"),           # run 级状态读不出
]


def _seed(root: Path, table) -> None:
    """把 `_RECORDS` 写进本机的报告目录与云端的 runs 表：云端的 jobs 换成以 scope_id 为键的 Map、带写入序号 0；头写成本机的
    run_meta.json 与云端的 META item，两边同一组键。"""
    for state, header, group in _RECORDS:
        run_id = state["run_id"]
        run_dir = root / run_id
        run_dir.mkdir(parents=True)
        (run_dir / "run_state.json").write_text(json.dumps(state), encoding="utf-8")
        item = {**state, "item_type": "STATE", "write_seq": 0,
                "jobs": {e["scope_id"]: {"status": e["status"]} for e in state["jobs"]}}
        if group is None:
            group = ddb_module.status_group(Status(state["status"]))
        table.put_item(Item={**item, "status_group": group})
        if header is None:
            continue
        head = {"deadline_at": _DEADLINE}
        if header is not _NO_NUMBER:
            head.update(schema_version=header[0], cli_version=header[1])
        (run_dir / "run_meta.json").write_text(json.dumps(head), encoding="utf-8")
        table.put_item(Item={"run_id": run_id, "item_type": "META", **head})


def _list_runs(capsys, argv: list[str]) -> str:
    rc = m.main(["list-runs", *argv])
    cap = capsys.readouterr()
    assert rc == 0, cap.err
    return cap.out


@pytest.fixture
def both(cloud, tmp_path, monkeypatch, request):  # noqa: F811 —— cloud 是夹具
    """同一组记录写进两个后端，返回两个后端的定位参数（本机，云端）。本机时区钉在 UTC+8，本机的发行版本取 `_RELEASE`。"""
    import time as _time

    monkeypatch.setenv("TZ", "Asia/Shanghai")
    _time.tzset()
    request.addfinalizer(lambda: (monkeypatch.undo(), _time.tzset()))
    monkeypatch.setattr(m, "_installed_version", lambda: _RELEASE)
    root = tmp_path / "reports"
    _seed(root, cloud.table)
    return ["--backend", "local", "--report-dir", str(root)], CLOUD


def test_list_runs_json_gives_the_same_items_on_both_backends(both, capsys):
    """--json：顶层带本机的发行版本与记录格式版本；每项恒带两个版本键，无法读取的项同样带；标出记录格式的项只带由运行态的公共部分推出
    的键，不带 detached 与 deadline_at。两个后端对同一组记录给出相同的 runs。"""
    local, cloud_argv = both
    local_doc = json.loads(_list_runs(capsys, [*local, "--json"]))
    cloud_doc = json.loads(_list_runs(capsys, [*cloud_argv, "--json"]))
    for doc in (local_doc, cloud_doc):
        assert (doc["cli_version"], doc["run_record_format_version"]) == (_RELEASE, RUN_RECORD_FORMAT_VERSION)
    assert local_doc["runs"] == cloud_doc["runs"]
    started = "2030-01-01T10:00:00+00:00"
    assert local_doc["runs"] == [
        {"run_id": "20300101T000009Z-t00001", "status": "passed", "started_at": started, "ended_at": "2030-01-01T10:05:00+00:00",
         "job_counts": {"passed": 1}, "deadline_at": _DEADLINE, "detached": True, "cli_version": _RELEASE,
         "run_record_format_version": RUN_RECORD_FORMAT_VERSION},
        # 写出版本不是字符串：机读为 null，记录格式版本照旧，不标成记录格式未知
        {"run_id": "20300101T000008Z-t00002", "status": "running", "started_at": started,
         "job_counts": {"pending": 1, "running": 1}, "deadline_at": _DEADLINE, "detached": False, "cli_version": None,
         "run_record_format_version": RUN_RECORD_FORMAT_VERSION},
        {"run_id": "20300101T000007Z-o00001", "status": "failed", "started_at": started, "ended_at": "2030-01-01T10:30:00+00:00",
         "message": "后端写下的说明", "job_counts": {"failed": 1}, "cli_version": "1.4.9", "run_record_format_version": 1},
        {"run_id": "20300101T000006Z-z00001", "status": "passed", "started_at": started, "ended_at": "2030-01-01T11:00:00+00:00",
         "job_counts": {"passed": 1}, "cli_version": None, "run_record_format_version": 0},
        {"run_id": "20300101T000005Z-n00001", "status": "running", "started_at": started, "job_counts": {"running": 1},
         "cli_version": None, "run_record_format_version": None},
        # 头里的记录格式版本不是整数：头读不到，与没有提交记录的一样，不带头里的期限
        {"run_id": "20300101T000004Z-u00001", "status": "running", "started_at": started, "job_counts": {"running": 1},
         "cli_version": None, "run_record_format_version": None},
        {"run_id": "20300101T000004Z-b00001", "unreadable": True, "cli_version": _RELEASE,
         "run_record_format_version": RUN_RECORD_FORMAT_VERSION},
        {"run_id": "20300101T000003Z-b00002", "unreadable": True, "cli_version": "1.4.9", "run_record_format_version": 1},
        {"run_id": "20300101T000002Z-b00003", "unreadable": True, "cli_version": None, "run_record_format_version": None},
    ]


def test_list_runs_table_marks_record_formats_the_same_way_on_both_backends(both, capsys):
    """人读表格：版本列只给写出版本（取不到为「未知」），与本机不同格式的行标「（记录格式 N）」、头读不到的标「（记录格式未知）」；
    无法读取的行按记录格式写两种；表格上方两种说明各一句。两个后端对同一组记录给出相同的输出。"""
    local, cloud_argv = both
    out = _list_runs(capsys, local)
    assert _list_runs(capsys, cloud_argv) == out
    lines = out.splitlines()
    assert lines[:2] == [f"本机 gherkai {_RELEASE} 读写的 run 记录格式版本是 {RUN_RECORD_FORMAT_VERSION}；"
                         "记录格式版本与之不同的 run，本机的 gherkai 不能查看细节或处置。",
                         "标为记录格式未知的 run，它的提交记录不存在或读不出，能否查看与处置以 status 与 settle-runs 给出的为准。"]
    assert lines[2].startswith("╭")
    rows = {state["run_id"]: _table_row(out, state["run_id"])[1:] for state, _h, _g in _RECORDS}
    # 列：状态、开始、结束、已运行、允许运行至、job、版本、提示；墙钟是夹具的 2030-01-01T12:00Z，本机时区 UTC+8
    assert rows["20300101T000009Z-t00001"] == ["passed", "2030-01-01 18:00:00", "2030-01-01 18:05:00", "5m00s",
                                               "2030-01-02 08:00:00", "1", _RELEASE, ""]
    assert rows["20300101T000008Z-t00002"] == ["running", "2030-01-01 18:00:00", "-", "2h00m（还剩 12h00m）",
                                               "2030-01-02 08:00:00", "2（pending 1 · running 1）", "未知", ""]
    # 标出记录格式的行：状态、时刻、job 计数与说明取自运行态的公共部分，不读期限
    assert rows["20300101T000007Z-o00001"] == ["failed", "2030-01-01 18:00:00", "2030-01-01 18:30:00", "30m00s", "-", "1",
                                               "1.4.9（记录格式 1）", "后端写下的说明"]
    assert rows["20300101T000006Z-z00001"][4:7] == ["-", "1", "未知（记录格式 0）"]
    assert rows["20300101T000005Z-n00001"] == ["running", "2030-01-01 18:00:00", "-", "2h00m", "-", "1", "未知（记录格式未知）", ""]
    assert rows["20300101T000004Z-b00001"] == ["无法读取（记录可能已损坏）", "-", "-", "-", "-", "-", _RELEASE, ""]
    assert rows["20300101T000003Z-b00002"] == ["无法读取（记录格式 1）", "-", "-", "-", "-", "-", "1.4.9（记录格式 1）", ""]
    assert rows["20300101T000002Z-b00003"] == ["无法读取（记录格式未知）", "-", "-", "-", "-", "-", "未知（记录格式未知）", ""]
