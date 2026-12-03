"""运行态的公共部分在 core 一处解析（`serialize.common_run_status`，ADR 0037 决策 7「运行态的公共部分」、ADR 0041 决策七「云端实现」
条末），以及两端都写的运行态属性的同一处读法（`serialize.state_integer`）。

公共部分的解析两种形态各测一遍：本机 run_state.json（jobs 为带 scope_id 的列表）与云端 STATE 条目（jobs 为以 scope_id 为键的 Map，
另有写入序号；数值读回是 Decimal）。两个 run store 的列举怎样用它、两端对拍见 test_list_runs.py，闸与结束写的 error 变体怎样用它见
test_ddb_run_store.py 与 test_ddb_error_ending.py。
"""
from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from gherkai_core.model import Status
from gherkai_core.serialize import (
    COMMON_STATUS_VALUES,
    UNFINISHED_STATUS_VALUES,
    UNREADABLE_RECORD_ERRORS,
    CommonPartUnreadable,
    common_run_status,
    state_integer,
    write_seq_of,
)


def test_the_status_values_of_the_common_part_are_the_seven_fixed_ones():
    """公共部分按状态的七个取值读运行态，取值集合固定（ADR 0037 决策 7「运行态的公共部分」：pending 与 running 表示未结束），不随模型
    变化。"""
    assert COMMON_STATUS_VALUES == {"pending", "running", "passed", "failed", "error", "aborted", "skipped"}
    assert UNFINISHED_STATUS_VALUES == {"pending", "running"}


def _state(status, jobs, *, cloud: bool, **extra) -> dict:
    """一份运行态：jobs 给成 {scope_id: 条目}，本机形态换成带 scope_id 的列表；云端形态带写入序号（Decimal，与读回的形态相同）。"""
    if cloud:
        return {"run_id": "r", "status": status, "jobs": jobs, "write_seq": Decimal(4), **extra}
    return {"run_id": "r", "status": status, "jobs": [{"scope_id": sid, **entry} for sid, entry in jobs.items()], **extra}


@pytest.mark.parametrize("cloud", [False, True], ids=["local", "cloud"])
def test_it_returns_the_run_status_and_ignores_attributes_outside_the_common_part(cloud):
    """读得出时返回 run 级状态。只解析结构与状态：起止时刻与说明的类型不核（由列举另核），条目与顶层里的其余属性（认领标记、别的格式的
    属性、本格式读不了的认领计数）不理会；云端的状态分组缺席或取值与状态不符都不核。"""
    jobs = {"a": {"status": "running", "claim_token": "0123456789abcdef", "future": {"n": Decimal(1)}},
            "b": {"status": "pending", "message": 3}}
    raw = _state("running", jobs, cloud=cloud, started_at=17, message={"x": 1}, claim_count="many", status_group="passed")
    assert common_run_status(raw, cloud=cloud) is Status.RUNNING
    raw.pop("status_group")
    assert common_run_status(raw, cloud=cloud) is Status.RUNNING


@pytest.mark.parametrize("cloud", [False, True], ids=["local", "cloud"])
@pytest.mark.parametrize("status", sorted(COMMON_STATUS_VALUES - UNFINISHED_STATUS_VALUES))
def test_an_ended_run_status_is_read_without_checking_jobs_or_the_write_seq(cloud, status):
    """先读 run 级状态：已是终态的到此为止，jobs 的容器形态、各 job 的状态与写入序号坏了都一样读得出（run 是否结束只看 run 级状态）。"""
    for broken in ({"jobs": "不是容器"}, {"jobs": None}, {"write_seq": "x"}):
        raw = {**_state(status, {"a": {"status": "queued"}}, cloud=cloud), **broken}
        assert common_run_status(raw, cloud=cloud) is Status(status)


_UNREADABLE_ANY_FORM = [
    ({"status": "PENDING"}, "run 级状态"),
    ({"status": 1}, "run 级状态"),
    ({"status": None}, "run 级状态"),
]


@pytest.mark.parametrize("cloud", [False, True], ids=["local", "cloud"])
@pytest.mark.parametrize("change, what", _UNREADABLE_ANY_FORM + [
    ({"jobs": None}, "job 清单"),
    ({"jobs": "x"}, "job 清单"),
], ids=["status-uppercase", "status-number", "status-null", "jobs-null", "jobs-string"])
def test_an_unreadable_common_part_names_what_cannot_be_read(cloud, change, what):
    """run 级状态读不出，或 run 未结束而 jobs 读不出：抛 CommonPartUnreadable（落在「读不出」的口径之内），`what` 点名读不出的那一项。"""
    raw = {**_state("pending", {"a": {"status": "pending"}}, cloud=cloud), **change}
    with pytest.raises(CommonPartUnreadable) as raised:
        common_run_status(raw, cloud=cloud)
    assert isinstance(raised.value, UNREADABLE_RECORD_ERRORS) and what in raised.value.what


@pytest.mark.parametrize("cloud", [False, True], ids=["local", "cloud"])
@pytest.mark.parametrize("entry", [{"status": "queued"}, {"status": None}, {"message": "没有状态"}])
def test_an_unfinished_run_with_an_unreadable_job_status_is_unreadable(cloud, entry):
    raw = _state("running", {"a": {"status": "running"}, "b": entry}, cloud=cloud)
    with pytest.raises(CommonPartUnreadable, match="某个 job 的状态"):
        common_run_status(raw, cloud=cloud)


def test_the_local_jobs_must_be_a_list_of_objects_with_a_scope_id():
    for jobs in ({"a": {"status": "pending"}}, ["a"], [{"status": "pending"}], [{"scope_id": 3, "status": "pending"}]):
        with pytest.raises(CommonPartUnreadable, match="job 清单"):
            common_run_status({"status": "pending", "jobs": jobs}, cloud=False)
    assert common_run_status({"status": "pending", "jobs": []}, cloud=False) is Status.PENDING


def test_the_cloud_jobs_must_be_a_map_of_objects_and_the_write_seq_an_integer():
    with pytest.raises(CommonPartUnreadable, match="job 清单"):
        common_run_status({"status": "pending", "jobs": [{"scope_id": "a", "status": "pending"}]}, cloud=True)
    with pytest.raises(CommonPartUnreadable, match="某个 job 的状态"):
        common_run_status({"status": "pending", "jobs": {"a": "pending"}}, cloud=True)
    for seq in ("7", Decimal("1.5"), None, True, Decimal("NaN")):
        with pytest.raises(CommonPartUnreadable, match="写入序号"):
            common_run_status({"status": "pending", "jobs": {}, "write_seq": seq}, cloud=True)
    # 写入序号缺席不算读不出（条件取「仍没有这个属性」）；本机的运行态没有写入序号，不核
    assert common_run_status({"status": "pending", "jobs": {}}, cloud=True) is Status.PENDING
    assert common_run_status({"status": "pending", "jobs": [], "write_seq": "x"}, cloud=False) is Status.PENDING


def test_a_record_that_is_not_an_object_is_unreadable():
    for raw in (None, [], "pending", 3):
        with pytest.raises(CommonPartUnreadable):
            common_run_status(raw, cloud=False)


def test_write_seq_of_reads_integers_and_tells_a_null_from_a_missing_attribute():
    assert write_seq_of({}) is None
    assert write_seq_of({"write_seq": Decimal(7)}) == 7 and write_seq_of({"write_seq": 0}) == 0
    with pytest.raises(CommonPartUnreadable):
        write_seq_of({"write_seq": None})


# ---- 两端都写的计数属性：同一处读法 ----

def test_state_integer_takes_integers_from_either_store_and_rejects_the_rest():
    assert state_integer({}, "claim_count", missing=0) == 0
    assert state_integer({}, "high_water_mark", missing=None) is None
    assert state_integer({"claim_count": 3}, "claim_count", missing=0) == 3
    assert state_integer({"claim_count": Decimal("3")}, "claim_count", missing=0) == 3
    for bad in ("3", 3.0, True, None, Decimal("2.5"), [3]):
        with pytest.raises(ValueError, match="claim_count"):
            state_integer({"claim_count": bad}, "claim_count", missing=0)


@pytest.mark.parametrize("attrs, readable", [
    ({"claim_count": "3"}, False),
    ({"claim_count": True}, False),
    ({"claim_count": None}, False),
    ({"high_water_mark": "x"}, False),
    ({"high_water_mark": None}, False),
    ({"claim_count": 3, "high_water_mark": 5}, True),
])
def test_both_run_stores_read_the_counters_alike(tmp_path: Path, ddb_run_store, attrs, readable):
    """同一条记录在两端读得出与读不出相同（ADR 0041 决策七「云端实现」条末：两端都写的运行态属性合不合约定由 core 的一处判断）。
    云端的数值读回是 Decimal，读出的仍是 int。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore

    local_state = {"run_id": "r", "status": "running", "jobs": [{"scope_id": "a", "status": "running"}], **attrs}
    (tmp_path / "r").mkdir()
    (tmp_path / "r" / "run_state.json").write_text(json.dumps(local_state), encoding="utf-8")
    ddb_run_store._table.put_item(Item={"run_id": "r", "item_type": "STATE", "status": "running",
                                        "jobs": {"a": {"status": "running"}}, "write_seq": 0, **attrs})
    stores = (LocalRunStore(tmp_path), ddb_run_store)
    if readable:
        got = [store.load_run_state("r") for store in stores]
        assert got[0] == got[1] and (got[0].claim_count, got[0].high_water_mark) == (3, 5)
        assert type(got[1].claim_count) is int and type(got[1].high_water_mark) is int
    else:
        for store in stores:
            with pytest.raises(UNREADABLE_RECORD_ERRORS):
                store.load_run_state("r")


# ---- 先按 run 级状态判断是否已结束的读法（`RunStore.load_run_state_unless_finished`）：两个 run store 同一组记录 ----

def _drop_jobs(raw: dict) -> None:
    raw.pop("jobs")


def _job_status(value):
    def change(raw: dict) -> None:
        jobs = raw["jobs"]
        (jobs[0] if isinstance(jobs, list) else jobs["a"])["status"] = value
    return change


def _set(**attrs):
    return lambda raw: raw.update(attrs)


# (编号, run 级状态, 对记录的改动, 期望：已结束 / 读得出 / 读不出（连同公共部分读不读得出）)
_READS = [
    ("ended", "aborted", None, "finished"),
    ("ended-job-status-unknown", "aborted", _job_status("queued"), "finished"),
    ("ended-without-jobs", "failed", _drop_jobs, "finished"),
    ("ended-jobs-not-a-container", "passed", _set(jobs="坏了"), "finished"),
    ("ended-claim-count-not-an-integer", "error", _set(claim_count="many"), "finished"),
    ("unfinished", "running", None, "readable"),
    ("unfinished-claim-count-not-an-integer", "running", _set(claim_count="many"), "unreadable-rest"),
    ("unfinished-without-jobs", "pending", _drop_jobs, "unreadable-common"),
    ("unfinished-job-status-unknown", "running", _job_status("queued"), "unreadable-common"),
    ("run-status-unknown", "paused", None, "unreadable-common"),
    ("run-status-null", None, None, "unreadable-common"),
]


def _write_both(tmp_path: Path, ddb_run_store, status, change) -> tuple:
    """同一条记录按两种形态各写一份（本机 run_state.json、云端 STATE 条目），返回两个 run store。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore

    jobs = {"a": {"status": "running", "claimed_at": "t1"}, "b": {"status": "pending"}}
    local_raw, cloud_raw = _state(status, jobs, cloud=False), _state(status, jobs, cloud=True)
    if change is not None:
        change(local_raw)
        change(cloud_raw)
    (tmp_path / "r").mkdir()
    (tmp_path / "r" / "run_state.json").write_text(json.dumps(local_raw), encoding="utf-8")
    ddb_run_store._table.put_item(Item={**cloud_raw, "item_type": "STATE"})
    return LocalRunStore(tmp_path), ddb_run_store


@pytest.mark.parametrize("status, change, expected", [r[1:] for r in _READS], ids=[r[0] for r in _READS])
def test_both_run_stores_read_whether_a_run_is_finished_by_its_run_status_alike(tmp_path: Path, ddb_run_store, status,
                                                                               change, expected):
    """run 级状态已是终态即已结束，其余部分坏成什么样都一样，不解析（ADR 0054 决策六末条）；`load_run_state` 的契约不变，对同一条记录照旧
    抛出。未结束的按本格式完整解析：读得出时与 `load_run_state` 读到的相同；读不出时带的原异常与 `load_run_state` 对同一条记录抛出的
    相同，公共部分读不出时没有 run 级状态。两个 run store 对同一组记录给出同一个结果。"""
    seen = []
    for store in _write_both(tmp_path, ddb_run_store, status, change):
        read = store.load_run_state_unless_finished("r")
        try:
            full, raised = store.load_run_state("r"), None
        except UNREADABLE_RECORD_ERRORS as e:
            full, raised = None, e
        if expected == "finished":
            assert (read.finished, read.unreadable, read.state, read.status) == (True, False, None, Status(status))
            assert (raised is None) is (change is None)
        elif expected == "readable":
            assert (read.finished, read.unreadable, read.status) == (False, False, Status(status))
            assert read.state == full and raised is None
        else:
            assert (read.finished, read.unreadable, read.state) == (False, True, None)
            assert read.status == (Status(status) if expected == "unreadable-rest" else None)
            assert type(read.error) is type(raised) and str(read.error) == str(raised)
        seen.append((read.finished, read.unreadable, read.status, type(read.error)))
    assert seen[0] == seen[1]


def test_a_run_that_does_not_exist_reads_as_none_on_both_run_stores(tmp_path: Path, ddb_run_store):
    from gherkai_core.adapters.run_store.local import LocalRunStore

    assert LocalRunStore(tmp_path).load_run_state_unless_finished("r") is None
    assert LocalRunStore(tmp_path).load_run_state_unless_finished(".hidden") is None
    assert ddb_run_store.load_run_state_unless_finished("r") is None


@pytest.mark.parametrize("content", [b"{broken", b"\xff\xfe", b"[]"], ids=["json", "encoding", "not-an-object"])
def test_a_local_state_file_that_cannot_be_decoded_is_unreadable_with_the_same_error(tmp_path: Path, content):
    """本机 run_state.json 编码不对、JSON 损坏或不是对象：公共部分读不出，结果带的原异常与 `load_run_state` 抛出的相同，不抛出。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore

    (tmp_path / "r").mkdir()
    (tmp_path / "r" / "run_state.json").write_bytes(content)
    store = LocalRunStore(tmp_path)
    read = store.load_run_state_unless_finished("r")
    with pytest.raises(UNREADABLE_RECORD_ERRORS) as raised:
        store.load_run_state("r")
    assert (read.status, read.state, read.unreadable) == (None, None, True)
    assert type(read.error) is type(raised.value) and str(read.error) == str(raised.value)


def test_a_rest_that_parses_but_a_common_part_that_does_not_is_unreadable_with_the_common_part_error(tmp_path: Path,
                                                                                                    ddb_run_store):
    """完整解析得了而公共部分读不出（本机 job 的 scope_id 不是字符串，云端写入序号不是整数）：未结束的 run 照样读不出，原异常是公共部分
    的那一个；`load_run_state` 照旧读得出。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore

    (tmp_path / "r").mkdir()
    (tmp_path / "r" / "run_state.json").write_text(
        json.dumps({"run_id": "r", "status": "running", "jobs": [{"scope_id": 3, "status": "running"}]}), encoding="utf-8")
    ddb_run_store._table.put_item(Item={"run_id": "r", "item_type": "STATE", "status": "running",
                                        "jobs": {"a": {"status": "running"}}, "write_seq": "x"})
    for store, what in ((LocalRunStore(tmp_path), "job 清单"), (ddb_run_store, "写入序号")):
        read = store.load_run_state_unless_finished("r")
        assert (read.status, read.state) == (None, None)
        assert isinstance(read.error, CommonPartUnreadable) and what in read.error.what
        assert store.load_run_state("r").status is Status.RUNNING
