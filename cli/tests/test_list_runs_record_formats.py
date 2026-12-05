"""`list-runs` 对记录格式的标注在两个后端上的人读与机读输出（ADR 0041 决策七「人读形态」「机读形态」「写出版本的标记」）。

同一组原始记录分别写进本机的报告目录与 moto 上的 runs 表（取 `test_settle_cloud` 的 `cloud` 夹具：带状态分组索引的表、写着本方三个
数据版本的参数、可调的墙钟），两边各从命令行的 main 列出，退出码、整个标准输出与整个标准错误都与这里写出的期望相比：人读形态比解析出的
表格上方各行与整份单元格，机读形态先由 `json_doc` 核对标准输出恰是一份按 CLI 的写法写出的文档，再比读出的整份文档，每个值连同类型
（`_typed`）。记录覆盖版本列与状态列的各种写法：与本机同格式、写出版本是数字或头里没有这个键、别的记录格式写出、头里没有记录格式版本
（读作 0）、没有提交记录、头里的记录格式版本是字符串（头读不到），以及三种无法读取的行。只有本机才有的两种（提交记录的内容不是 JSON、
运行态的内容不是 JSON）另在本机上列出。云端 --json 的顶层另在 moto 上建的前缀 vfy- 的 runs 表上列出。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import gherkai_cli.__main__ as m
from gherkai_core.adapters.run_store import ddb as ddb_module
from gherkai_core.model import Status
from gherkai_runtime import data_versions, names

from _exits import Table, cli_exit, installed_as, json_doc, parse_output
from test_settle_cloud import CLOUD, NOW, cloud  # noqa: F401 —— cloud 是夹具

_RELEASE = "1.5.0"  # 本机的发行版本
_DEADLINE = "2030-01-02T00:00:00+00:00"  # 写进每份提交记录的运行期限（只对与本机同格式的 run 读）
_STARTED = "2030-01-01T10:00:00+00:00"


def _state(run_id: str, status, jobs, **extra) -> dict:
    """本机形态的原始运行态（run_state.json 的内容），jobs 是（scope_id, 状态）的序列。"""
    return {"run_id": run_id, "status": status, "started_at": _STARTED, "claim_count": 0,
            "jobs": [{"scope_id": sid, "status": st} for sid, st in jobs], **extra}


# 自新到旧：每项是（运行态, 头, 云端的状态分组）。头是提交记录里期限之外的键，为 None 时没有提交记录；状态分组为 None 时取由 run 级
# 状态派生的值
_RECORDS = [
    (_state("20300101T000009Z-t00001", "passed", [("a", "passed")], detached=True, ended_at="2030-01-01T10:05:00+00:00"),
     {"schema_version": 2, "cli_version": "1.5.0"}, None),
    # 写出版本是数字；运行态里没有后台执行标记
    (_state("20300101T000008Z-t00002", "running", [("a", "running"), ("b", "pending")]), {"schema_version": 2, "cli_version": 17},
     None),
    (_state("20300101T000007Z-t00003", "running", [("a", "running")]), {"schema_version": 2}, None),  # 头里没有写出版本这个键
    (_state("20300101T000007Z-o00001", "failed", [("a", "failed")], detached=True, ended_at="2030-01-01T10:30:00+00:00",
            message="后端写下的说明", future={"x": 1}), {"schema_version": 3, "cli_version": "9.9.0"}, None),
    # 1.5 之前写出的头：只有期限，没有记录格式版本与写出版本
    (_state("20300101T000006Z-z00001", "passed", [("a", "passed")], ended_at="2030-01-01T11:00:00+00:00"), {}, None),
    (_state("20300101T000005Z-n00001", "running", [("a", "running")], detached=True), None, None),
    # 头里的记录格式版本是字符串：头读不到，头里另有合法的期限
    (_state("20300101T000004Z-u00001", "running", [("a", "running")], detached=True), {"schema_version": "2", "cli_version": "1.5.0"},
     None),
    (_state("20300101T000004Z-b00001", "passed", [("a", "paused")]), {"schema_version": 2, "cli_version": "1.5.0"}, None),  # job 状态不认识
    # 别的格式写出，run 级说明不是字符串
    (_state("20300101T000003Z-b00002", "passed", [("a", "passed")], message={"t": 1}), {"schema_version": 3, "cli_version": "9.9.0"},
     None),
    (_state("20300101T000002Z-b00003", "paused", [("a", "passed")]), None, "passed"),  # run 级状态读不出
]


def _seed_local(root: Path, records) -> None:
    """把记录写进本机的报告目录：运行态写成 run_state.json，头连同期限写成 run_meta.json。"""
    for state, header, _group in records:
        run_dir = root / state["run_id"]
        run_dir.mkdir(parents=True)
        (run_dir / "run_state.json").write_text(json.dumps(state), encoding="utf-8")
        if header is not None:
            (run_dir / "run_meta.json").write_text(json.dumps({"deadline_at": _DEADLINE, **header}), encoding="utf-8")


def _seed_cloud(table, records) -> None:
    """把同一组记录写进云端的 runs 表：jobs 换成以 scope_id 为键的 Map、带写入序号 0；头连同期限写成 META item，与本机同一组键。"""
    for state, header, group in records:
        run_id = state["run_id"]
        item = {**state, "item_type": "STATE", "write_seq": 0,
                "jobs": {e["scope_id"]: {"status": e["status"]} for e in state["jobs"]}}
        if group is None:
            group = ddb_module.status_group(Status(state["status"]))
        table.put_item(Item={**item, "status_group": group})
        if header is not None:
            table.put_item(Item={"run_id": run_id, "item_type": "META", "deadline_at": _DEADLINE, **header})


def _pin_local_time(monkeypatch, request) -> None:
    """本机时区钉在 UTC+8，本机的发行版本取 `_RELEASE`（定在包元数据这一层）：表格里的时刻按本机时区显示，钉住之后期望才不随执行测试的
    机器变化。"""
    import time as _time

    monkeypatch.setenv("TZ", "Asia/Shanghai")
    _time.tzset()
    request.addfinalizer(lambda: (monkeypatch.undo(), _time.tzset()))
    installed_as(monkeypatch, _RELEASE)


@pytest.fixture
def both(cloud, tmp_path, monkeypatch, request):  # noqa: F811 —— cloud 是夹具
    """`_RECORDS` 写进两个后端，返回本机的报告目录。墙钟是 cloud 夹具的 2030-01-01T12:00Z。"""
    _pin_local_time(monkeypatch, request)
    root = tmp_path / "reports"
    _seed_local(root, _RECORDS)
    _seed_cloud(cloud.table, _RECORDS)
    return root


@pytest.fixture
def local(tmp_path, monkeypatch, request):
    """只用本机的报告目录（还没有建），返回它。墙钟钉在与 cloud 夹具相同的 2030-01-01T12:00Z。"""
    _pin_local_time(monkeypatch, request)
    monkeypatch.setattr(m.compose, "now", lambda: NOW)
    return tmp_path / "reports"


def _local(root: Path) -> list[str]:
    return ["--backend", "local", "--report-dir", str(root)]


def _typed(value):
    """值连同每一个标量的类型：映射逐键展开，列表逐层展开并带上自己的类型，标量写成 (类型, 值)。--json 的文档按它比，true 与 1、2 与 2.0
    都不相等。"""
    if isinstance(value, dict):
        return {key: _typed(v) for key, v in value.items()}
    if isinstance(value, list):
        return list, [_typed(v) for v in value]
    return type(value), value


_NOTE_OTHER = "本机 gherkai 1.5.0 读写的 run 记录格式版本是 2；记录格式版本与之不同的 run，本机的 gherkai 不能查看细节或处置。"
_NOTE_UNKNOWN = "标为记录格式未知的 run，它的提交记录不存在或读不出，能否查看与处置以 status 与 settle-runs 给出的为准。"
_HEADER = ["run_id", "状态", "开始（本地）", "结束（本地）", "已运行", "允许运行至（本地）", "job", "版本"]  # 没有任何提示时提示列不出现
_HINTED = [*_HEADER, "提示"]

# 人读表格里的各行（提示列之外的格）：墙钟是 2030-01-01T12:00Z，本机时区 UTC+8
_ROW_SAME = ["20300101T000009Z-t00001", "passed", "2030-01-01 18:00:00", "2030-01-01 18:05:00", "5m00s", "2030-01-02 08:00:00", "1",
             "1.5.0"]
_ROW_OTHER = ["20300101T000007Z-o00001", "failed", "2030-01-01 18:00:00", "2030-01-01 18:30:00", "30m00s", "-", "1",
              "9.9.0（记录格式 3）"]
_ROW_NO_HEADER = ["20300101T000005Z-n00001", "running", "2030-01-01 18:00:00", "-", "2h00m", "-", "1", "未知（记录格式未知）"]


def test_list_runs_json_gives_the_same_items_on_both_backends(both, capsys):
    """--json：顶层是所查的落点、本机的发行版本与记录格式版本；每项恒带两个版本键，无法读取的项同样带；标出记录格式的项只带由运行态的
    公共部分推出的键，运行态带后台执行标记、头里有合法期限时同样不带 detached 与 deadline_at。两个后端对同一组记录给出相同的 runs，
    退出码 0、标准错误为空。"""
    runs = [
        {"run_id": "20300101T000009Z-t00001", "status": "passed", "started_at": _STARTED, "ended_at": "2030-01-01T10:05:00+00:00",
         "job_counts": {"passed": 1}, "deadline_at": "2030-01-02T00:00:00+00:00", "detached": True, "cli_version": "1.5.0",
         "run_record_format_version": 2},
        # 写出版本是数字或头里没有这个键：机读为 null，记录格式版本照旧，按本格式读（运行态没有后台执行标记读作 false）
        {"run_id": "20300101T000008Z-t00002", "status": "running", "started_at": _STARTED,
         "job_counts": {"pending": 1, "running": 1}, "deadline_at": "2030-01-02T00:00:00+00:00", "detached": False,
         "cli_version": None, "run_record_format_version": 2},
        {"run_id": "20300101T000007Z-t00003", "status": "running", "started_at": _STARTED, "job_counts": {"running": 1},
         "deadline_at": "2030-01-02T00:00:00+00:00", "detached": False, "cli_version": None, "run_record_format_version": 2},
        {"run_id": "20300101T000007Z-o00001", "status": "failed", "started_at": _STARTED, "ended_at": "2030-01-01T10:30:00+00:00",
         "message": "后端写下的说明", "job_counts": {"failed": 1}, "cli_version": "9.9.0", "run_record_format_version": 3},
        {"run_id": "20300101T000006Z-z00001", "status": "passed", "started_at": _STARTED, "ended_at": "2030-01-01T11:00:00+00:00",
         "job_counts": {"passed": 1}, "cli_version": None, "run_record_format_version": 0},
        {"run_id": "20300101T000005Z-n00001", "status": "running", "started_at": _STARTED, "job_counts": {"running": 1},
         "cli_version": None, "run_record_format_version": None},
        # 头里的记录格式版本是字符串：头读不到，与没有提交记录的一样，不带头里的期限
        {"run_id": "20300101T000004Z-u00001", "status": "running", "started_at": _STARTED, "job_counts": {"running": 1},
         "cli_version": None, "run_record_format_version": None},
        {"run_id": "20300101T000004Z-b00001", "unreadable": True, "cli_version": "1.5.0", "run_record_format_version": 2},
        {"run_id": "20300101T000003Z-b00002", "unreadable": True, "cli_version": "9.9.0", "run_record_format_version": 3},
        {"run_id": "20300101T000002Z-b00003", "unreadable": True, "cli_version": None, "run_record_format_version": None},
    ]
    local_got = cli_exit(capsys, ["list-runs", *_local(both), "--json"])
    cloud_got = cli_exit(capsys, ["list-runs", *CLOUD, "--json"])
    assert (local_got.code, _typed(json_doc(local_got.out)), local_got.err) == (0, _typed({
        "backend": "local", "report_dir": str(both.resolve()), "cli_version": "1.5.0", "run_record_format_version": 2,
        "runs": runs}), "")
    assert (cloud_got.code, _typed(json_doc(cloud_got.out)), cloud_got.err) == (0, _typed({
        "backend": "cloud", "prefix": "gherkai-", "region": "us-east-1", "ddb_table": "gherkai-runs", "cli_version": "1.5.0",
        "run_record_format_version": 2, "runs": runs}), "")


def test_list_runs_table_marks_record_formats_the_same_way_on_both_backends(both, capsys):
    """人读形态：版本列只给写出版本（取不到为「未知」），与本机不同格式的行标「（记录格式 N）」、头读不到的标「（记录格式未知）」；
    标出记录格式的行不读期限；无法读取的行按记录格式写两种。表格上方两种说明各一句、讲别的格式的在前。两个后端对同一组记录给出逐字
    相同的输出，退出码 0、标准错误为空。"""
    local_got = cli_exit(capsys, ["list-runs", *_local(both)])
    cloud_got = cli_exit(capsys, ["list-runs", *CLOUD])
    assert cloud_got == local_got
    assert (local_got.code, parse_output(local_got.out), local_got.err) == (0, [_NOTE_OTHER, _NOTE_UNKNOWN, Table(_HINTED, [
        [*_ROW_SAME, ""],
        ["20300101T000008Z-t00002", "running", "2030-01-01 18:00:00", "-", "2h00m（还剩 12h00m）", "2030-01-02 08:00:00",
         "2（pending 1 · running 1）", "未知", ""],
        ["20300101T000007Z-t00003", "running", "2030-01-01 18:00:00", "-", "2h00m（还剩 12h00m）", "2030-01-02 08:00:00", "1", "未知",
         ""],
        [*_ROW_OTHER, "后端写下的说明"],
        ["20300101T000006Z-z00001", "passed", "2030-01-01 18:00:00", "2030-01-01 19:00:00", "1h00m", "-", "1", "未知（记录格式 0）", ""],
        [*_ROW_NO_HEADER, ""],
        ["20300101T000004Z-u00001", "running", "2030-01-01 18:00:00", "-", "2h00m", "-", "1", "未知（记录格式未知）", ""],
        ["20300101T000004Z-b00001", "无法读取（记录可能已损坏）", "-", "-", "-", "-", "-", "1.5.0", ""],
        ["20300101T000003Z-b00002", "无法读取（记录格式 3）", "-", "-", "-", "-", "-", "9.9.0（记录格式 3）", ""],
        ["20300101T000002Z-b00003", "无法读取（记录格式未知）", "-", "-", "-", "-", "-", "未知（记录格式未知）", ""],
    ])], "")


def _records(*run_ids: str) -> list:
    by = {state["run_id"]: (state, header, group) for state, header, group in _RECORDS}
    return [by[run_id] for run_id in run_ids]


@pytest.mark.parametrize("run_ids, release, expected", [
    pytest.param(["20300101T000009Z-t00001", "20300101T000007Z-o00001"], "1.5.0",
                 [_NOTE_OTHER, Table(_HINTED, [[*_ROW_SAME, ""], [*_ROW_OTHER, "后端写下的说明"]])], id="other-format"),
    pytest.param(["20300101T000009Z-t00001", "20300101T000005Z-n00001"], "1.5.0",
                 [_NOTE_UNKNOWN, Table(_HEADER, [_ROW_SAME, _ROW_NO_HEADER])], id="no-submission-record"),
    pytest.param(["20300101T000009Z-t00001"], "1.5.0", [Table(_HEADER, [_ROW_SAME])], id="same-format-only"),
    # 本机的发行版本取不到：那一句里写「未知」，句式不变
    pytest.param(["20300101T000009Z-t00001", "20300101T000007Z-o00001"], None,
                 ["本机 gherkai 未知读写的 run 记录格式版本是 2；记录格式版本与之不同的 run，本机的 gherkai 不能查看细节或处置。",
                  Table(_HINTED, [[*_ROW_SAME, ""], [*_ROW_OTHER, "后端写下的说明"]])], id="other-format-release-unknown"),
])
def test_list_runs_gives_each_note_above_the_table_only_when_its_rows_are_listed(local, monkeypatch, capsys, run_ids, release,
                                                                                 expected):
    """表格上方的两种说明各自只在有对应的行时出现：只有别的格式的行时只有讲别的格式的一句，只有头读不到的行时只有另一句，只有本格式的
    行时没有说明。退出码 0、标准错误为空。发行版本定在包元数据这一层，取不到的一格即 gherkai 没有装成包。"""
    installed_as(monkeypatch, release)
    _seed_local(local, _records(*run_ids))
    got = cli_exit(capsys, ["list-runs", *_local(local)])
    assert (got.code, parse_output(got.out), got.err) == (0, expected, "")


def test_list_runs_marks_local_records_that_are_not_json_as_unknown_format(local, capsys):
    """本机的提交记录内容不是 JSON：头读不到，运行态读得出的行按「（记录格式未知）」列出，不带头里的期限与后台执行标记，两个版本键为
    null；运行态内容也不是 JSON、没有提交记录的行列为无法读取。人读与 --json 都退出码 0、标准错误为空。"""
    broken_head, broken_state = "20300101T000012Z-j00001", "20300101T000011Z-c00001"
    (local / broken_head).mkdir(parents=True)
    (local / broken_head / "run_state.json").write_text(
        json.dumps(_state(broken_head, "running", [("a", "running")], detached=True)), encoding="utf-8")
    (local / broken_head / "run_meta.json").write_text("{broken", encoding="utf-8")
    (local / broken_state).mkdir()
    (local / broken_state / "run_state.json").write_text("{broken", encoding="utf-8")
    got = cli_exit(capsys, ["list-runs", *_local(local)])
    assert (got.code, parse_output(got.out), got.err) == (0, [_NOTE_UNKNOWN, Table(_HEADER, [
        [broken_head, "running", "2030-01-01 18:00:00", "-", "2h00m", "-", "1", "未知（记录格式未知）"],
        [broken_state, "无法读取（记录格式未知）", "-", "-", "-", "-", "-", "未知（记录格式未知）"],
    ])], "")
    got = cli_exit(capsys, ["list-runs", *_local(local), "--json"])
    assert (got.code, _typed(json_doc(got.out)), got.err) == (0, _typed({
        "backend": "local", "report_dir": str(local.resolve()), "cli_version": "1.5.0", "run_record_format_version": 2, "runs": [
            {"run_id": broken_head, "status": "running", "started_at": _STARTED, "job_counts": {"running": 1}, "cli_version": None,
             "run_record_format_version": None},
            {"run_id": broken_state, "unreadable": True, "cli_version": None, "run_record_format_version": None},
        ]}), "")


def test_list_runs_json_on_the_cloud_names_the_prefix_region_and_table_it_listed(cloud, monkeypatch, request, capsys):
    """云端 --json 的顶层恰是所查的前缀、region、由前缀拼出的运行状态表名、本机的发行版本与记录格式版本，以及 runs。moto 上另建前缀
    vfy- 的 runs 表（带状态分组索引）与写着本方三个数据版本的参数，表里写一个与本机同格式的 run；cloud 夹具自带的前缀 gherkai- 的表
    留空，所以 runs 里的那一项只能读自 vfy-runs。退出码 0、标准错误为空。"""
    import boto3

    _pin_local_time(monkeypatch, request)
    table = boto3.resource("dynamodb", region_name="us-east-1").create_table(
        TableName="vfy-runs",
        KeySchema=[{"AttributeName": "run_id", "KeyType": "HASH"}, {"AttributeName": "item_type", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "run_id", "AttributeType": "S"}, {"AttributeName": "item_type", "AttributeType": "S"},
                              {"AttributeName": "status_group", "AttributeType": "S"}],
        GlobalSecondaryIndexes=[{"IndexName": names.RUNS_STATUS_GROUP_GSI,
                                 "KeySchema": [{"AttributeName": "status_group", "KeyType": "HASH"},
                                               {"AttributeName": "run_id", "KeyType": "RANGE"}],
                                 "Projection": {"ProjectionType": "KEYS_ONLY"}}],
        BillingMode="PAY_PER_REQUEST")
    boto3.client("ssm", region_name="us-east-1").put_parameter(
        Name=names.ssm_path("vfy-", names.DATA_VERSIONS_KEY), Value=json.dumps(data_versions.local_data_versions()), Type="String")
    _seed_cloud(table, _records("20300101T000009Z-t00001"))
    got = cli_exit(capsys, ["list-runs", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--json"])
    assert (got.code, _typed(json_doc(got.out)), got.err) == (0, _typed({
        "backend": "cloud", "prefix": "vfy-", "region": "us-east-1", "ddb_table": "vfy-runs", "cli_version": "1.5.0",
        "run_record_format_version": 2, "runs": [
            {"run_id": "20300101T000009Z-t00001", "status": "passed", "started_at": _STARTED, "ended_at": "2030-01-01T10:05:00+00:00",
             "job_counts": {"passed": 1}, "deadline_at": "2030-01-02T00:00:00+00:00", "detached": True, "cli_version": "1.5.0",
             "run_record_format_version": 2},
        ]}), "")
