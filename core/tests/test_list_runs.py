"""RunStore.list_runs 的单测（ADR 0041 决策七「core 端口」「本机实现」「云端实现」）。

本机侧用真目录造 run；云端侧两套：moto 建带状态分组索引的 runs 表（分区键 status_group、排序键 run_id、投影 INCLUDE
worker_task_def_arns，与部署侧同一形态），测与本机同一批行为与读回形状，无法读取的行不占名额、非终态按读回的状态归入另有两端
参数化对拍；同一组原始记录喂两个 run store 的对拍（成员与名额按公共部分读出的 run 级状态、本机读了哪些头、按头里的记录格式选解析，
本格式的行与 `load_run_state` 经同一处完整解析，以及 run 级状态读不出的记录两端找到的途径不同）；moto 造不出的情形（Query 一页不足 Limit 却还有下一页、按页补读的逐页续读、索引尚未跟上导致的重复键与 STATE 已不在、
读回的状态已不在所请求的状态、未处理键）用只实现列举所需三样的假表测。
"""
from __future__ import annotations

import dataclasses
import errno
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from gherkai_core.adapters.run_store import ddb as ddb_module
from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore, RunListingIncomplete
from gherkai_core.adapters.run_store.local import LocalRunStore
from gherkai_core.model import Job, RunListing, RunMeta, RunState, Scenario, Status, Step
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from tests.test_stores import _initial_state, _job_state, _run_state

# 整份出口的共用辅助在 cli/tests（与 _doc_rules.py 同样经 sys.path 复用）
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import AwsRequest, FileOp, Raised, aws_requests, file_ops, json_doc, outcome, typed  # noqa: E402

_LIST_INDEX = "status_group-run_id-index"
_TABLE = "gherkai-runs-listing"
_DEADLINE = datetime(2026, 1, 1, 1, tzinfo=timezone.utc)  # `_meta` 写下的运行期限


def _meta(run_id: str, cli_version: str | None = "1.5.0") -> RunMeta:
    job = Job(scope_id="a.feature:3", scope_name="a.feature:3", engine="novaact", timeout_s=300.0,
              scenarios=(Scenario(id="a.feature:3", name="s", steps=(Step(index=0, keyword="Given", text="x"),)),))
    return RunMeta(run_id=run_id, created_at="2026-07-01T00:00:00Z", jobs=(job,), cli_version=cli_version, deadline_at="2026-01-01T01:00:00+00:00",
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)


def _make(store, run_id: str, status: Status, *, cli_version: str | None = "1.5.0") -> None:
    """建一个 run，初始运行态的总状态直接设为 status（列举只看读回的状态，不必经生命周期写入推到那里）。"""
    state = dataclasses.replace(_initial_state(run_id, ["a.feature:3"]), status=status)
    store.create_run(_meta(run_id, cli_version), state)


def _made_state(run_id: str, status: Status) -> RunState:
    """`_make(store, run_id, status)` 写下的运行态读回的样子：总状态为 status，唯一的 job 仍是 pending。"""
    return _run_state(run_id, status, {"a.feature:3": _job_state("a.feature:3", Status.PENDING)}, started_at="2026-07-01T00:00:00Z")


def _made_state_record(run_id: str, status: str) -> dict:
    """`_make(store, run_id, status)` 之后本机 run_state.json 的整份内容（同步 run 的实例写下，不带后台执行标记）。"""
    return {"run_id": run_id, "status": status, "started_at": "2026-07-01T00:00:00Z", "claim_count": 0,
            "jobs": [{"scope_id": "a.feature:3", "status": "pending", "session_id": None}]}


def _made_meta_record(run_id: str, cli_version: str | None = "1.5.0") -> dict:
    """`_make(store, run_id, ..., cli_version=cli_version)` 之后本机 run_meta.json 的整份内容。"""
    return {"schema_version": 2, "cli_version": cli_version, "worker_protocol_version": 2, "run_id": run_id,
            "created_at": "2026-07-01T00:00:00Z", "deadline_at": "2026-01-01T01:00:00+00:00",
            "jobs": [{"scope_id": "a.feature:3", "scope_name": "a.feature:3", "engine": "novaact",
                      "scenarios": [{"id": "a.feature:3", "name": "s", "steps": [{"index": 0, "keyword": "Given", "text": "x"}]}],
                      "assertion_votes": 1, "timeout_s": 300.0, "target": {"device": "desktop", "ui_kind": "web"},
                      "device_request": None}],
            "extra_http_headers": None, "max_concurrency": None, "steps_dir": None, "worker_variant": None,
            "worker_task_defs": None, "session_warmup_url": None}


# ============================================================================
# 本机
# ============================================================================


@pytest.fixture
def local_root(tmp_path: Path, lock_holder) -> Path:
    """同一报告落点下：四个终态 run、一个 detached 的 running、一个前台遗留的 pending，外加四样不是 run 的东西。其中两个名字以点开头
    的目录（建 run 的暂存目录、别的隐藏目录）里放着完整、可读的运行定义与运行态（pending、带后台执行标记），按名字跳过。"""
    plain, detached = LocalRunStore(tmp_path, lock_holder=lock_holder), LocalRunStore(tmp_path, detached=True, lock_holder=lock_holder)
    _make(plain, "run-01", Status.PASSED, cli_version="1.4.0")
    _make(plain, "run-02", Status.PASSED)
    _make(plain, "run-03", Status.FAILED)
    _make(plain, "run-04", Status.PASSED)
    _make(detached, "run-05", Status.RUNNING)
    _make(plain, "run-06", Status.PENDING)
    (tmp_path / "not-a-run").mkdir()  # 没有 run_state.json：跳过
    (tmp_path / "stray.txt").write_text("x", encoding="utf-8")  # 落点根下的文件：跳过
    for hidden in (".gherkai-creating-0123456789abcdef", ".hidden"):
        _make(detached, "run-07", Status.PENDING)
        (tmp_path / "run-07").rename(tmp_path / hidden)
    return tmp_path


# `local_root` 与 `cloud_runs` 建下的六个 run：run 级状态、写出版本、是否带后台执行标记
_SEEDED = {"run-01": (Status.PASSED, "1.4.0", False), "run-02": (Status.PASSED, "1.5.0", False),
           "run-03": (Status.FAILED, "1.5.0", False), "run-04": (Status.PASSED, "1.5.0", False),
           "run-05": (Status.RUNNING, "1.5.0", True), "run-06": (Status.PENDING, "1.5.0", False)}


def _seeded(*run_ids: str) -> list[RunListing]:
    """`_SEEDED` 里这几个 run 按给出的先后列出的样子：读回的是完整运行态，期限取运行定义里的。"""
    return [RunListing(run_id=run_id, status=_SEEDED[run_id][0], state=_made_state(run_id, _SEEDED[run_id][0]),
                       detached=_SEEDED[run_id][2], header=(2, _SEEDED[run_id][1]), deadline_at=_DEADLINE) for run_id in run_ids]


def test_local_list_runs_non_terminal_unbounded_with_detached_and_header(local_root: Path):
    # 读回的是完整运行态，后台执行标记与头一并取出
    assert typed(outcome(LocalRunStore(local_root).list_runs, [Status.PENDING, Status.RUNNING], limit=None)) == typed(
        _seeded("run-06", "run-05"))


def test_local_list_runs_limit_is_per_status_and_result_is_run_id_descending(local_root: Path):
    store = LocalRunStore(local_root)
    # passed 有 01/02/04 三条，limit=2 取 run_id 最大的两条；failed 只有 03；合起来整体降序
    assert typed(outcome(store.list_runs, [Status.PASSED, Status.FAILED], limit=2)) == typed(_seeded("run-04", "run-03", "run-02"))
    assert typed(outcome(store.list_runs, [Status.PASSED, Status.FAILED], limit=None)) == typed(
        _seeded("run-04", "run-03", "run-02", "run-01"))
    # 写出版本照读，只用于说明
    assert typed(outcome(store.list_runs, [Status.PASSED], limit=None)) == typed(_seeded("run-04", "run-02", "run-01"))
    # 重复给出的状态不产生重复行
    assert typed(outcome(store.list_runs, [Status.PASSED, Status.PASSED], limit=1)) == typed(_seeded("run-04"))
    assert typed(outcome(store.list_runs, [], limit=None)) == typed([])


def _write_state_raw(root: Path, run_id: str, content: bytes) -> None:
    run_dir = root / run_id
    run_dir.mkdir()
    (run_dir / "run_state.json").write_bytes(content)


def test_local_list_runs_lists_every_run_without_a_run_status_regardless_of_status_and_limit(local_root: Path):
    """公共部分读不出的行没有状态可归，不论请求哪些状态都列出、不占名额；run 级状态读得出而显示不了的行按它的状态归入。"""
    store = LocalRunStore(local_root)
    _write_state_raw(local_root, "run-07", b"{not json")
    # run 级状态值不在七个取值之内：公共部分读不出，头照读
    _write_state_raw(local_root, "run-08", json.dumps(
        {"run_id": "run-08", "status": "paused", "detached": True, "jobs": []}).encode())
    (local_root / "run-08" / "run_meta.json").write_text(
        json.dumps({"schema_version": 2, "cli_version": "9.0.0"}), encoding="utf-8")
    # run 级状态认识、job 状态值不认识：状态是 passed，显示不了
    _write_state_raw(local_root, "run-09", json.dumps(
        {"run_id": "run-09", "status": "passed", "jobs": [{"scope_id": "s", "status": "paused"}]}).encode())
    _write_state_raw(local_root, "run-10", b"\xff\xfe\x00broken")  # 编码不对：同样是内容损坏
    _write_state_raw(local_root, "run-11", b"[1, 2]")  # 形态违约：不是对象

    def no_status(run_id: str, header=None) -> RunListing:
        return RunListing(run_id=run_id, status=None, state=None, detached=None, header=header, deadline_at=None)

    # passed 里 run-09 在凑满之前读到、照常列出，不占名额，名额给 run-04；四个没有状态可归的全部列出；只有 run-08 有 run_meta.json
    unreadable = [no_status("run-11"), no_status("run-10"),
                  RunListing(run_id="run-09", status=Status.PASSED, state=None, detached=None, header=None, deadline_at=None),
                  no_status("run-08", header=(2, "9.0.0")), no_status("run-07")]
    assert typed(outcome(store.list_runs, [Status.PASSED], limit=1)) == typed([*unreadable, *_seeded("run-04")])
    # 只请求非终态时，没有状态可归的同样列出；run-09 的状态是 passed，不列
    assert typed(outcome(store.list_runs, [Status.PENDING], limit=None)) == typed([
        no_status("run-11"), no_status("run-10"), no_status("run-08", header=(2, "9.0.0")), no_status("run-07"), *_seeded("run-06")])


@pytest.mark.parametrize("bad", [
    {"started_at": 1731225600},                  # 起始时刻是数字
    {"ended_at": ["2026-07-01T00:05:00Z"]},      # 结束时刻是数组
    {"message": {"text": "m"}},                  # run 级 message 是对象
    {"jobs": [{"scope_id": "s", "status": 3}]},  # job 状态值不合法（run 已结束：公共部分不核 jobs，清单显示 job 计数时另核）
    {"claim_count": "3"},                        # 两端都写的计数属性不是整数
    {"high_water_mark": 1.5},
    {"detached": "yes"},                         # 后台执行标记不是布尔
])
def test_local_list_runs_lists_wrongly_typed_state_fields_as_unreadable(tmp_path: Path, bad: dict, lock_holder):
    # 清单要输出的字段类型不对：显示不了，人读表格与 --json 都不会带出非字符串的值；run 级状态照读、按它归入，提交记录头部照读
    store = LocalRunStore(tmp_path, lock_holder=lock_holder)
    _make(store, "run-01", Status.PASSED)
    state = {"run_id": "run-01", "status": "passed", "started_at": "2026-07-01T00:00:00Z", "jobs": [], **bad}
    (tmp_path / "run-01" / "run_state.json").write_text(json.dumps(state), encoding="utf-8")
    assert typed(outcome(store.list_runs, [Status.PASSED], limit=None)) == typed([
        RunListing(run_id="run-01", status=Status.PASSED, state=None, detached=None, header=(2, "1.5.0"), deadline_at=_DEADLINE)])
    # 成员按 run 级状态定：只请求非终态时不列出它
    assert typed(outcome(store.list_runs, [Status.PENDING], limit=None)) == typed([])


@pytest.mark.parametrize("run_id_value", [7, None], ids=["number", "null"])
def test_local_list_runs_lists_a_row_whose_run_id_is_not_a_string_as_unreadable(tmp_path: Path, run_id_value, lock_holder):
    """本格式的行里运行态的 run 标识不是字符串（含 null；云端的 run 标识是表的分区键，只能是字符串）：清单与 `load_run_state` 经同一处
    完整解析（ADR 0041 决策七「云端实现」），这一行按无法读取列出、状态照旧、不占名额，同一条记录 `load_run_state` 读不出。"""
    store = LocalRunStore(tmp_path, lock_holder=lock_holder)
    for run_id in ("run-01", "run-02", "run-03"):
        _make(store, run_id, Status.PASSED)
    path = tmp_path / "run-03" / "run_state.json"
    record = _made_state_record("run-03", "passed")
    assert json_doc(path.read_bytes().decode("utf-8"), end="") == record  # 改写的底稿就是写下的这一份
    path.write_text(json.dumps({**record, "run_id": run_id_value}), encoding="utf-8")
    # run-03 无法读取、不占名额：名额给 run-02，run-01 不列；run-02 列出的运行态与 `load_run_state` 读回的相同
    assert typed(outcome(store.list_runs, [Status.PASSED], limit=1)) == typed([
        RunListing(run_id="run-03", status=Status.PASSED, state=None, detached=None, header=(2, "1.5.0"), deadline_at=_DEADLINE),
        RunListing(run_id="run-02", status=Status.PASSED, state=_made_state("run-02", Status.PASSED), detached=False,
                   header=(2, "1.5.0"), deadline_at=_DEADLINE)])
    assert typed(outcome(store.load_run_state, "run-02")) == typed(_made_state("run-02", Status.PASSED))
    assert outcome(store.load_run_state, "run-03") == Raised(ValueError, "运行态的 run_id 须为字符串")


@pytest.mark.parametrize("content", [b"{broken", b"[]", json.dumps({"schema_version": "x"}).encode(),
                                     json.dumps({"schema_version": None}).encode()])
def test_local_list_runs_reads_unparseable_header_as_none_and_the_row_through_the_common_part(
        tmp_path: Path, content: bytes, lock_holder):
    """头读不到（内容解析不了、记录格式版本不是整数）：头部为 None，这一行标出记录格式，只经公共部分读，没有后台执行标记。"""
    store = LocalRunStore(tmp_path, detached=True, lock_holder=lock_holder)
    _make(store, "run-01", Status.PASSED)
    (tmp_path / "run-01" / "run_meta.json").write_bytes(content)
    assert typed(outcome(store.list_runs, [Status.PASSED], limit=None)) == typed([
        RunListing(run_id="run-01", status=Status.PASSED, state=_made_state("run-01", Status.PASSED), detached=None, header=None,
                   deadline_at=None)])


@pytest.mark.parametrize("writer", [150, 1.5, None, ["1.5.0"]])
def test_local_list_runs_keeps_the_header_when_the_writer_version_is_not_a_string(tmp_path: Path, writer, lock_holder):
    """写出版本不是字符串（含 null）：头照读，写出版本那一项为 None（版本列显示「未知」），不把数字转成版本串；这一行按头里的记录格式
    照常读，不因此标成记录格式未知。"""
    store = LocalRunStore(tmp_path, detached=True, lock_holder=lock_holder)
    _make(store, "run-01", Status.PASSED)
    from gherkai_core.model import DefinitionHeader

    path = tmp_path / "run-01" / "run_meta.json"
    record = _made_meta_record("run-01")
    assert json_doc(path.read_bytes().decode("utf-8"), end="") == record  # 改写的底稿就是写下的这一份
    path.write_text(json.dumps({**record, "cli_version": writer}), encoding="utf-8")
    # 运行期限只按记录格式判断读不读，与写出版本的形态无关；列出的运行态与 `load_run_state` 读回的相同
    assert typed(outcome(store.list_runs, [Status.PASSED], limit=None)) == typed([
        RunListing(run_id="run-01", status=Status.PASSED, state=_made_state("run-01", Status.PASSED), detached=True, header=(2, None),
                   deadline_at=_DEADLINE)])
    assert typed(outcome(store.load_run_state, "run-01")) == typed(_made_state("run-01", Status.PASSED))
    # 读头的一方拿到原样的写出版本
    assert typed(outcome(store.peek_definition_header, "run-01")) == typed(
        DefinitionHeader(schema_version=2, cli_version=writer, deadline_at=_DEADLINE))


def test_local_list_runs_missing_root_is_empty_and_bad_limit_is_rejected(tmp_path: Path):
    assert typed(outcome(LocalRunStore(tmp_path / "never-written").list_runs, [Status.PASSED], limit=None)) == typed([])
    assert outcome(LocalRunStore(tmp_path).list_runs, [Status.PASSED], limit=0) == Raised(ValueError, "limit 须为正整数或 None，现为 0")


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root 无视文件权限")
def test_local_list_runs_does_not_swallow_access_failures(tmp_path: Path, lock_holder):
    store = LocalRunStore(tmp_path, lock_holder=lock_holder)
    _make(store, "run-01", Status.PASSED)
    meta_path = tmp_path / "run-01" / "run_meta.json"
    denied = f"[Errno {errno.EACCES}] {os.strerror(errno.EACCES)}"  # 错误号与它的说明取自平台
    meta_path.chmod(0)
    try:
        # 头部读不到是访问失败，不吞成「版本未知」
        assert outcome(store.list_runs, [Status.PASSED], limit=None) == Raised(PermissionError, f"{denied}: {str(meta_path)!r}")
    finally:
        meta_path.chmod(0o600)
    root = tmp_path / "locked"
    root.mkdir()
    root.chmod(0)
    try:
        # 报告落点存在但不可读
        assert outcome(LocalRunStore(root).list_runs, [Status.PASSED], limit=None) == Raised(PermissionError, f"{denied}: {str(root)!r}")
    finally:
        root.chmod(0o700)


@pytest.mark.parametrize("error", [PermissionError, FileNotFoundError, NotADirectoryError, "ELOOP"])
def test_local_list_runs_raises_when_an_entry_cannot_be_inspected(tmp_path: Path, monkeypatch, error, lock_holder):
    """判断条目是不是目录时的权限错误原样抛出（不当作「不是目录」跳过）；列出之后被删掉的条目（stat 报不存在）跳过；
    穿过文件的符号链接（ENOTDIR）与链接环（ELOOP）同样原样抛出——契约只跳过枚举后消失的条目，其余访问失败由 CLI 以退出码 2 结束。"""
    store = LocalRunStore(tmp_path, lock_holder=lock_holder)
    _make(store, "run-01", Status.PASSED)
    _make(store, "run-02", Status.PASSED)
    blocked = os.fspath(tmp_path / "run-02")
    real_stat = os.stat

    def stat(path, *args, **kwargs):
        if os.fspath(path) == blocked:
            if error == "ELOOP":
                raise OSError(errno.ELOOP, "injected", blocked)
            raise error({PermissionError: 13, FileNotFoundError: 2, NotADirectoryError: 20}[error], "injected", blocked)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat)
    # Python 3.14 起 Path.is_dir 把任何 OSError 都读作「不是目录」：换成这一语义，让本用例在各版本上都能区分显式 stat 与 is_dir
    monkeypatch.setattr(Path, "is_dir", lambda self, **kwargs: os.path.isdir(self))
    got = outcome(store.list_runs, [Status.PASSED], limit=None)
    if error is FileNotFoundError:
        assert typed(got) == typed([RunListing(run_id="run-01", status=Status.PASSED, state=_made_state("run-01", Status.PASSED),
                                               detached=False, header=(2, "1.5.0"), deadline_at=_DEADLINE)])
    elif error == "ELOOP":
        assert got == Raised(OSError, f"[Errno {errno.ELOOP}] injected: {blocked!r}")
    else:
        assert got == Raised(error, f"[Errno {({PermissionError: 13, NotADirectoryError: 20}[error])}] injected: {blocked!r}")


def test_local_list_runs_keeps_rows_with_null_message_and_empty_jobs(tmp_path: Path, lock_holder):
    """运行态的合法形态不被类型校验误判：message 与 ended_at 显式为 null、jobs 为空列表，都能读出、不是不可读行（本机的 jobs 约定是
    对象的列表，判据在 `serialize.run_state_from_raw`）。"""
    store = LocalRunStore(tmp_path, lock_holder=lock_holder)
    _make(store, "run-01", Status.PASSED)
    path = tmp_path / "run-01" / "run_state.json"
    d = _made_state_record("run-01", "passed")
    assert json_doc(path.read_bytes().decode("utf-8"), end="") == d  # 改写的底稿就是写下的这一份
    d.update(message=None, ended_at=None, jobs=[])
    path.write_text(json.dumps(d), encoding="utf-8")
    assert typed(outcome(store.list_runs, [Status.PASSED], limit=None)) == typed([
        RunListing(run_id="run-01", status=Status.PASSED, state=_run_state("run-01", Status.PASSED, {}, started_at="2026-07-01T00:00:00Z"),
                   detached=False, header=(2, "1.5.0"), deadline_at=_DEADLINE)])


# ============================================================================
# 云端：moto
# ============================================================================


@pytest.fixture
def listing_table(aws):
    """moto 下带状态分组索引的 runs 表（索引名取构造参数同一个常量）。"""
    return aws["ddb"].create_table(
        TableName=_TABLE,
        KeySchema=[
            {"AttributeName": "run_id", "KeyType": "HASH"},
            {"AttributeName": "item_type", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "run_id", "AttributeType": "S"},
            {"AttributeName": "item_type", "AttributeType": "S"},
            {"AttributeName": "status_group", "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[{
            "IndexName": _LIST_INDEX,
            "KeySchema": [
                {"AttributeName": "status_group", "KeyType": "HASH"},
                {"AttributeName": "run_id", "KeyType": "RANGE"},
            ],
            "Projection": {"ProjectionType": "INCLUDE", "NonKeyAttributes": ["worker_task_def_arns"]},
        }],
        BillingMode="PAY_PER_REQUEST",
    )


@pytest.fixture
def cloud_runs(listing_table, jobs_objects):
    """与本机 fixture 同一组 run（不含两样非 run 的东西）。"""
    plain = DynamoDBRunStore(listing_table, jobs_objects=jobs_objects, list_index_name=_LIST_INDEX)
    detached = DynamoDBRunStore(listing_table, jobs_objects=jobs_objects, detached=True, list_index_name=_LIST_INDEX)
    _make(plain, "run-01", Status.PASSED, cli_version="1.4.0")
    _make(plain, "run-02", Status.PASSED)
    _make(plain, "run-03", Status.FAILED)
    _make(plain, "run-04", Status.PASSED)
    _make(detached, "run-05", Status.RUNNING)
    _make(plain, "run-06", Status.PENDING)
    return plain


def test_ddb_list_runs_matches_local_semantics(cloud_runs):
    store = cloud_runs
    assert typed(outcome(store.list_runs, [Status.PENDING, Status.RUNNING], limit=None)) == typed(_seeded("run-06", "run-05"))
    # 读回与 load_run_state 同一转换
    assert typed(outcome(store.load_run_state, "run-06")) == typed(_made_state("run-06", Status.PENDING))

    assert typed(outcome(store.list_runs, [Status.PASSED, Status.FAILED], limit=2)) == typed(_seeded("run-04", "run-03", "run-02"))
    assert typed(outcome(store.list_runs, [Status.PASSED, Status.FAILED], limit=None)) == typed(
        _seeded("run-04", "run-03", "run-02", "run-01"))
    assert typed(outcome(store.list_runs, [Status.PASSED], limit=None)) == typed(_seeded("run-04", "run-02", "run-01"))
    assert typed(outcome(store.list_runs, [Status.PASSED, Status.PASSED], limit=1)) == typed(_seeded("run-04"))
    assert typed(outcome(store.list_runs, [], limit=None)) == typed([])


def test_ddb_list_runs_projection_keeps_every_run_state_field(listing_table, jobs_objects):
    # 运行态的每个字段都有值：读回的投影少取任何一个属性（结束时刻、run 级消息、高水位、认领计数、job 的会话与认领时刻），都与
    # load_run_state 不等
    store = DynamoDBRunStore(listing_table, jobs_objects=jobs_objects, list_index_name=_LIST_INDEX)
    full = _run_state(
        "run-01", Status.FAILED,
        {"a.feature:3": _job_state("a.feature:3", Status.FAILED, session_id="sess-1", claimed_at="2026-07-01T00:00:01Z")},
        started_at="2026-07-01T00:00:00Z", ended_at="2026-07-01T00:05:00Z", high_water_mark=7,
        message="worker 启动失败", claim_count=3)
    store.create_run(_meta("run-01"), full)
    assert typed(outcome(store.list_runs, [Status.FAILED], limit=None)) == typed([
        RunListing(run_id="run-01", status=Status.FAILED, state=full, detached=False, header=(2, "1.5.0"), deadline_at=_DEADLINE)])
    assert typed(outcome(store.load_run_state, "run-01")) == typed(full)


def test_ddb_list_runs_marks_unparseable_state_and_header(cloud_runs, listing_table):
    # STATE 的 job 状态值不是七个取值之一（头标着别的记录格式）；META 的记录格式版本不是整数；没有 META
    listing_table.put_item(Item=_state_item("run-07", "passed", jobs={"s": {"status": "paused"}}))
    listing_table.put_item(Item={"run_id": "run-07", "item_type": "META", "schema_version": 3, "cli_version": "9.0.0",
                                 "meta_json": "{}"})
    listing_table.put_item(Item=_state_item("run-08", "passed"))
    listing_table.put_item(Item={"run_id": "run-08", "item_type": "META", "schema_version": "x", "meta_json": "{}"})
    listing_table.put_item(Item=_state_item("run-09", "passed"))  # 没有 META

    # run-08、run-09 的头读不到：只经公共部分读，运行态照常读出
    assert typed(outcome(cloud_runs.list_runs, [Status.PASSED], limit=None)) == typed([
        *(RunListing(run_id=run_id, status=Status.PASSED, state=_run_state(run_id, Status.PASSED, {}), detached=None, header=None,
                     deadline_at=None) for run_id in ("run-09", "run-08")),
        RunListing(run_id="run-07", status=Status.PASSED, state=None, detached=None, header=(3, "9.0.0"), deadline_at=None),
        *_seeded("run-04", "run-02", "run-01")])


@pytest.mark.parametrize("record_format", ["this", "other"])
def test_ddb_list_runs_lists_wrongly_typed_fields_as_unreadable_and_unknown_version(cloud_runs, listing_table, record_format):
    # 数值属性读回是 Decimal、Map 读回是 dict：都不是字符串，清单不带出它们（Decimal 连 json.dumps 都过不去）。本格式的行按本格式
    # 完整解析之后核、别的格式的行经公共部分读出之后核，同一处判断
    from decimal import Decimal

    from gherkai_core.serialize import RUN_RECORD_FORMAT_VERSION

    version = RUN_RECORD_FORMAT_VERSION if record_format == "this" else 1
    meta = {"item_type": "META", "schema_version": Decimal(version), "cli_version": "1.5.0", "meta_json": "{}",
            "deadline_at": "2026-01-01T01:00:00+00:00"}
    for run_id, extra in (("run-07", {"started_at": 1731225600}), ("run-08", {"message": {"text": "m"}}),
                          ("run-09", {"jobs": {"s": {"status": 3}}}), ("run-11", {"ended_at": 1731225600})):
        listing_table.put_item(Item={**_state_item(run_id, "passed"), **extra})
        listing_table.put_item(Item={"run_id": run_id, **meta})
    listing_table.put_item(Item=_state_item("run-10", "passed"))
    listing_table.put_item(Item={"run_id": "run-10", **meta, "cli_version": Decimal("1.5")})

    deadline = _DEADLINE if record_format == "this" else None  # 运行期限只按记录格式判断读不读
    unreadable = {run_id: RunListing(run_id=run_id, status=Status.PASSED, state=None, detached=None, header=(version, "1.5.0"),
                                     deadline_at=deadline) for run_id in ("run-07", "run-08", "run-09", "run-11")}
    # 写出版本不是字符串：那一项为 None，头照读、不把数字转成版本串，这一行照常读得出
    run_10 = RunListing(run_id="run-10", status=Status.PASSED, state=_run_state("run-10", Status.PASSED, {}),
                        detached=False if record_format == "this" else None, header=(version, None), deadline_at=deadline)
    assert typed(outcome(cloud_runs.list_runs, [Status.PASSED], limit=None)) == typed([
        unreadable["run-11"], run_10, unreadable["run-09"], unreadable["run-08"], unreadable["run-07"],
        *_seeded("run-04", "run-02", "run-01")])


@pytest.mark.parametrize("backend", ["local", "ddb"])
def test_explicit_null_schema_version_is_contract_violation_but_missing_key_reads_zero(request, tmp_path: Path, backend, lock_holder):
    """头部的记录格式版本：缺键读作 0（没有这个号的记录），显式 null 是定义违约——两端同一口径。清单里违约的头部读作 None，
    缺键的照读 (0, 写出版本)；`peek_definition_header` 对违约抛 DefinitionContractError。"""
    from gherkai_core.errors import DefinitionContractError

    if backend == "local":
        store = LocalRunStore(tmp_path, lock_holder=lock_holder)
        for run_id in ("run-01", "run-02"):
            _make(store, run_id, Status.PASSED)
        (tmp_path / "run-01" / "run_meta.json").write_text(
            json.dumps({"schema_version": None, "cli_version": "1.5.0"}), encoding="utf-8")
        (tmp_path / "run-02" / "run_meta.json").write_text(json.dumps({"cli_version": "1.5.0"}), encoding="utf-8")
    else:
        table = request.getfixturevalue("listing_table")
        store = DynamoDBRunStore(table, jobs_objects=request.getfixturevalue("jobs_objects"), list_index_name=_LIST_INDEX)
        for run_id in ("run-01", "run-02"):
            _make(store, run_id, Status.PASSED)
        table.put_item(Item={"run_id": "run-01", "item_type": "META", "schema_version": None, "cli_version": "1.5.0",
                             "meta_json": "{}"})
        table.put_item(Item={"run_id": "run-02", "item_type": "META", "cli_version": "1.5.0", "meta_json": "{}"})
    from gherkai_core.model import DefinitionHeader

    assert typed(outcome(store.list_runs, [Status.PASSED], limit=None)) == typed([
        RunListing(run_id="run-02", status=Status.PASSED, state=_made_state("run-02", Status.PASSED), detached=None,
                   header=(0, "1.5.0"), deadline_at=None),
        RunListing(run_id="run-01", status=Status.PASSED, state=_made_state("run-01", Status.PASSED), detached=None, header=None,
                   deadline_at=None)])
    with pytest.raises(DefinitionContractError, match="schema_version 须为整数"):
        store.peek_definition_header("run-01")
    assert typed(outcome(store.peek_definition_header, "run-02")) == typed(
        DefinitionHeader(schema_version=0, cli_version="1.5.0", deadline_at=None))


@pytest.mark.parametrize("backend", ["local", "ddb"])
def test_listing_and_header_read_the_deadline_only_for_this_record_format(request, tmp_path: Path, backend, lock_holder):
    """列举项的运行期限与 `peek_definition_header` 返回的期限（ADR 0041 决策七「core 端口」「写出版本的标记」）：与头部同一次读出，
    记录格式与本机相同才读，别的格式写出的、期限缺失、不是带时区的合法时刻，或本身解析得出而换算到 UTC、加 300 秒时越出可表示的范围
    的，都为 None；提交记录不存在时列举项的期限为 None、`peek_definition_header` 返回 None。两端同一口径。"""
    from datetime import datetime, timezone

    from gherkai_core.serialize import RUN_RECORD_FORMAT_VERSION

    def meta_text(**over):
        return json.dumps({"schema_version": RUN_RECORD_FORMAT_VERSION, "cli_version": "1.5.0",
                           "deadline_at": "2026-01-01T01:00:00+00:00", **over})

    overrides = {"run-02": {"schema_version": RUN_RECORD_FORMAT_VERSION + 1}, "run-03": {"deadline_at": "2026-01-01T01:00:00"},
                 "run-04": {"deadline_at": None}, "run-06": {"deadline_at": "9999-12-31T23:59:00+00:00"},
                 "run-07": {"deadline_at": "0001-01-01T00:00:00+05:00"}}
    run_ids = ("run-01", "run-02", "run-03", "run-04", "run-05", "run-06", "run-07")
    if backend == "local":
        store = LocalRunStore(tmp_path, lock_holder=lock_holder)
        for run_id in run_ids:
            _make(store, run_id, Status.RUNNING)
        for run_id, over in overrides.items():
            (tmp_path / run_id / "run_meta.json").write_text(meta_text(**over), encoding="utf-8")
        (tmp_path / "run-05" / "run_meta.json").unlink()
    else:
        table = request.getfixturevalue("listing_table")
        store = DynamoDBRunStore(table, jobs_objects=request.getfixturevalue("jobs_objects"), list_index_name=_LIST_INDEX)
        for run_id in run_ids:
            _make(store, run_id, Status.RUNNING)
        for run_id, over in overrides.items():
            item = {"run_id": run_id, "item_type": "META", "meta_json": "{}", **json.loads(meta_text(**over))}
            table.put_item(Item={k: v for k, v in item.items() if v is not None})
        table.delete_item(Key={"run_id": "run-05", "item_type": "META"})
    from gherkai_core.model import DefinitionHeader

    # 本格式的头读出期限的只有 run-01；run-02 是别的格式：头照读，期限不读、只经公共部分读运行态；run-05 没有提交记录
    heads = {"run-01": DefinitionHeader(schema_version=2, cli_version="1.5.0", deadline_at=datetime(2026, 1, 1, 1, tzinfo=timezone.utc)),
             "run-02": DefinitionHeader(schema_version=3, cli_version="1.5.0", deadline_at=None), "run-05": None,
             **{run_id: DefinitionHeader(schema_version=2, cli_version="1.5.0", deadline_at=None)
                for run_id in ("run-03", "run-04", "run-06", "run-07")}}
    other_format = ("run-02", "run-05")
    assert typed(outcome(store.list_runs, [Status.RUNNING], limit=None)) == typed([
        RunListing(run_id=run_id, status=Status.RUNNING, state=_made_state(run_id, Status.RUNNING),
                   detached=None if run_id in other_format else False,
                   header=None if heads[run_id] is None else tuple(heads[run_id][:2]),
                   deadline_at=None if heads[run_id] is None else heads[run_id].deadline_at)
        for run_id in reversed(run_ids)])
    assert typed({run_id: outcome(store.peek_definition_header, run_id) for run_id in (*run_ids, "run-99")}) == typed(
        {**heads, "run-99": None})


def _two_ended_store(request, tmp_path: Path, backend: str):
    """两端同一组造数手段：返回 (store, 造一个可读的 passed run, 造一个无法读取的 passed run)。无法读取的 run 指 run 级状态认识（仍在
    passed 分组里）而 job 状态值不是七个取值之一；提交记录头部照常写下。"""
    bad_jobs = [{"scope_id": "s", "status": "paused"}]
    if backend == "local":
        store = LocalRunStore(tmp_path, lock_holder=request.getfixturevalue("lock_holder"))

        def unreadable(run_id: str) -> None:
            _make(store, run_id, Status.PASSED)
            (tmp_path / run_id / "run_state.json").write_text(
                json.dumps({"run_id": run_id, "status": "passed", "jobs": bad_jobs}), encoding="utf-8")

        return store, lambda run_id: _make(store, run_id, Status.PASSED), unreadable
    table = request.getfixturevalue("listing_table")
    store = DynamoDBRunStore(table, jobs_objects=request.getfixturevalue("jobs_objects"), list_index_name=_LIST_INDEX)

    def unreadable(run_id: str) -> None:
        _make(store, run_id, Status.PASSED)
        table.put_item(Item=_state_item(run_id, "passed", jobs={"s": {"status": "paused"}}))

    return store, lambda run_id: _make(store, run_id, Status.PASSED), unreadable


def _paged_requests(group: str, pages) -> list[AwsRequest]:
    """云端列举逐页发出的请求：每页（Limit, 续读起点的 run_id, 读回的 run_id）先查一页分组、再读回这一页的 run。"""
    return [call for page_limit, after, run_ids in pages for call in (_group_query(group, page_limit, after), _listing_read(run_ids))]


@pytest.mark.parametrize("backend", ["local", "ddb"])
@pytest.mark.parametrize("layout, limit, expected, pages", [
    # 最新一条无法读取、次新可读：坏行照常列出、不占名额，可读的仍取到一条，更旧的一条不读
    ("URR", 1, ["r3", "r2"], [(1, None, ["r3"]), (1, "r3", ["r2"])]),
    # 连续多条无法读取之后才有可读行：按还差的条数续取，凑满两条可读的即停，最旧的一条不读
    ("UUURRR", 2, ["r6", "r5", "r4", "r3", "r2"], [(2, None, ["r6", "r5"]), (2, "r5", ["r4", "r3"]), (1, "r3", ["r2"])]),
    # 可读行不足 limit、分组读完：列出全部，只查一次
    ("UR", 5, ["r2", "r1"], [(5, None, ["r2", "r1"])]),
])
def test_list_runs_unreadable_rows_do_not_take_the_limit_on_both_backends(
        request, tmp_path: Path, monkeypatch, backend, layout, limit, expected, pages):
    """名额只给可读的 run，两端同一规则（ADR 0041 决策七「本机与云端的不对称」「云端实现」）。layout 自左到右是 run_id 从新到旧，
    U 是无法读取的行、R 是可读的行。云端取的键数至多为 limit 加上凑满之前遇到的无法读取的行数，每页按还差的条数取键；本机不发 AWS
    请求。"""
    store, readable, unreadable = _two_ended_store(request, tmp_path, backend)
    kinds = {f"r{i}": kind for i, kind in enumerate(reversed(layout), start=1)}
    for run_id, kind in kinds.items():
        (unreadable if kind == "U" else readable)(run_id)
    requests = aws_requests(monkeypatch)
    rows = outcome(store.list_runs, [Status.PASSED], limit=limit)
    sent = list(requests)
    assert typed(rows) == typed([
        RunListing(run_id=run_id, status=Status.PASSED, state=None if kinds[run_id] == "U" else _made_state(run_id, Status.PASSED),
                   detached=None if kinds[run_id] == "U" else False, header=(2, "1.5.0"), deadline_at=_DEADLINE)
        for run_id in expected])
    assert typed(sent) == typed([] if backend == "local" else _paged_requests("passed", pages))


def _non_terminal_store(request, tmp_path: Path, backend: str):
    """两端同一组 run：pending 三条、running 两条、passed 一条，run_id 交错。"""
    layout = {"r1": Status.PENDING, "r2": Status.RUNNING, "r3": Status.PASSED, "r4": Status.PENDING,
              "r5": Status.RUNNING, "r6": Status.PENDING}
    if backend == "local":
        store = LocalRunStore(tmp_path, lock_holder=request.getfixturevalue("lock_holder"))
    else:
        store = DynamoDBRunStore(request.getfixturevalue("listing_table"), jobs_objects=request.getfixturevalue("jobs_objects"),
                                 list_index_name=_LIST_INDEX)
    for run_id, status in layout.items():
        _make(store, run_id, status)
    return store


_LIVE_ALL = [(None, None, ["r6", "r5", "r4", "r2", "r1"])]  # 不截断时 live 分组一页读完


@pytest.mark.parametrize("backend", ["local", "ddb"])
@pytest.mark.parametrize("statuses, limit, expected, pages", [
    ([Status.PENDING], None, [("r6", "pending"), ("r4", "pending"), ("r1", "pending")], _LIVE_ALL),
    ([Status.RUNNING], None, [("r5", "running"), ("r2", "running")], _LIVE_ALL),
    ([Status.PENDING, Status.RUNNING], None,
     [("r6", "pending"), ("r5", "running"), ("r4", "pending"), ("r2", "running"), ("r1", "pending")], _LIVE_ALL),
    ([Status.RUNNING, Status.PENDING], 1, [("r6", "pending"), ("r5", "running")], [(2, None, ["r6", "r5"])]),
    ([Status.PENDING, Status.RUNNING], 2, [("r6", "pending"), ("r5", "running"), ("r4", "pending"), ("r2", "running")],
     [(4, None, ["r6", "r5", "r4", "r2"])]),
    ([Status.RUNNING], 1, [("r5", "running")], [(1, None, ["r6"]), (1, "r6", ["r5"])]),
])
def test_list_runs_non_terminal_statuses_are_told_apart_by_read_back_status_on_both_backends(
        request, tmp_path: Path, monkeypatch, backend, statuses, limit, expected, pages):
    """非终态按读回的状态归入所请求的状态，两端结果相同（ADR 0041 决策七「core 端口」的例外、「云端实现」）。云端不论请求的是
    pending、running 还是两者，查的都是同一个 live 分组，每次 Query 都只按分组属性取键、走状态分组索引；一个分组、一页读完时两个
    非终态合成一次查询。"""
    store = _non_terminal_store(request, tmp_path, backend)
    requests = aws_requests(monkeypatch)
    rows = outcome(store.list_runs, statuses, limit=limit)
    sent = list(requests)
    assert typed(rows) == typed([
        RunListing(run_id=run_id, status=Status(status), state=_made_state(run_id, Status(status)), detached=False,
                   header=(2, "1.5.0"), deadline_at=_DEADLINE) for run_id, status in expected])
    assert typed(sent) == typed([] if backend == "local" else _paged_requests("live", pages))


# ---- 两端对拍：同一组原始记录喂两个 run store（ADR 0041 决策七「本机与云端的不对称」「不合约定的记录」「云端实现」条末）----

_THIS = "this-format"  # 头：记录格式与本机相同（取 RUN_RECORD_FORMAT_VERSION），写出版本 1.5.0
_OTHER = (1, "1.4.9")  # 头：别的记录格式写出


def _raw_state(run_id: str, status, *, jobs=None, **extra) -> dict:
    """本机形态的原始运行态（run_state.json 的内容）：jobs 缺省是一个与 run 同状态的 job。"""
    jobs = [{"scope_id": "a", "status": status}] if jobs is None else jobs
    return {"run_id": run_id, "status": status, "started_at": "2026-07-01T00:00:00Z", "jobs": jobs, "claim_count": 0, **extra}


def _seed_both(request, tmp_path: Path, monkeypatch, records):
    """把同一组记录写进两端：records 的每项是（运行态, 头, 状态分组）。运行态是本机形态，云端换成以 scope_id 为键的 Map、带写入序号 0；
    状态分组为 None 时取由 run 级状态派生的值（状态读不出时不带分组）；头是（记录格式版本, 写出版本）、`_THIS` 或 None（没有提交记录）。
    返回 (本机 store, 云端 store, 本机读过头的 run_id, 云端读回过的 run_id)，后两项是列表、每次列举之前由调用方清空。"""
    from gherkai_core.serialize import RUN_RECORD_FORMAT_VERSION

    local_heads: list[str] = []
    real_peek = LocalRunStore.peek_definition_header
    monkeypatch.setattr(LocalRunStore, "peek_definition_header", lambda self, rid: local_heads.append(rid) or real_peek(self, rid))
    table = request.getfixturevalue("listing_table")
    cloud_reads: list[str] = []
    client = table.meta.client
    real_batch = client.batch_get_item

    def batch_get_item(*, RequestItems):
        cloud_reads.extend(dict.fromkeys(k["run_id"] for k in RequestItems[_TABLE]["Keys"]))
        return real_batch(RequestItems=RequestItems)

    monkeypatch.setattr(client, "batch_get_item", batch_get_item)
    for state, header, group in records:
        run_id = state["run_id"]
        header = (RUN_RECORD_FORMAT_VERSION, "1.5.0") if header is _THIS else header
        run_dir = tmp_path / run_id
        run_dir.mkdir()
        (run_dir / "run_state.json").write_text(json.dumps(state), encoding="utf-8")
        item = {**state, "item_type": "STATE", "write_seq": 0}
        jobs = state.get("jobs")
        if isinstance(jobs, list) and all(isinstance(e, dict) and "scope_id" in e for e in jobs):
            item["jobs"] = {e["scope_id"]: {k: v for k, v in e.items() if k != "scope_id"} for e in jobs}
        if group is None and state.get("status") in {s.value for s in Status}:
            group = ddb_module.status_group(Status(state["status"]))
        if group is not None:
            item["status_group"] = group
        table.put_item(Item=item)
        if header is not None:
            (run_dir / "run_meta.json").write_text(
                json.dumps({"schema_version": header[0], "cli_version": header[1]}), encoding="utf-8")
            table.put_item(Item=_meta_item(run_id, header[0], header[1]))
    return LocalRunStore(tmp_path), DynamoDBRunStore(table, list_index_name=_LIST_INDEX), local_heads, cloud_reads


def _list_on_both(local, cloud, local_heads, cloud_reads, statuses, limit):
    """两端各列一次：返回两端的列举结果与两端各读了哪些 run（本机打开过提交记录的、云端读回过的）。"""
    local_heads.clear()
    cloud_reads.clear()
    on_local, on_cloud = outcome(local.list_runs, statuses, limit=limit), outcome(cloud.list_runs, statuses, limit=limit)
    return on_local, on_cloud, set(local_heads), set(cloud_reads)


_ENDED = {"ended_at": "2026-07-01T00:05:00Z", "message": "后端写下的说明"}  # 标出记录格式的可读行带的结束时刻与 run 级说明


def _ended_records() -> list:
    """passed 分组里自新到旧八条：S 是公共部分读不出的（run 级状态不在七个取值之内，分组仍是 passed），U 是 run 级状态读得出而显示不了的
    （本格式的起止时刻是数字、本格式的 job 状态不认识、别的格式的说明是对象、别的格式的结束时刻是数字），R 是可读的（本格式；别的格式与
    没有提交记录的经公共部分读，条目与顶层另带公共部分之外的、本格式读不了的属性，r7 的 job 条目里会话标识是数字）。三条 R 都带结束时刻
    与 run 级说明。"""
    return [
        (_raw_state("r9", "paused"), _THIS, "passed"),                                                  # S
        (_raw_state("r8", "passed", started_at=1731225600), _THIS, None),                               # U
        (_raw_state("r7", "passed", claim_count="many", future={"x": 1}, **_ENDED,
                    jobs=[{"scope_id": "a", "status": "passed", "note": [1], "session_id": 7}]), _OTHER, None),  # R
        (_raw_state("r6", "passed", jobs=[{"scope_id": "a", "status": "queued"}]), _THIS, None),        # U
        (_raw_state("r5", "passed", high_water_mark="x", **_ENDED), None, None),                        # R
        (_raw_state("r4", "passed", message={"text": "m"}), _OTHER, None),                              # U
        (_raw_state("r3", "passed", detached=True, ended_at="2026-07-01T00:09:00Z", message="本格式的说明"),
         _THIS, None),                                                                                  # R
        (_raw_state("r2", "passed", ended_at=1731225600), _OTHER, None),                                # U
    ]


def _listed_state(run_id: str, status: Status, **ended) -> RunState:
    """列举项里读回的运行态：状态、起始时刻、可选的结束时刻与说明，唯一的 job「a」与 run 同状态，认领计数为 0、其余取缺省。这几组记录里
    可读的行在公共部分之外没有有值的属性要读，所以只经公共部分读出的与按本格式完整解析的，都是这个值。"""
    return _run_state(run_id, status, {"a": _job_state("a", status)}, started_at="2026-07-01T00:00:00Z", **ended)


_ENDED_LISTINGS = {  # `_ended_records` 的每个 run 在两端列出的那一项
    "r9": RunListing(run_id="r9", status=None, state=None, detached=None, header=(2, "1.5.0"), deadline_at=None),
    "r8": RunListing(run_id="r8", status=Status.PASSED, state=None, detached=None, header=(2, "1.5.0"), deadline_at=None),
    "r7": RunListing(run_id="r7", status=Status.PASSED,
                     state=_listed_state("r7", Status.PASSED, ended_at="2026-07-01T00:05:00Z", message="后端写下的说明"),
                     detached=None, header=(1, "1.4.9"), deadline_at=None),
    "r6": RunListing(run_id="r6", status=Status.PASSED, state=None, detached=None, header=(2, "1.5.0"), deadline_at=None),
    "r5": RunListing(run_id="r5", status=Status.PASSED,
                     state=_listed_state("r5", Status.PASSED, ended_at="2026-07-01T00:05:00Z", message="后端写下的说明"),
                     detached=None, header=None, deadline_at=None),
    "r4": RunListing(run_id="r4", status=Status.PASSED, state=None, detached=None, header=(1, "1.4.9"), deadline_at=None),
    # 本格式按本格式完整解析：结束时刻与说明取它自己写下的，带后台执行标记
    "r3": RunListing(run_id="r3", status=Status.PASSED,
                     state=_listed_state("r3", Status.PASSED, ended_at="2026-07-01T00:09:00Z", message="本格式的说明"),
                     detached=True, header=(2, "1.5.0"), deadline_at=None),
    "r2": RunListing(run_id="r2", status=Status.PASSED, state=None, detached=None, header=(1, "1.4.9"), deadline_at=None),
}

# 云端列举读回 STATE 与 META 的那一批读：强一致，只取运行态、后台执行标记、写入序号、头部与运行期限要用的属性
_LISTING_READ = {
    "ConsistentRead": True,
    "ProjectionExpression": "#a0, #a1, #a2, #a3, #a4, #a5, #a6, #a7, #a8, #a9, #a10, #a11, #a12, #a13",
    "ExpressionAttributeNames": {
        "#a0": "run_id", "#a1": "item_type", "#a2": "status", "#a3": "started_at", "#a4": "ended_at", "#a5": "high_water_mark",
        "#a6": "message", "#a7": "claim_count", "#a8": "jobs", "#a9": "detached", "#a10": "write_seq",
        "#a11": "schema_version", "#a12": "cli_version", "#a13": "deadline_at"},
}


def _group_query(group: str, limit: int | None, after: str | None = None) -> AwsRequest:
    """经状态分组索引查一个分组的一页：按 run_id 降序，limit 为 None 时不限条数，after 是上一页最后一条的 run_id。"""
    params = {"TableName": _TABLE, "IndexName": _LIST_INDEX, "KeyConditionExpression": "#sg = :g",
              "ExpressionAttributeNames": {"#sg": "status_group"}, "ExpressionAttributeValues": {":g": group},
              "ScanIndexForward": False}
    if limit is not None:
        params["Limit"] = limit
    if after is not None:
        params["ExclusiveStartKey"] = {"run_id": after, "item_type": "STATE", "status_group": group}
    return AwsRequest("dynamodb", "Query", params)


def _listing_read(run_ids: list[str]) -> AwsRequest:
    keys = [key for run_id in run_ids for key in ({"run_id": run_id, "item_type": "STATE"}, {"run_id": run_id, "item_type": "META"})]
    return AwsRequest("dynamodb", "BatchGetItem", {"RequestItems": {_TABLE: {"Keys": keys, **_LISTING_READ}}})


@pytest.mark.parametrize("limit, listed, pages", [
    # r6 排在第 1 条可读的 r7 之后：不读、不列
    (1, ["r9", "r8", "r7"], [(1, None, ["r9"]), (1, "r9", ["r8"]), (1, "r8", ["r7"])]),
    # r4 排在第 2 条可读的 r5 之后：不读、不列
    (2, ["r9", "r8", "r7", "r6", "r5"], [(2, None, ["r9", "r8"]), (2, "r8", ["r7", "r6"]), (1, "r6", ["r5"])]),
    # r2 排在第 3 条可读的 r3 之后：不读、不列
    (3, ["r9", "r8", "r7", "r6", "r5", "r4", "r3"],
     [(3, None, ["r9", "r8", "r7"]), (2, "r7", ["r6", "r5"]), (1, "r5", ["r4"]), (1, "r4", ["r3"])]),
    (None, ["r9", "r8", "r7", "r6", "r5", "r4", "r3", "r2"], [(None, None, ["r9", "r8", "r7", "r6", "r5", "r4", "r3", "r2"])]),
], ids=["limit-1", "limit-2", "limit-3", "no-limit"])
def test_both_run_stores_give_the_same_rows_and_read_heads_only_until_the_limit_is_met(
        request, tmp_path: Path, monkeypatch, limit, listed, pages):
    """同一组记录两端列出相同的行：成员与名额按公共部分读出的 run 级状态，显示不了的行不占名额、排在第 limit 条可读的之后的不读头、
    不列出；公共部分读不出的这一条在凑满之前读到、两端都列出。标出记录格式的行只经公共部分读，没有后台执行标记，本格式的行按本格式
    完整解析。本机打开过提交记录的与云端读回的是同一组 run，正是列出的那些；云端每页按还差的条数取键。"""
    local, cloud, _heads, _reads = _seed_both(request, tmp_path, monkeypatch, _ended_records())
    expected = [_ENDED_LISTINGS[run_id] for run_id in listed]

    with file_ops(tmp_path) as opens:
        on_local = local.list_runs([Status.PASSED], limit=limit)
    requests = aws_requests(monkeypatch)
    on_cloud = cloud.list_runs([Status.PASSED], limit=limit)
    sent = list(requests)

    assert typed(on_local) == typed(expected)
    assert typed(on_cloud) == typed(expected)
    # 各 run 目录的列举先后由文件系统定，所以按操作的集合（含次数）比：报告目录列举一次，八份运行态各一次，列出的 run 的提交记录各一次
    # （r5 没有提交记录，打开那一次同样记下）
    assert sorted(opens) == sorted([FileOp("scandir", ".")] + [FileOp("open", f"r{i}/run_state.json", "O_RDONLY") for i in range(2, 10)]
                                   + [FileOp("open", f"{run_id}/run_meta.json", "O_RDONLY") for run_id in listed])
    assert typed(sent) == typed([call for page_limit, after, run_ids in pages
                                   for call in (_group_query("passed", page_limit, after), _listing_read(run_ids))])


def _live_records() -> list:
    """live 分组里自新到旧六条：p5 公共部分读不出（未结束而 jobs 不是列表），p4 可读的 running，p3 显示不了的 running，p2 显示不了的
    pending（本格式的认领计数不是整数），p1 可读的 pending（别的格式），p0 显示不了的 pending（没有提交记录，说明是对象）。"""
    return [
        (_raw_state("p5", "pending", jobs="不是列表"), _THIS, "live"),
        (_raw_state("p4", "running"), _THIS, None),
        (_raw_state("p3", "running", started_at=1731225600), _THIS, None),
        (_raw_state("p2", "pending", claim_count="x"), _THIS, None),
        (_raw_state("p1", "pending"), _OTHER, None),
        (_raw_state("p0", "pending", message={"t": 1}), None, None),
    ]


_LIVE_LISTINGS = {  # `_live_records` 的每个 run 在两端列出的那一项
    "p5": RunListing(run_id="p5", status=None, state=None, detached=None, header=(2, "1.5.0"), deadline_at=None),
    "p4": RunListing(run_id="p4", status=Status.RUNNING, state=_listed_state("p4", Status.RUNNING), detached=False,
                     header=(2, "1.5.0"), deadline_at=None),
    "p3": RunListing(run_id="p3", status=Status.RUNNING, state=None, detached=None, header=(2, "1.5.0"), deadline_at=None),
    "p2": RunListing(run_id="p2", status=Status.PENDING, state=None, detached=None, header=(2, "1.5.0"), deadline_at=None),
    "p1": RunListing(run_id="p1", status=Status.PENDING, state=_listed_state("p1", Status.PENDING), detached=None,
                     header=(1, "1.4.9"), deadline_at=None),
    "p0": RunListing(run_id="p0", status=Status.PENDING, state=None, detached=None, header=None, deadline_at=None),
}


@pytest.mark.parametrize("statuses, limit, listed", [
    # 只请求 pending：显示不了的 running（p3）不因显示不了而列出，它的状态是未被请求的非终态
    ([Status.PENDING], None, ["p5", "p2", "p1", "p0"]),
    ([Status.PENDING], 1, ["p5", "p2", "p1"]),
    ([Status.RUNNING], None, ["p5", "p4", "p3"]),
    # 两个非终态各计名额：running 凑满之后的 p3 不列，pending 凑满之后的 p0 不列
    ([Status.PENDING, Status.RUNNING], 1, ["p5", "p4", "p2", "p1"]),
])
def test_both_run_stores_decide_membership_of_undisplayable_rows_by_the_run_status(
        request, tmp_path: Path, monkeypatch, statuses, limit, listed):
    """显示不了的行与可读的行同一条成员规则：按 run 级状态判断属不属于所请求的状态（ADR 0041 决策七「本机与云端的不对称」）。云端的
    这几条都经 live 分组找到；本机打开过提交记录的正是列出的那些 run。"""
    local, cloud, _heads, _reads = _seed_both(request, tmp_path, monkeypatch, _live_records())
    expected = [_LIVE_LISTINGS[run_id] for run_id in listed]
    with file_ops(tmp_path) as opens:
        on_local = local.list_runs(statuses, limit=limit)
    assert typed(on_local) == typed(expected)
    assert typed(cloud.list_runs(statuses, limit=limit)) == typed(expected)
    # 各 run 目录的列举先后由文件系统定，所以按操作的集合（含次数）比：报告目录列举一次，六份运行态各一次，列出的 run 的提交记录各一次
    # （p0 没有提交记录，打开那一次同样记下）
    assert sorted(opens) == sorted([FileOp("scandir", ".")] + [FileOp("open", f"p{i}/run_state.json", "O_RDONLY") for i in range(6)]
                                   + [FileOp("open", f"{run_id}/run_meta.json", "O_RDONLY") for run_id in listed])


def test_the_two_run_stores_find_rows_without_a_run_status_by_different_paths(request, tmp_path: Path, monkeypatch):
    """run 级状态读不出的行，本机每次列举都读到；云端只在它被归入的分组被查到时才遇到，没有分组的经索引找不到（方式固有的差别，ADR 0041
    决策七「不合约定的记录」④）。"""
    records = [(_raw_state("q2", "paused"), _THIS, "passed"),   # 分组是 passed
               (_raw_state("q1", 7), _THIS, None),              # 没有分组
               (_raw_state("q0", "pending"), _THIS, None)]
    local, cloud, _heads, _reads = _seed_both(request, tmp_path, monkeypatch, records)
    q2, q1 = (RunListing(run_id=run_id, status=None, state=None, detached=None, header=(2, "1.5.0"), deadline_at=None)
              for run_id in ("q2", "q1"))
    q0 = RunListing(run_id="q0", status=Status.PENDING, state=_listed_state("q0", Status.PENDING), detached=False,
                    header=(2, "1.5.0"), deadline_at=None)
    assert typed(local.list_runs([Status.PENDING], limit=None)) == typed([q2, q1, q0])
    assert typed(cloud.list_runs([Status.PENDING], limit=None)) == typed([q0])
    assert typed(local.list_runs([Status.PASSED], limit=None)) == typed([q2, q1])
    assert typed(cloud.list_runs([Status.PASSED], limit=None)) == typed([q2])


@pytest.mark.parametrize("status", ["passed", "running"], ids=["finished", "unfinished"])
@pytest.mark.parametrize("key, value", [("session_id", 7), ("claimed_at", {"t": 1})],
                         ids=["session-id-number", "claimed-at-object"])
def test_both_run_stores_list_a_row_whose_job_string_field_is_wrongly_typed_as_unreadable(
        request, tmp_path: Path, monkeypatch, status, key, value):
    """本格式的行里某个 job 条目的字符串字段类型不对（云端的数值读回是 Decimal、Map 读回是 dict）：清单与 `load_run_state` 经同一处完整
    解析（ADR 0041 决策七「云端实现」），这一行按无法读取列出，状态照旧、成员按它定；同一条记录 `load_run_state` 读不出，两端相同。
    run 已结束时公共部分不核 jobs、未结束时公共部分读得出，两种都只有完整解析这一关。这类行不占名额：limit 为 1 时两条坏行之后仍取到
    一条可读的，更旧的一条不读。"""
    def wrongly_typed(run_id: str):
        return _raw_state(run_id, status, jobs=[{"scope_id": "a", "status": status, key: value}]), _THIS, None

    records = [wrongly_typed("w4"), wrongly_typed("w3"), (_raw_state("w2", status), _THIS, None),
               (_raw_state("w1", status), _THIS, None)]
    local, cloud, local_heads, cloud_reads = _seed_both(request, tmp_path, monkeypatch, records)
    on_local, on_cloud, heads, reads = _list_on_both(local, cloud, local_heads, cloud_reads, [Status(status)], 1)
    w2 = _listed_state("w2", Status(status))
    rows = [*(RunListing(run_id=run_id, status=Status(status), state=None, detached=None, header=(2, "1.5.0"), deadline_at=None)
              for run_id in ("w4", "w3")),
            RunListing(run_id="w2", status=Status(status), state=w2, detached=False, header=(2, "1.5.0"), deadline_at=None)]
    assert typed((on_local, on_cloud, heads, reads)) == typed((rows, rows, {"w4", "w3", "w2"}, {"w4", "w3", "w2"}))
    # 两端的 `load_run_state` 读回与列出的同一个运行态，坏行读不出
    assert typed([outcome(store.load_run_state, "w2") for store in (local, cloud)]) == typed([w2, w2])
    assert [outcome(store.load_run_state, run_id) for store in (local, cloud) for run_id in ("w4", "w3")] == [
        Raised(ValueError, f"运行态里 job a 的 {key} 须为字符串")] * 4


def test_ddb_list_runs_reads_the_common_part_with_the_same_criteria_as_the_gate(cloud_runs, listing_table):
    """云端列举与后端的闸同一处判据：未结束而写入序号不是整数的行公共部分读不出、没有状态可归（读回要带上写入序号）；已结束的不核它。
    同一条记录 `read_state_common` 同样读不出。"""
    from gherkai_core.adapters.run_store.ddb import RunStateUnreadable, StateCommonPart

    listing_table.put_item(Item=_state_item("run-07", "running", write_seq="x"))
    listing_table.put_item(Item=_state_item("run-08", "passed", write_seq="x"))
    assert typed(outcome(cloud_runs.list_runs, [Status.RUNNING, Status.PASSED], limit=None)) == typed([
        RunListing(run_id="run-08", status=Status.PASSED, state=_run_state("run-08", Status.PASSED, {}), detached=None, header=None,
                   deadline_at=None),
        RunListing(run_id="run-07", status=None, state=None, detached=None, header=None, deadline_at=None),
        RunListing(run_id="run-05", status=Status.RUNNING, state=_made_state("run-05", Status.RUNNING), detached=True,
                   header=(2, "1.5.0"), deadline_at=_DEADLINE),
        *(RunListing(run_id=run_id, status=Status.PASSED, state=_made_state(run_id, Status.PASSED), detached=False,
                     header=(2, cli_version), deadline_at=_DEADLINE)
          for run_id, cli_version in (("run-04", "1.5.0"), ("run-02", "1.5.0"), ("run-01", "1.4.0")))])
    assert outcome(cloud_runs.read_state_common, "run-07") == Raised(
        RunStateUnreadable, f"读取运行状态表 {_TABLE} 里 run run-07 的状态记录时发现写入序号不是整数，记录读不出，这次没有改写它。")
    item = {"run_id": "run-08", "item_type": "STATE", "status": "passed", "jobs": {}, "status_group": "passed", "write_seq": "x"}
    got = outcome(cloud_runs.read_state_common, "run-08")
    assert typed((got, got.ended)) == typed((StateCommonPart(run_id="run-08", status=Status.PASSED, item=item), True))


def test_ddb_list_runs_finds_a_run_status_outside_the_seven_values_only_in_a_queried_group(cloud_runs, listing_table):
    # run 级状态不在七个取值之内（不合约定的记录）：公共部分读不出、没有状态可归。它在 live 分组里，查非终态时找得到、列出；在别的分组
    # 里的，不在任何被查分组之内
    listing_table.put_item(Item=_state_item("run-07", "paused", status_group="live"))
    listing_table.put_item(Item=_state_item("run-08", "archived", status_group="archived"))
    run_07 = RunListing(run_id="run-07", status=None, state=None, detached=None, header=None, deadline_at=None)
    assert typed(outcome(cloud_runs.list_runs, [Status.PENDING], limit=None)) == typed([run_07, *_seeded("run-06")])
    # 请求全部七个状态时 run-08 也不在其中
    assert typed(outcome(cloud_runs.list_runs, list(Status), limit=None)) == typed([
        run_07, *_seeded("run-06", "run-05", "run-04", "run-03", "run-02", "run-01")])


def test_ddb_list_runs_batches_reads_and_projects_away_meta_json(listing_table, jobs_objects, monkeypatch):
    store = DynamoDBRunStore(listing_table, jobs_objects=jobs_objects, list_index_name=_LIST_INDEX)
    for i in range(60):
        _make(store, f"run-{i:03d}", Status.PENDING)
    requests = aws_requests(monkeypatch)
    rows = outcome(store.list_runs, [Status.PENDING], limit=None)
    sent = list(requests)
    run_ids = [f"run-{i:03d}" for i in reversed(range(60))]
    assert typed(rows) == typed([
        RunListing(run_id=run_id, status=Status.PENDING, state=_made_state(run_id, Status.PENDING), detached=False,
                   header=(2, "1.5.0"), deadline_at=_DEADLINE) for run_id in run_ids])
    # 120 个键分两批（每批至多 100），每个 run 的 STATE 与 META 在同一批；读取强一致，投影里没有 meta_json
    assert typed(sent) == typed([_group_query("live", None), _listing_read(run_ids[:50]), _listing_read(run_ids[50:])])


def test_ddb_list_runs_retries_unprocessed_keys_with_backoff(cloud_runs, listing_table, monkeypatch):
    client = listing_table.meta.client
    real = client.batch_get_item
    calls = []

    def flaky(*, RequestItems):
        """第一次只处理一半的键、其余作为未处理键返回；之后照常。"""
        calls.append(RequestItems[_TABLE])
        if len(calls) > 1:
            return real(RequestItems=RequestItems)
        keys = RequestItems[_TABLE]["Keys"]
        done = real(RequestItems={_TABLE: {**RequestItems[_TABLE], "Keys": keys[: len(keys) // 2]}})
        done["UnprocessedKeys"] = {_TABLE: {"Keys": keys[len(keys) // 2:]}}  # 不回带读取选项：重试须自己带上
        return done

    sleeps = []
    monkeypatch.setattr(client, "batch_get_item", flaky)
    monkeypatch.setattr(ddb_module, "time", SimpleNamespace(sleep=sleeps.append))
    assert typed(outcome(cloud_runs.list_runs, [Status.PASSED, Status.FAILED], limit=None)) == typed([
        RunListing(run_id=run_id, status=status, state=_made_state(run_id, status), detached=False, header=(2, cli_version),
                   deadline_at=_DEADLINE)
        for run_id, status, cli_version in (("run-04", Status.PASSED, "1.5.0"), ("run-03", Status.FAILED, "1.5.0"),
                                            ("run-02", Status.PASSED, "1.5.0"), ("run-01", Status.PASSED, "1.4.0"))])
    # 重试只发未处理的那一半键，读取选项（强一致、只取要用的属性）自己带上
    # 按分组的先后：passed 分组的三个 run 在前，failed 分组的 run-03 在后
    keys = [key for run_id in ("run-04", "run-02", "run-01", "run-03")
            for key in ({"run_id": run_id, "item_type": "STATE"}, {"run_id": run_id, "item_type": "META"})]
    assert typed((calls, sleeps)) == typed(([{"Keys": keys, **_LISTING_READ}, {"Keys": keys[4:], **_LISTING_READ}], [0.05]))


def test_ddb_list_runs_index_missing_or_not_configured_raises(aws, cloud_runs):
    from botocore.exceptions import ClientError

    assert outcome(DynamoDBRunStore(aws["ddb"].Table(_TABLE)).list_runs, [Status.PASSED], limit=None) == Raised(
        RuntimeError, "本进程的 RunStore 没有配置列举 run 用的索引名，列不出 run（配置缺失：起 RunStore 的地方须注入 list_index_name）")
    # 表上没有这个索引：Query 的 AWS 错误原样抛出，由调用方按读不到这个后端处理。
    # 期望里的异常类型、错误码与说明都是 moto 给出的形态，表名与索引名取自输入；真实的 DynamoDB 在这一情形以 ValidationException
    # 失败，说明也不同（`DynamoDBRunStore.list_runs` 的说明按真实服务写）。用例守的是 AWS 错误原样抛出、不被翻成别的异常
    table = aws["ddb"].Table(aws["table_name"])
    got = outcome(DynamoDBRunStore(table, list_index_name="no-such-index").list_runs, [Status.PASSED], limit=None)
    said = f"Invalid index: no-such-index for table: {aws['table_name']}. Available indexes are: {_LIST_INDEX}"
    assert typed((got, got.error.response["Error"])) == typed((
        Raised(table.meta.client.exceptions.ResourceNotFoundException,
               f"An error occurred (ResourceNotFoundException) when calling the Query operation: {said}"),
        {"Code": "ResourceNotFoundException", "Message": said}))
    assert issubclass(table.meta.client.exceptions.ResourceNotFoundException, ClientError)
    assert outcome(cloud_runs.list_runs, [Status.PASSED], limit=0) == Raised(ValueError, "limit 须为正整数或 None，现为 0")


# ============================================================================
# 云端：假表（moto 造不出的情形）
# ============================================================================


class _FakeTable:
    """只实现列举用到的三样：`name`、`query`、`meta.client.batch_get_item`。

    partitions：{状态分组: [run_id…]}（按 run_id 降序返回）；items：{(run_id, item_type): item}；page_size：每页最多几条
    （模拟一页不足 Limit 却还有下一页）；unprocessed：前几次 batch_get_item 把全部键当作未处理返回；empty_last_cursor：末页的
    LastEvaluatedKey 给空字典而不是省略（同样表示没有下一页）。拿空游标再查时按分组开头处理，所以分页不在空游标上结束时会一直
    重读；`query` 超过 _MAX_QUERIES 次即判定分页没有结束，让这类缺陷以失败而不是挂起暴露。
    """

    _MAX_QUERIES = 50

    def __init__(self, partitions: dict[str, list[str]], items: dict, *, page_size: int | None = None,
                 unprocessed: int = 0, empty_last_cursor: bool = False) -> None:
        self.name = _TABLE
        self._partitions = partitions
        self._items = items
        self._page_size = page_size
        self._unprocessed = unprocessed
        self._empty_last_cursor = empty_last_cursor
        self.queries: list[dict] = []
        self.batches: list[dict] = []
        self.meta = SimpleNamespace(client=SimpleNamespace(batch_get_item=self._batch_get_item))

    def query(self, **kwargs):
        self.queries.append(dict(kwargs))
        assert len(self.queries) <= self._MAX_QUERIES, "分页没有结束"
        run_ids = sorted(self._partitions.get(kwargs["ExpressionAttributeValues"][":g"], []), reverse=True)
        start = kwargs.get("ExclusiveStartKey", {}).get("offset", 0)
        n = min(x for x in (kwargs.get("Limit"), self._page_size, len(run_ids) - start) if x is not None)
        page = run_ids[start:start + n]
        resp = {"Items": [{"run_id": rid, "item_type": "STATE", "status": "x"} for rid in page]}
        if start + n < len(run_ids):
            resp["LastEvaluatedKey"] = {"offset": start + n}
        elif self._empty_last_cursor:
            resp["LastEvaluatedKey"] = {}
        return resp

    def _batch_get_item(self, *, RequestItems):
        req = RequestItems[_TABLE]
        keys = req["Keys"]
        self.batches.append(req)
        if self._unprocessed > 0:
            self._unprocessed -= 1
            return {"Responses": {_TABLE: []}, "UnprocessedKeys": {_TABLE: {"Keys": keys}}}
        found = [self._items[(k["run_id"], k["item_type"])] for k in keys if (k["run_id"], k["item_type"]) in self._items]
        return {"Responses": {_TABLE: found}, "UnprocessedKeys": {}}


def _state_item(run_id: str, status: str, **extra) -> dict:
    """直接写入的 STATE item：状态值是七个取值之一时由写端同一个派生函数带上分组属性（moto 的索引只收带它的 item），其余由调用方
    在 extra 里给出。"""
    group = {"status_group": ddb_module.status_group(Status(status))} if status in {s.value for s in Status} else {}
    return {"run_id": run_id, "item_type": "STATE", "status": status, "jobs": {}, **group, **extra}


def _meta_item(run_id: str, schema_version=None, cli_version="1.5.0") -> dict:
    """直接写入的 META item 顶层（只有列举读的几项）：记录格式版本缺省取本机的。"""
    from gherkai_core.serialize import RUN_RECORD_FORMAT_VERSION

    version = RUN_RECORD_FORMAT_VERSION if schema_version is None else schema_version
    return {"run_id": run_id, "item_type": "META", "schema_version": version, "cli_version": cli_version}


def _unreadable_item(run_id: str) -> dict:
    return _state_item(run_id, "passed", jobs={"s": {"status": "paused"}})


def _page_query(group: str, limit: int | None, offset: int | None = None) -> dict:
    """假表收到的一次 Query 的整份参数：经状态分组索引按 run_id 降序查 group 分组的一页，limit 为 None 时不限条数，offset 是假表
    上一页给出的续读起点。"""
    query = {"IndexName": _LIST_INDEX, "KeyConditionExpression": "#sg = :g", "ExpressionAttributeNames": {"#sg": "status_group"},
             "ExpressionAttributeValues": {":g": group}, "ScanIndexForward": False}
    if limit is not None:
        query["Limit"] = limit
    if offset is not None:
        query["ExclusiveStartKey"] = {"offset": offset}
    return query


def _read_batch(run_ids: list[str]) -> dict:
    """假表收到的一次 BatchGetItem 的整份请求：按给出的先后读回每个 run 的 STATE 与 META，带列举的读取选项。"""
    keys = [key for run_id in run_ids for key in ({"run_id": run_id, "item_type": "STATE"}, {"run_id": run_id, "item_type": "META"})]
    return {"Keys": keys, **_LISTING_READ}


def _fake_listing(run_id: str, status: Status | None, readable: bool, *, detached: bool | None = None) -> RunListing:
    """假表里没有 META 的一行列出的样子：经公共部分读，没有头与期限；读得出时运行态没有 job，后台执行标记取 STATE 里写下的。"""
    state = _run_state(run_id, status, {}) if readable else None
    return RunListing(run_id=run_id, status=status, state=state, detached=detached, header=None, deadline_at=None)


# 批量读回重试耗尽时的说明，{} 处是没有读回的 run 数
_INCOMPLETE = (f"读取运行状态表 {_TABLE} 时重试 5 次后仍有 {{}} 个 run 没有读回（通常是读取被限流），为免给出缺行的清单，这次没有列出；"
               "请稍后重试。")


def test_ddb_list_runs_continues_short_pages_until_limit(monkeypatch):
    table = _FakeTable({"passed": [f"r{i}" for i in range(5)]},
                       {(f"r{i}", "STATE"): _state_item(f"r{i}", "passed") for i in range(5)}, page_size=1)
    rows = outcome(DynamoDBRunStore(table, list_index_name=_LIST_INDEX).list_runs, [Status.PASSED], limit=3)
    assert typed(rows) == typed([_fake_listing(r, Status.PASSED, readable=True) for r in ("r4", "r3", "r2")])
    # 每页只回一条且还有下一页：续读，Limit 随已取条数递减，取够即停（不再读第四页）
    assert typed(table.queries) == typed([_page_query("passed", 3), _page_query("passed", 2, 1), _page_query("passed", 1, 2)])
    assert typed(table.batches) == typed([_read_batch(["r4"]), _read_batch(["r3"]), _read_batch(["r2"])])

    table = _FakeTable({"live": ["r0", "r1", "r2"]},
                       {(f"r{i}", "STATE"): _state_item(f"r{i}", "pending") for i in range(3)}, page_size=2)
    rows = outcome(DynamoDBRunStore(table, list_index_name=_LIST_INDEX).list_runs, [Status.PENDING], limit=None)
    assert typed(rows) == typed([_fake_listing(r, Status.PENDING, readable=True) for r in ("r2", "r1", "r0")])
    # 不截断：分页读完，查完各页之后一批读回
    assert typed((table.queries, table.batches)) == typed((
        [_page_query("live", None), _page_query("live", None, 2)], [_read_batch(["r2", "r1", "r0"])]))


def test_ddb_list_runs_refills_across_pages_after_unreadable_rows():
    # 每页只回一条：r5、r4 无法读取，r3、r2、r1 可读，limit=2。逐页读回、解析，名额未满就带着续读起点取下一页
    items = {(r, "STATE"): _unreadable_item(r) for r in ("r5", "r4")}
    items.update({(r, "STATE"): _state_item(r, "passed") for r in ("r3", "r2", "r1")})
    table = _FakeTable({"passed": ["r1", "r2", "r3", "r4", "r5"]}, items, page_size=1)
    rows = outcome(DynamoDBRunStore(table, list_index_name=_LIST_INDEX).list_runs, [Status.PASSED], limit=2)
    assert typed(rows) == typed([_fake_listing("r5", Status.PASSED, readable=False), _fake_listing("r4", Status.PASSED, readable=False),
                                 _fake_listing("r3", Status.PASSED, readable=True), _fake_listing("r2", Status.PASSED, readable=True)])
    # 每次按还差的可读条数取键
    assert typed(table.queries) == typed([_page_query("passed", 2), _page_query("passed", 2, 1), _page_query("passed", 2, 2),
                                          _page_query("passed", 1, 3)])
    # 读回的 run 数等于 limit 加上途中遇到的无法读取的行数，r1 不读
    assert typed(table.batches) == typed([_read_batch(["r5"]), _read_batch(["r4"]), _read_batch(["r3"]), _read_batch(["r2"])])


@pytest.mark.parametrize("empty_last_cursor", [False, True])
def test_ddb_list_runs_stops_when_partition_ends_with_only_unreadable_rows(empty_last_cursor):
    # 一页全是无法读取的行、没有下一页（游标省略或为空字典）：名额未满也到此为止，只查一次
    table = _FakeTable({"passed": ["r1", "r2"]}, {(r, "STATE"): _unreadable_item(r) for r in ("r1", "r2")},
                       empty_last_cursor=empty_last_cursor)
    rows = outcome(DynamoDBRunStore(table, list_index_name=_LIST_INDEX).list_runs, [Status.PASSED], limit=3)
    assert typed(rows) == typed([_fake_listing("r2", Status.PASSED, readable=False), _fake_listing("r1", Status.PASSED, readable=False)])
    assert typed((table.queries, table.batches)) == typed(([_page_query("passed", 3)], [_read_batch(["r2", "r1"])]))


def test_ddb_list_runs_refill_counts_runs_already_read_in_an_earlier_status():
    # 索引传播期间 r2 同时在 live 与 passed 分组，读回是可读的 passed：在 live 分组里列出、不计入 running 的名额；passed 分组里
    # 它不再读回，但照样占名额，r1 不查不读
    table = _FakeTable({"live": ["r2"], "passed": ["r1", "r2"]},
                       {(r, "STATE"): _state_item(r, "passed") for r in ("r1", "r2")})
    rows = outcome(DynamoDBRunStore(table, list_index_name=_LIST_INDEX).list_runs, [Status.RUNNING, Status.PASSED], limit=1)
    assert typed(rows) == typed([_fake_listing("r2", Status.PASSED, readable=True)])
    assert typed((table.queries, table.batches)) == typed(([_page_query("live", 1), _page_query("passed", 1)], [_read_batch(["r2"])]))


def test_ddb_list_runs_refill_skips_rows_whose_state_vanished_before_read_back():
    # 每页只回一条：r4 在索引里、读回时 STATE 已不在（item 已删，索引尚未跟上），它不列出、也不占名额，按原条数续取下一页
    table = _FakeTable({"passed": ["r1", "r2", "r3", "r4"]},
                       {(r, "STATE"): _state_item(r, "passed") for r in ("r1", "r2", "r3")}, page_size=1)
    rows = outcome(DynamoDBRunStore(table, list_index_name=_LIST_INDEX).list_runs, [Status.PASSED], limit=2)
    assert typed(rows) == typed([_fake_listing("r3", Status.PASSED, readable=True), _fake_listing("r2", Status.PASSED, readable=True)])
    assert typed(table.queries) == typed([_page_query("passed", 2), _page_query("passed", 2, 1), _page_query("passed", 1, 2)])
    assert typed(table.batches) == typed([_read_batch(["r4"]), _read_batch(["r3"]), _read_batch(["r2"])])


def test_ddb_list_runs_refill_reads_a_partition_of_only_unreadable_rows_to_the_end():
    # 分组里全是无法读取的行、分成三页：名额一直未满，逐页续读到末页为止，三条都列出
    table = _FakeTable({"passed": ["r1", "r2", "r3"]}, {(r, "STATE"): _unreadable_item(r) for r in ("r1", "r2", "r3")},
                       page_size=1)
    rows = outcome(DynamoDBRunStore(table, list_index_name=_LIST_INDEX).list_runs, [Status.PASSED], limit=2)
    assert typed(rows) == typed([_fake_listing(r, Status.PASSED, readable=False) for r in ("r3", "r2", "r1")])
    assert typed(table.queries) == typed([_page_query("passed", 2), _page_query("passed", 2, 1), _page_query("passed", 2, 2)])
    assert typed(table.batches) == typed([_read_batch(["r3"]), _read_batch(["r2"]), _read_batch(["r1"])])


def test_ddb_list_runs_refill_retries_per_page_and_counts_only_the_failing_page(monkeypatch):
    """按页补读时每页各自读回：某一页的未处理键在重试次数之内处理完，结果与不重试时相同；某一页重试耗尽时立即停下，报的未读回数
    只含这一页的 run，此前各页已完整读回的不计，后续各页不再查。"""
    monkeypatch.setattr(ddb_module, "time", SimpleNamespace(sleep=lambda s: None))
    retries = ddb_module._BATCH_GET_MAX_RETRIES
    items = {(r, "STATE"): _state_item(r, "passed") for r in ("r1", "r2", "r3")}
    items[("r4", "STATE")] = _unreadable_item("r4")

    def table_failing_on(run_id: str, failures: int) -> _FakeTable:
        # 每页一条，按读回请求里的 run 认出是哪一页：含 run_id 的请求前 failures 次把全部键当作未处理返回
        table = _FakeTable({"passed": ["r1", "r2", "r3", "r4"]}, items, page_size=1)
        real = table.meta.client.batch_get_item
        left = [failures]

        def batch_get_item(*, RequestItems):
            keys = RequestItems[_TABLE]["Keys"]
            if left[0] > 0 and any(k["run_id"] == run_id for k in keys):
                left[0] -= 1
                table.batches.append(RequestItems[_TABLE])
                return {"Responses": {_TABLE: []}, "UnprocessedKeys": {_TABLE: {"Keys": keys}}}
            return real(RequestItems=RequestItems)

        table.meta.client.batch_get_item = batch_get_item
        return table

    # 第二页（r3）的未处理键在重试次数之内处理完
    table = table_failing_on("r3", retries)
    rows = outcome(DynamoDBRunStore(table, list_index_name=_LIST_INDEX).list_runs, [Status.PASSED], limit=2)
    assert typed(rows) == typed([_fake_listing("r4", Status.PASSED, readable=False), _fake_listing("r3", Status.PASSED, readable=True),
                                 _fake_listing("r2", Status.PASSED, readable=True)])
    assert typed(table.queries) == typed([_page_query("passed", 2), _page_query("passed", 2, 1), _page_query("passed", 1, 2)])
    # 第二页的读回先按未处理返回 5 次，第 6 次照常
    assert typed(table.batches) == typed([_read_batch(["r4"]), *[_read_batch(["r3"])] * 6, _read_batch(["r2"])])

    table = table_failing_on("r3", 10**6)
    got = outcome(DynamoDBRunStore(table, list_index_name=_LIST_INDEX).list_runs, [Status.PASSED], limit=2)
    assert typed((got, got.error.missing)) == typed((Raised(RunListingIncomplete, _INCOMPLETE.format(1)), 1))
    assert typed(table.queries) == typed([_page_query("passed", 2), _page_query("passed", 2, 1)])  # 第二页重试耗尽：第三页不再查
    assert typed(table.batches) == typed([_read_batch(["r4"]), *[_read_batch(["r3"])] * 6])


@pytest.mark.parametrize("limit", [None, 5])
def test_ddb_list_runs_empty_partition_with_empty_cursor_returns_nothing(limit):
    # 分组没有结果、末页游标还是空字典：返回空清单、只查一次、不发 BatchGetItem
    table = _FakeTable({"live": []}, {}, empty_last_cursor=True)
    rows = outcome(DynamoDBRunStore(table, list_index_name=_LIST_INDEX).list_runs, [Status.PENDING], limit=limit)
    assert typed((rows, table.queries, table.batches)) == typed(([], [_page_query("live", limit)], []))


@pytest.mark.parametrize("limit", [None, 5])
@pytest.mark.parametrize("page_size", [2, None])
def test_ddb_list_runs_empty_cursor_ends_pagination(page_size, limit):
    # 末页的游标是空字典：分页到此结束。分两页时只续读一次（续读不带空游标）；一页就有全部结果时不再请求。截不截断都一样
    table = _FakeTable({"live": ["r0", "r1", "r2"]},
                       {(f"r{i}", "STATE"): _state_item(f"r{i}", "pending") for i in range(3)},
                       page_size=page_size, empty_last_cursor=True)
    rows = outcome(DynamoDBRunStore(table, list_index_name=_LIST_INDEX).list_runs, [Status.PENDING], limit=limit)
    assert typed(rows) == typed([_fake_listing(r, Status.PENDING, readable=True) for r in ("r2", "r1", "r0")])
    assert typed(table.queries) == typed({
        (2, None): [_page_query("live", None), _page_query("live", None, 2)],
        (2, 5): [_page_query("live", 5), _page_query("live", 3, 2)],
        (None, None): [_page_query("live", None)],
        (None, 5): [_page_query("live", 5)],
    }[(page_size, limit)])
    # 截断时每页各自读回；不截断时查完各页之后一批读回
    assert typed(table.batches) == typed([_read_batch(["r2", "r1"]), _read_batch(["r0"])] if (page_size, limit) == (2, 5)
                                         else [_read_batch(["r2", "r1", "r0"])])


def test_ddb_list_runs_dedupes_does_not_refilter_and_skips_vanished_state():
    # 索引传播期间：r2 刚收尾，同时在 live 与 passed 两个分组；r3 在 live 分组，读回已是 passed；r1 的 STATE 已不在
    table = _FakeTable(
        {"live": ["r1", "r2", "r3"], "passed": ["r2"]},
        {("r2", "STATE"): _state_item("r2", "passed", detached=True), ("r2", "META"): _meta_item("r2"),
         ("r3", "STATE"): _state_item("r3", "passed"),
         ("r1", "META"): {"run_id": "r1", "item_type": "META", "schema_version": 1, "cli_version": "1.5.0"}})
    rows = outcome(DynamoDBRunStore(table, list_index_name=_LIST_INDEX).list_runs, [Status.PENDING, Status.PASSED], limit=None)
    # live 分组里读回已到终态的 r3 照常列出、不复筛；r2 按本格式读，带后台执行标记
    assert typed(rows) == typed([
        _fake_listing("r3", Status.PASSED, readable=True),
        RunListing(run_id="r2", status=Status.PASSED, state=_run_state("r2", Status.PASSED, {}), detached=True, header=(2, "1.5.0"),
                   deadline_at=None)])
    # 先去重再读回：两个分组各查一次，只发一批
    assert typed((table.queries, table.batches)) == typed((
        [_page_query("live", None), _page_query("passed", None)], [_read_batch(["r3", "r2", "r1"])]))


def test_ddb_list_runs_queries_live_once_first_then_ended_groups_in_the_given_order():
    # 两个非终态合成对 live 分组的一次查询，不论给出几个、排在哪里；终态分组按给出的顺序，不排序、不经集合
    table = _FakeTable({"live": ["r1"], "failed": ["r2"], "passed": ["r3"]}, {})
    rows = outcome(DynamoDBRunStore(table, list_index_name=_LIST_INDEX).list_runs,
                   [Status.FAILED, Status.RUNNING, Status.PASSED, Status.PENDING], limit=None)
    assert typed((rows, table.queries, table.batches)) == typed((
        [], [_page_query("live", None), _page_query("failed", None), _page_query("passed", None)],
        [_read_batch(["r1", "r2", "r3"])]))
    # 终态分组给出的先后与字母序相反时同样照给出的先后查，截断与否都一样：排序之后再查、经集合再查都照得出
    for limit, queries, batches in (
            (None, [_page_query("live", None), _page_query("passed", None), _page_query("failed", None)],
             [_read_batch(["r1", "r3", "r2"])]),
            (1, [_page_query("live", 2), _page_query("passed", 1), _page_query("failed", 1)],
             [_read_batch(["r1"]), _read_batch(["r3"]), _read_batch(["r2"])])):
        table = _FakeTable({"live": ["r1"], "failed": ["r2"], "passed": ["r3"]}, {})
        rows = outcome(DynamoDBRunStore(table, list_index_name=_LIST_INDEX).list_runs,
                       [Status.PASSED, Status.RUNNING, Status.FAILED, Status.PENDING], limit=limit)
        assert typed((rows, table.queries, table.batches)) == typed(([], queries, batches))
    table = _FakeTable({"failed": ["r2"]}, {})
    rows = outcome(DynamoDBRunStore(table, list_index_name=_LIST_INDEX).list_runs, [Status.FAILED], limit=3)
    # 没请求非终态：不查 live
    assert typed((rows, table.queries, table.batches)) == typed(([], [_page_query("failed", 3)], [_read_batch(["r2"])]))


@pytest.mark.parametrize("limit, queries, batches", [
    (None, [_page_query("live", None)], [_read_batch(["r3", "r2", "r1"])]),
    (1, [_page_query("live", 1), _page_query("live", 1, 1), _page_query("live", 1, 2)],
     [_read_batch(["r3"]), _read_batch(["r2"]), _read_batch(["r1"])]),
])
def test_ddb_list_runs_live_rows_read_back_as_ended_are_listed_without_taking_a_quota(limit, queries, batches):
    """live 分组里读回已到终态的行（索引尚未跟上收尾）照常列出、不计入任何非终态的名额；读回为未被请求的非终态的行不列出。
    每页只回一条：r3 读回 running（未被请求），r2 读回 passed，r1 读回 pending，只请求 pending、limit=1 时要读到 r1 才凑满。"""
    table = _FakeTable({"live": ["r1", "r2", "r3"]},
                       {("r3", "STATE"): _state_item("r3", "running"), ("r2", "STATE"): _state_item("r2", "passed"),
                        ("r1", "STATE"): _state_item("r1", "pending")}, page_size=1 if limit else None)
    rows = outcome(DynamoDBRunStore(table, list_index_name=_LIST_INDEX).list_runs, [Status.PENDING], limit=limit)
    assert typed(rows) == typed([_fake_listing("r2", Status.PASSED, readable=True), _fake_listing("r1", Status.PENDING, readable=True)])
    assert typed((table.queries, table.batches)) == typed((queries, batches))


def test_ddb_list_runs_live_quota_is_per_requested_status_and_rows_past_it_are_not_listed():
    """两个非终态都请求、limit=1：每页的键数是各状态还差的条数之和；pending 凑满之后的 pending 行不列出（与本机每个状态只取前
    limit 条一致），running 凑满即停，更旧的一条不查不读。"""
    states = {"r5": "pending", "r4": "pending", "r3": "running", "r2": "pending", "r1": "running"}
    table = _FakeTable({"live": list(states)}, {(r, "STATE"): _state_item(r, st) for r, st in states.items()})
    rows = outcome(DynamoDBRunStore(table, list_index_name=_LIST_INDEX).list_runs, [Status.PENDING, Status.RUNNING], limit=1)
    assert typed(rows) == typed([_fake_listing("r5", Status.PENDING, readable=True), _fake_listing("r3", Status.RUNNING, readable=True)])
    assert typed(table.queries) == typed([_page_query("live", 2), _page_query("live", 1, 2)])
    assert typed(table.batches) == typed([_read_batch(["r5", "r4"]), _read_batch(["r3"])])


def test_ddb_list_runs_live_unreadable_and_vanished_rows_do_not_take_a_quota():
    """live 分组按页补读时，无法读取的行照常列出、读回时 STATE 已不在的行跳过，两者都不占所请求非终态的名额：每页只回一条，
    只请求 pending、limit=1 时要读到 r2 才凑满，r1 不查不读。"""
    table = _FakeTable({"live": ["r1", "r2", "r3", "r4"]},
                       {("r4", "STATE"): _state_item("r4", "pending", jobs={"s": {"status": "paused"}}),
                        ("r2", "STATE"): _state_item("r2", "pending"), ("r1", "STATE"): _state_item("r1", "pending")},
                       page_size=1)
    rows = outcome(DynamoDBRunStore(table, list_index_name=_LIST_INDEX).list_runs, [Status.PENDING], limit=1)
    # r4 未结束而 job 状态不认识：公共部分读不出，没有状态可归
    assert typed(rows) == typed([_fake_listing("r4", None, readable=False), _fake_listing("r2", Status.PENDING, readable=True)])
    assert typed(table.queries) == typed([_page_query("live", 1), _page_query("live", 1, 1), _page_query("live", 1, 2)])
    assert typed(table.batches) == typed([_read_batch(["r4"]), _read_batch(["r3"]), _read_batch(["r2"])])


@pytest.mark.parametrize("limit", [None, 1])
def test_ddb_list_runs_row_found_in_a_requested_ended_group_is_listed_even_if_live_withheld_it(limit):
    # r1 同时在 live 与 passed 分组（索引尚未跟上），读回为 running：经 live 找到时它是未被请求的非终态、不列出，但它也是经所请求的
    # passed 分组找到的，不复筛、照常列出；截不截断结果相同，且只读回一次
    table = _FakeTable({"live": ["r1"], "passed": ["r1"]}, {("r1", "STATE"): _state_item("r1", "running")})
    rows = outcome(DynamoDBRunStore(table, list_index_name=_LIST_INDEX).list_runs, [Status.PENDING, Status.PASSED], limit=limit)
    assert typed(rows) == typed([_fake_listing("r1", Status.RUNNING, readable=True)])
    assert typed((table.queries, table.batches)) == typed((
        [_page_query("live", limit), _page_query("passed", limit)], [_read_batch(["r1"])]))


def test_ddb_list_runs_row_whose_run_status_is_outside_the_seven_values_has_no_status_and_is_unreadable():
    table = _FakeTable({"live": ["r1"]}, {("r1", "STATE"): _state_item("r1", "paused")})
    rows = outcome(DynamoDBRunStore(table, list_index_name=_LIST_INDEX).list_runs, [Status.RUNNING], limit=None)
    assert typed(rows) == typed([_fake_listing("r1", None, readable=False)])
    assert typed((table.queries, table.batches)) == typed(([_page_query("live", None)], [_read_batch(["r1"])]))


def test_ddb_list_runs_gives_up_after_bounded_retries(monkeypatch):
    sleeps = []
    monkeypatch.setattr(ddb_module, "time", SimpleNamespace(sleep=sleeps.append))
    table = _FakeTable({"passed": ["r1", "r2"]}, {}, unprocessed=10**6)
    got = outcome(DynamoDBRunStore(table, list_index_name=_LIST_INDEX).list_runs, [Status.PASSED], limit=None)
    assert typed((got, got.error.missing, got.error.table)) == typed((Raised(RunListingIncomplete, _INCOMPLETE.format(2)), 2, _TABLE))
    # 首次与 5 次有界重试，每次都带读取选项（强一致）；退避逐次翻倍
    keys = [{"run_id": "r2", "item_type": "STATE"}, {"run_id": "r2", "item_type": "META"},
            {"run_id": "r1", "item_type": "STATE"}, {"run_id": "r1", "item_type": "META"}]
    assert typed((table.queries, table.batches, sleeps)) == typed((
        [_page_query("passed", None)], [{"Keys": keys, **_LISTING_READ}] * 6, [0.05, 0.1, 0.2, 0.4, 0.8]))

    # 重试次数之内处理完：照常返回
    sleeps.clear()
    table = _FakeTable({"passed": ["r1"]}, {("r1", "STATE"): _state_item("r1", "passed")}, unprocessed=5)
    assert typed(outcome(DynamoDBRunStore(table, list_index_name=_LIST_INDEX).list_runs, [Status.PASSED], limit=None)) == typed(
        [_fake_listing("r1", Status.PASSED, readable=True)])
    assert typed((table.queries, table.batches, sleeps)) == typed((
        [_page_query("passed", None)], [_read_batch(["r1"])] * 6, [0.05, 0.1, 0.2, 0.4, 0.8]))


@pytest.mark.parametrize("processed_in_failing_batch, missing", [(0, 70), (20, 50)])
def test_ddb_list_runs_incomplete_counts_the_batches_never_sent(monkeypatch, processed_in_failing_batch, missing):
    """多批读回时第二批重试耗尽：报的未读回数含这一批剩下的 run 与没有发出的第三批，第一批已完整读回、不计。
    120 个 run 共 240 个键，按每批 100 个键分三批（50、50、20 个 run）；第二批第一次只处理前若干个 run 的键、其余一直未处理。"""
    monkeypatch.setattr(ddb_module, "time", SimpleNamespace(sleep=lambda s: None))
    run_ids = [f"r{i:03d}" for i in range(120)]
    table = _FakeTable({"passed": run_ids}, {(r, "STATE"): _state_item(r, "passed") for r in run_ids})

    def batch_get_item(*, RequestItems):
        req = RequestItems[_TABLE]
        table.batches.append(req)
        keys = req["Keys"]
        if len(table.batches) == 1:  # 第一批完整读回
            return {"Responses": {_TABLE: [table._items[(k["run_id"], k["item_type"])] for k in keys
                                           if (k["run_id"], k["item_type"]) in table._items]}, "UnprocessedKeys": {}}
        done = keys[:2 * processed_in_failing_batch] if len(table.batches) == 2 else []
        return {"Responses": {_TABLE: [table._items[(k["run_id"], k["item_type"])] for k in done
                                       if (k["run_id"], k["item_type"]) in table._items]},
                "UnprocessedKeys": {_TABLE: {"Keys": keys[len(done):]}}}

    table.meta.client.batch_get_item = batch_get_item
    got = outcome(DynamoDBRunStore(table, list_index_name=_LIST_INDEX).list_runs, [Status.PASSED], limit=None)
    assert typed((got, got.error.missing)) == typed((Raised(RunListingIncomplete, _INCOMPLETE.format(missing)), missing))
    # 第一批、第二批与它的 5 次重试（只带一直未处理的键）；第三批没有发出
    keys = [key for run_id in reversed(run_ids)
            for key in ({"run_id": run_id, "item_type": "STATE"}, {"run_id": run_id, "item_type": "META"})]
    assert typed(table.batches) == typed([{"Keys": keys[:100], **_LISTING_READ}, {"Keys": keys[100:200], **_LISTING_READ},
                                          *[{"Keys": keys[100 + 2 * processed_in_failing_batch:200], **_LISTING_READ}] * 5])
    assert typed(table.queries) == typed([_page_query("passed", None)])
