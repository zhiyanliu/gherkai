"""运行态的公共部分在 core 一处解析（`serialize.common_run_status`，ADR 0037 决策 7「运行态的公共部分」、ADR 0041 决策七「云端实现」
条末），以及两端都写的运行态属性的同一处读法（整数属性 `serialize.state_integer`，字符串属性 `serialize.state_string`：按本格式的
完整解析按字段的声明核类型）。

公共部分的解析两种形态各测一遍：本机 run_state.json（jobs 为带 scope_id 的列表）与云端 STATE 条目（jobs 为以 scope_id 为键的 Map，
另有写入序号；数值读回是 Decimal）。两个 run store 按标识读运行态的两种读法、各条件写入口判断 run 是否已结束，都对同一组记录一起测。
两个 run store 的列举怎样用它、两端对拍见 test_list_runs.py，闸与结束写的 error 变体怎样用它见 test_ddb_run_store.py 与
test_ddb_error_ending.py。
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
    raw["status_group"] = "bogus"  # 不是认得的分组值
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
    ({"status": "PENDING"}, "run 级状态", "不是认得的状态值"),
    ({"status": "cancelled"}, "run 级状态", "不是认得的状态值"),
    ({"status": 1}, "run 级状态", "不是认得的状态值"),
    ({"status": None}, "run 级状态", "缺失"),
]


@pytest.mark.parametrize("cloud", [False, True], ids=["local", "cloud"])
@pytest.mark.parametrize("change, what, case", _UNREADABLE_ANY_FORM + [
    ({"jobs": None}, "job 清单", "缺失"),
    ({"jobs": "x"}, "job 清单", "形态不对"),
], ids=["status-uppercase", "status-cancelled", "status-number", "status-null", "jobs-null", "jobs-string"])
def test_an_unreadable_common_part_names_what_cannot_be_read(cloud, change, what, case):
    """run 级状态读不出，或 run 未结束而 jobs 读不出：抛 CommonPartUnreadable（落在「读不出」的口径之内），`what` 点名读不出的那一项，
    并涵盖实际的情形：值在而不是认得的状态值、jobs 在而形态不对的，不只说缺失。"""
    raw = {**_state("pending", {"a": {"status": "pending"}}, cloud=cloud), **change}
    with pytest.raises(CommonPartUnreadable) as raised:
        common_run_status(raw, cloud=cloud)
    assert isinstance(raised.value, UNREADABLE_RECORD_ERRORS)
    assert what in raised.value.what
    assert case in raised.value.what
    if what == "job 清单" and not cloud:  # 本机的 jobs 不是列表：整句
        assert raised.value.what == "job 清单缺失或形态不对"


@pytest.mark.parametrize("cloud", [False, True], ids=["local", "cloud"])
@pytest.mark.parametrize("entry, case", [({"status": "queued"}, "不是认得的状态值"), ({"status": None}, "缺失"),
                                         ({"message": "没有状态"}, "缺失")], ids=["queued", "null", "absent"])
def test_an_unfinished_run_with_an_unreadable_job_status_is_unreadable(cloud, entry, case):
    """未结束的 run 里某个 job 的状态缺失或不是认得的取值：公共部分读不出，`what` 点名读不出的是某个 job 的状态，并涵盖实际的情形。"""
    raw = _state("running", {"a": {"status": "running"}, "b": entry}, cloud=cloud)
    with pytest.raises(CommonPartUnreadable) as raised:
        common_run_status(raw, cloud=cloud)
    assert "某个 job 的状态" in raised.value.what
    assert case in raised.value.what


def test_the_local_jobs_must_be_a_list_of_objects_with_a_scope_id():
    """本机未结束的 run：jobs 不是列表、条目不是对象或没有字符串的 scope_id，公共部分读不出；jobs 不是列表或某个条目的 scope_id 是整数
    时，`what` 是「job 清单缺失或形态不对」。"""
    for status in ("pending", "running"):
        for jobs, named in (({"a": {"status": "pending"}}, True), (["a"], False), ([{"status": "pending"}], False),
                            ([{"scope_id": 3, "status": "pending"}], True)):
            with pytest.raises(CommonPartUnreadable, match="job 清单") as raised:
                common_run_status({"status": status, "jobs": jobs}, cloud=False)
            if named:
                assert raised.value.what == "job 清单缺失或形态不对", (status, jobs)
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


@pytest.mark.parametrize("cloud", [False, True], ids=["local", "cloud"])
def test_a_record_that_is_not_an_object_is_unreadable(cloud):
    """运行态本身不是对象：公共部分读不出；是 JSON 的 null 或列表时，`what` 是「运行态不是对象」。"""
    for raw in (None, [], "pending", 3):
        with pytest.raises(CommonPartUnreadable) as raised:
            common_run_status(raw, cloud=cloud)
        if raw is None or raw == []:
            assert raised.value.what == "运行态不是对象", raw


def test_write_seq_of_reads_integers_and_tells_a_null_from_a_missing_attribute():
    assert write_seq_of({}) is None
    assert write_seq_of({"write_seq": Decimal(7)}) == 7 and write_seq_of({"write_seq": 0}) == 0
    with pytest.raises(CommonPartUnreadable):
        write_seq_of({"write_seq": None})


# ---- 两端都写的计数属性：同一处读法 ----

def test_state_integer_takes_integers_from_either_store_and_rejects_the_rest():
    """说明只点名字段与规则，不写读到的值（云端的 Decimal 照写会带出解释器内部的写法，这一句会到使用方终端）。"""
    assert state_integer({}, "claim_count", missing=0) == 0
    assert state_integer({}, "high_water_mark", missing=None) is None
    assert state_integer({"claim_count": 3}, "claim_count", missing=0) == 3
    assert state_integer({"claim_count": Decimal("3")}, "claim_count", missing=0) == 3
    for bad in ("3", 3.0, True, None, Decimal("2.5"), [3]):
        with pytest.raises(ValueError) as raised:
            state_integer({"claim_count": bad}, "claim_count", missing=0)
        assert str(raised.value) == "运行态的 claim_count 须为整数", bad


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
        [key] = attrs
        for store in stores:
            with pytest.raises(UNREADABLE_RECORD_ERRORS) as raised:
                store.load_run_state("r")
            assert type(raised.value) is ValueError  # 两端同一类，只按约定捕获 ValueError 的调用方两端都接得住
            assert str(raised.value) == f"运行态的 {key} 须为整数"  # 两端同一句，不写读到的值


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


@pytest.mark.parametrize("content", [b"{broken", b"\xff\xfe", b"[]", b"null"],
                         ids=["json", "encoding", "not-an-object", "json-null"])
def test_a_local_state_file_that_cannot_be_decoded_is_unreadable_with_the_same_error(tmp_path: Path, content):
    """本机 run_state.json 编码不对、JSON 损坏或不是对象（含 JSON 的 null：文件在而内容不是对象即读不出，只有文件不在才算不存在，与
    列举同一口径）：公共部分读不出，结果带的原异常与 `load_run_state` 抛出的相同，不抛出。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore

    (tmp_path / "r").mkdir()
    (tmp_path / "r" / "run_state.json").write_bytes(content)
    store = LocalRunStore(tmp_path)
    read = store.load_run_state_unless_finished("r")
    with pytest.raises(UNREADABLE_RECORD_ERRORS) as raised:
        store.load_run_state("r")
    assert (read.status, read.state, read.unreadable) == (None, None, True)
    assert type(read.error) is type(raised.value) and str(read.error) == str(raised.value)


def test_a_rest_that_parses_but_a_common_part_that_does_not_is_unreadable_on_both_reads(tmp_path: Path, ddb_run_store):
    """本格式解析得了而公共部分读不出（本机 job 的 scope_id 不是字符串，云端写入序号不是整数）：未结束的 run 两种读法都读不出，原异常
    同是公共部分的那一个（`serialize.full_run_state` 先过公共部分的解析），显示完整运行态的命令与处置对它得出同一个读不出。"""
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
        with pytest.raises(CommonPartUnreadable) as raised:
            store.load_run_state("r")
        assert str(raised.value) == str(read.error)


def test_a_finished_run_whose_rest_parses_is_read_whole_without_checking_the_write_seq(ddb_run_store):
    """run 级状态已是终态、其余部分按本格式解析得了：`load_run_state` 照常读出整份运行态，公共部分对已结束的 run 不核写入序号（云端写入
    序号不是整数也一样，完整解析不读它）。"""
    ddb_run_store._table.put_item(Item={"run_id": "r", "item_type": "STATE", "status": "failed",
                                        "jobs": {"a": {"status": "failed"}}, "write_seq": "x"})
    assert ddb_run_store.load_run_state("r").status is Status.FAILED
    assert ddb_run_store.load_run_state_unless_finished("r").finished


# ---- 按本格式的完整解析按字段的声明核类型：两个 run store 同一处判据（`serialize.state_string`） ----

# (编号, 字段所在, 字段名, 本机写下的值, 云端写下的值)；云端条目以 scope_id 为 Map 的键、run 标识是表的分区键，两者在云端都只能是字符串，
# 只在本机改。末几项是假值（0、false、空数组、空对象）：可省的字段只有缺席或为 null 才读作 None，假值与别的非字符串值一样不合
_WRONGLY_TYPED = [
    ("run-id", "run", "run_id", 7, None),
    ("started-at", "run", "started_at", 1731225600, Decimal(1731225600)),
    ("ended-at", "run", "ended_at", ["t"], ["t"]),
    ("run-message", "run", "message", 5, Decimal(5)),
    ("scope-id", "job", "scope_id", 3, None),
    ("session-id", "job", "session_id", 7, Decimal(7)),
    ("claimed-at", "job", "claimed_at", {"t": 1}, {"t": 1}),
    ("result-id", "job", "result_id", 9, Decimal(9)),
    ("job-message", "job", "message", True, True),
    ("run-message-zero", "run", "message", 0, Decimal(0)),
    ("session-id-false", "job", "session_id", False, False),
    ("started-at-empty-array", "run", "started_at", [], []),
    ("claimed-at-empty-object", "job", "claimed_at", {}, {}),
]


def _wrongly_typed_record(status: str, where: str, key: str, value, *, cloud: bool) -> dict:
    """一份运行态（两个 job 与 run 同一状态，a 已认领），把 where（run 级或 job a 的条目）里的 key 改成 value。"""
    jobs = {"a": {"status": status, "claimed_at": "t1"}, "b": {"status": status}}
    raw = _state(status, jobs, cloud=cloud, started_at="t0", **({"ended_at": "t9"} if status == "failed" else {}))
    if where == "run":
        raw[key] = value
    else:
        (raw["jobs"]["a"] if cloud else raw["jobs"][0])[key] = value
    return raw


@pytest.mark.parametrize("status", ["failed", "running"], ids=["finished", "unfinished"])
@pytest.mark.parametrize("where, key, local_value, cloud_value", [r[1:] for r in _WRONGLY_TYPED],
                         ids=[r[0] for r in _WRONGLY_TYPED])
def test_a_wrongly_typed_field_makes_the_whole_state_unreadable_on_both_run_stores(tmp_path: Path, ddb_run_store, status,
                                                                                  where, key, local_value, cloud_value):
    """运行态里的字符串字段类型不对（本机读回的是整数、数组、对象或布尔，云端数值读回是 Decimal）：按标识读整份运行态即读不出，抛「读不出」
    口径之内的异常，说明点名这个字段、不写读到的值在解释器里的类型名（这一句会到使用方终端）；已结束的 run 公共部分不核 jobs，只有
    完整解析这一关，同样读不出。只问是否已结束的读法对已结束的仍给已结束（只看 run 级状态，不经完整解析），对未结束的给读不出。本机
    条目的 scope_id 不是字符串时，未结束的 run 由公共部分先挡下（它的说明是 job 清单的形态）。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore

    stores = [("local", local_value)] + ([("cloud", cloud_value)] if cloud_value is not None else [])
    for backend, value in stores:
        raw = _wrongly_typed_record(status, where, key, value, cloud=backend == "cloud")
        if backend == "local":
            (tmp_path / "r").mkdir(exist_ok=True)
            (tmp_path / "r" / "run_state.json").write_text(json.dumps(raw), encoding="utf-8")
            store = LocalRunStore(tmp_path)
        else:
            ddb_run_store._table.put_item(Item={**raw, "item_type": "STATE"})
            store = ddb_run_store
        with pytest.raises(UNREADABLE_RECORD_ERRORS) as raised:
            store.load_run_state("r")
        if (backend, status, key) == ("local", "running", "scope_id"):
            assert isinstance(raised.value, CommonPartUnreadable) and "job 清单" in raised.value.what
        else:
            assert type(raised.value) is ValueError and str(raised.value).endswith(f"的 {key} 须为字符串"), (backend, raised.value)
            # 说明的三项各自在：所属的 job（job 条目里除 scope_id 之外的字段，scope_id 本身就是它的标识）、字段名、类型要求
            if where == "job" and key != "scope_id":
                assert "job a " in str(raised.value), (backend, raised.value)
            assert key in str(raised.value), (backend, raised.value)
            assert "须为字符串" in str(raised.value), (backend, raised.value)
        read = store.load_run_state_unless_finished("r")
        if status == "failed":
            assert (read.finished, read.unreadable, read.status) == (True, False, Status.FAILED), backend
        else:
            common_unreadable = isinstance(raised.value, CommonPartUnreadable)
            assert (read.finished, read.unreadable) == (False, True), backend
            assert read.status == (None if common_unreadable else Status.RUNNING)
            assert type(read.error) is type(raised.value) and str(read.error) == str(raised.value)


@pytest.mark.parametrize("status", ["failed", "running"], ids=["finished", "unfinished"])
@pytest.mark.parametrize("where, key, absent", [("job", "scope_id", True), ("job", "scope_id", False), ("run", "run_id", True),
                                                ("run", "run_id", False)],
                         ids=["scope-id-absent", "scope-id-null", "run-id-absent", "run-id-null"])
def test_a_required_field_absent_or_null_makes_a_local_state_unreadable(tmp_path: Path, status, where, key, absent):
    """本机运行态里必有的字符串字段（run 标识、job 条目的 scope_id）缺席或为 null：按标识读整份运行态即读不出，不读出标识为 None 的
    运行态或 job 条目。run 标识公共部分不核，已结束的 run 公共部分也不核 jobs，这几种只有完整解析这一关；未结束的 run 的条目缺 scope_id
    由公共部分先挡下。云端的这两项是表的分区键与 jobs Map 的键，缺不了。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore

    raw = _wrongly_typed_record(status, where, key, None, cloud=False)
    if absent:
        (raw if where == "run" else raw["jobs"][0]).pop(key)
    (tmp_path / "r").mkdir()
    (tmp_path / "r" / "run_state.json").write_text(json.dumps(raw), encoding="utf-8")
    store = LocalRunStore(tmp_path)
    with pytest.raises(UNREADABLE_RECORD_ERRORS) as raised:
        store.load_run_state("r")
    assert isinstance(raised.value, CommonPartUnreadable) is (status == "running" and key == "scope_id"), raised.value
    if not isinstance(raised.value, CommonPartUnreadable):
        # 完整解析的说明点名字段，缺席与为 null 各一句；不是 KeyError 的原文（这一句经 `status`、`explain` 到使用方终端）
        owner = "运行态" if where == "run" else "运行态里 job 条目"
        assert (type(raised.value), str(raised.value)) == (ValueError, f"{owner}的 {key} {'缺失' if absent else '须为字符串'}")
    read = store.load_run_state_unless_finished("r")
    assert (read.finished, read.unreadable) == ((True, False) if status == "failed" else (False, True))


# jobs 缺失或不是约定的容器形态的几种改法（本机是对象的列表，云端是以 scope_id 为键、值为对象的 Map），作用于两种形态各自的原始记录
_JOBS_NOT_WELL_FORMED = {
    "missing": _drop_jobs,
    "a-string": _set(jobs="坏了"),
    "a-number": _set(jobs=3),
    "an-entry-not-an-object": lambda raw: raw.update(jobs=["a"] if isinstance(raw["jobs"], list) else {"a": "failed"}),
}


@pytest.mark.parametrize("damage", list(_JOBS_NOT_WELL_FORMED))
def test_jobs_missing_or_not_well_formed_in_a_finished_run_say_the_common_part_sentence_on_both_run_stores(
        tmp_path: Path, ddb_run_store, damage):
    """已结束的 run 的 jobs 缺失或不是约定的容器形态：公共部分不核已结束的 run 的 jobs，按本格式的完整解析读到它，抛「读不出」口径之内的
    异常，说明与公共部分对 jobs 读不出说的是同一句，不带解释器的报错原文（这一句经 `status`、`explain` 到使用方终端）。两个 run store
    一样，抛的都是 ValueError。"""
    for store in _write_both(tmp_path, ddb_run_store, "failed", _JOBS_NOT_WELL_FORMED[damage]):
        with pytest.raises(UNREADABLE_RECORD_ERRORS) as raised:
            store.load_run_state("r")
        assert type(raised.value) is ValueError, (type(store).__name__, raised.value)
        assert str(raised.value) == "job 清单缺失或形态不对", (type(store).__name__, raised.value)


def test_cloud_jobs_that_are_a_list_in_a_finished_run_are_unreadable_with_a_value_error(ddb_run_store):
    """云端已结束的 STATE 里 jobs 是列表（本机的形态，不是以 scope_id 为键的 Map）：按标识读整份运行态抛 ValueError，说明是 job 清单的
    那一句。"""
    ddb_run_store._table.put_item(Item={"run_id": "r", "item_type": "STATE", "status": "failed", "write_seq": 4,
                                        "jobs": [{"scope_id": "a", "status": "failed"}]})
    with pytest.raises(UNREADABLE_RECORD_ERRORS) as raised:
        ddb_run_store.load_run_state("r")
    assert type(raised.value) is ValueError
    assert str(raised.value) == "job 清单缺失或形态不对"


@pytest.mark.parametrize("status", ["failed", "running"], ids=["finished", "unfinished"])
@pytest.mark.parametrize("jobs", [{}, ""], ids=["an-empty-map", "an-empty-string"])
def test_local_jobs_that_are_an_empty_map_or_an_empty_string_are_not_read_as_no_jobs(tmp_path: Path, status, jobs):
    """本机运行态的 jobs 是空映射或空串（都不是列表，迭代起来却是空的）：按标识读整份运行态即读不出，抛 ValueError，说明是 job 清单的
    那一句，不读成没有 job（读成没有 job 会让结束写把这个 run 记成 passed）。已结束的由完整解析挡下，未结束的由公共部分挡下。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore

    (tmp_path / "r").mkdir()
    (tmp_path / "r" / "run_state.json").write_text(json.dumps({"run_id": "r", "status": status, "jobs": jobs}),
                                                    encoding="utf-8")
    with pytest.raises(ValueError) as raised:
        LocalRunStore(tmp_path).load_run_state("r")
    assert type(raised.value) is (ValueError if status == "failed" else CommonPartUnreadable)
    assert str(raised.value) == "job 清单缺失或形态不对"


@pytest.mark.parametrize("status", ["failed", "running"], ids=["finished", "unfinished"])
def test_local_jobs_that_are_an_empty_list_read_as_no_jobs(tmp_path: Path, status):
    """本机运行态的 jobs 是空列表：合乎约定，照常读出，没有 job。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore

    (tmp_path / "r").mkdir()
    (tmp_path / "r" / "run_state.json").write_text(json.dumps({"run_id": "r", "status": status, "jobs": []}),
                                                    encoding="utf-8")
    state = LocalRunStore(tmp_path).load_run_state("r")
    assert (state.run_id, state.status, state.jobs) == ("r", Status(status), {})


def _drop_job_status(raw: dict) -> None:
    jobs = raw["jobs"]
    (jobs[0] if isinstance(jobs, list) else jobs["a"]).pop("status")


# 已结束的 run 里 job a 的状态读不出的几种改法，作用于两种形态各自的原始记录
_JOB_STATUS_UNREADABLE = {
    "absent": _drop_job_status,
    "unknown": _job_status("queued"),
    "null": _job_status(None),
    "a-list": _job_status(["failed"]),
}


@pytest.mark.parametrize("damage", list(_JOB_STATUS_UNREADABLE))
def test_a_job_status_that_cannot_be_read_in_a_finished_run_names_the_job_on_both_run_stores(
        tmp_path: Path, ddb_run_store, damage):
    """已结束的 run 里某个 job 条目的状态缺失或不是认得的取值：公共部分不核已结束的 run 的 jobs，按本格式的完整解析读到它，抛
    ValueError，说明点名这个 job 与读不出的是它的状态，不带解释器或枚举的报错原文（这一句经 `status`、`explain` 到使用方终端）。两个
    run store 同一句。"""
    for store in _write_both(tmp_path, ddb_run_store, "failed", _JOB_STATUS_UNREADABLE[damage]):
        with pytest.raises(ValueError) as raised:
            store.load_run_state("r")
        assert (type(raised.value), str(raised.value)) == (ValueError, "运行态里 job a 的状态缺失或不是认得的状态值"), (
            type(store).__name__, raised.value)


def test_a_full_parse_given_an_unreadable_run_status_says_the_common_part_sentence():
    """完整解析的入口直接拿到 run 级状态读不出的记录（两个 run store 都先过公共部分，到不了这里）：抛 ValueError，说明与公共部分对 run 级
    状态读不出说的是同一句，不带解释器或枚举的报错原文。"""
    from gherkai_core.serialize import run_state_from_raw

    for cloud in (False, True):
        for change, case in ((_set(status="cancelled"), "不是认得的状态值"), (lambda raw: raw.pop("status"), "缺失")):
            raw = _state("failed", {"a": {"status": "failed"}}, cloud=cloud)
            change(raw)
            with pytest.raises(ValueError) as raised:
                run_state_from_raw(raw, cloud=cloud)
            with pytest.raises(CommonPartUnreadable) as common:
                common_run_status(raw, cloud=cloud)
            assert (type(raised.value), str(raised.value)) == (ValueError, common.value.what)
            assert "run 级状态" in str(raised.value)
            assert case in str(raised.value)


def test_mixed_scope_id_types_in_a_finished_local_state_are_unreadable():
    """本机 jobs 里 scope_id 有整数也有字符串（已结束的 run：公共部分不核 jobs）：完整解析读不出，不读出一份 scope_id 混着类型的运行态
    交给排序与组装（那里会以 TypeError 出现在终端上）。"""
    from gherkai_core.serialize import run_state_from_dict

    with pytest.raises(ValueError, match="scope_id 须为字符串"):
        run_state_from_dict({"run_id": "r", "status": "passed",
                             "jobs": [{"scope_id": "a", "status": "passed"}, {"scope_id": 1, "status": "passed"}]})


def test_optional_string_fields_absent_or_null_read_as_none_on_both_run_stores(tmp_path: Path, ddb_run_store):
    """可省的字符串字段缺席或为 null 都读作 None（本机写端把没有会话的 job 写成 null），两端读出的运行态相同。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore

    nulls = {"session_id": None, "claimed_at": None, "result_id": None, "message": None}
    jobs = {"a": {"status": "running", **nulls}, "b": {"status": "pending"}}
    local_raw = _state("running", jobs, cloud=False, started_at=None, message=None)
    cloud_raw = _state("running", jobs, cloud=True, started_at=None, message=None)
    (tmp_path / "r").mkdir()
    (tmp_path / "r" / "run_state.json").write_text(json.dumps(local_raw), encoding="utf-8")
    ddb_run_store._table.put_item(Item={**cloud_raw, "item_type": "STATE"})
    got = [store.load_run_state("r") for store in (LocalRunStore(tmp_path), ddb_run_store)]
    assert got[0] == got[1]
    assert (got[0].started_at, got[0].ended_at, got[0].message) == (None, None, None)
    assert all((js.session_id, js.claimed_at, js.result_id, js.message) == (None, None, None, None) for js in got[0].jobs.values())


def test_an_empty_optional_string_reads_back_as_itself_on_both_run_stores(tmp_path: Path, ddb_run_store):
    """可省的字符串字段是空串时两端都原样读回空串，不当作缺席：读作 None 的只有缺席与 null。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore

    jobs = {"a": {"status": "running", "session_id": "", "claimed_at": "", "result_id": "", "message": ""}}
    (tmp_path / "r").mkdir()
    (tmp_path / "r" / "run_state.json").write_text(
        json.dumps(_state("running", jobs, cloud=False, started_at="", ended_at="", message="")), encoding="utf-8")
    ddb_run_store._table.put_item(Item={**_state("running", jobs, cloud=True, started_at="", ended_at="", message=""),
                                        "item_type": "STATE"})
    got = [store.load_run_state("r") for store in (LocalRunStore(tmp_path), ddb_run_store)]
    assert got[0] == got[1]
    assert (got[0].started_at, got[0].ended_at, got[0].message) == ("", "", "")
    js = got[0].jobs["a"]
    assert (js.session_id, js.claimed_at, js.result_id, js.message) == ("", "", "", "")


# ---- 各条件写入口判断 run 是否已结束只看 run 级状态：两个 run store 同一组记录 ----

# 对已结束（aborted）的 run 的运行态里 run 级状态之外的部分的改动；本机与云端各自形态里都能造出的几种，外加各自独有的一种
_ENDED_REST_DAMAGE = {
    "without-jobs": _drop_jobs,
    "jobs-not-a-container": _set(jobs="坏了"),
    "job-status-unknown": _job_status("queued"),
    "claim-count-not-an-integer": _set(claim_count="many"),
}


def _ended_with_a_damaged_rest(tmp_path: Path, ddb_run_store, damage: str) -> tuple:
    """同一条已结束、其余部分改坏的记录按两种形态各写一份，返回两个 run store 与读原始记录的函数（本机读文件字节，云端读整个条目）。"""
    stores = _write_both(tmp_path, ddb_run_store, "aborted", _ENDED_REST_DAMAGE[damage])

    def raw_local():
        return (tmp_path / "r" / "run_state.json").read_bytes()

    def raw_cloud():
        return ddb_run_store._table.get_item(Key={"run_id": "r", "item_type": "STATE"}, ConsistentRead=True)["Item"]

    return tuple(zip(stores, (raw_local, raw_cloud)))


@pytest.mark.parametrize("damage", list(_ENDED_REST_DAMAGE))
def test_every_conditional_write_reads_a_finished_run_by_its_run_status_on_both_run_stores(tmp_path: Path, ddb_run_store,
                                                                                         damage):
    """run 级状态已是终态、其余部分坏了（ADR 0054 决策六末条）：两个 run store 的各条件写入口都按已结束返回各自的值、不写，记录原样
    不动，不论其余部分坏成什么样——结束写与执行中的写、认领、投影为 False，终态写为 ALREADY_ENDED。"""
    from gherkai_core.model import JobState, RunState
    from gherkai_core.run_status import RUN_ENDINGS, CommitOutcome

    projected = RunState(run_id="r", status=Status.RUNNING, high_water_mark=9,
                         jobs={"a": JobState("a", Status.RUNNING), "b": JobState("b", Status.RUNNING)})
    for store, raw in _ended_with_a_damaged_rest(tmp_path, ddb_run_store, damage):
        before = raw()
        assert store.end_run("r", RUN_ENDINGS["settle-past-deadline"], ended_at="t") is False
        assert store.end_run("r", RUN_ENDINGS["deadline"], ended_at="t") is False
        assert store.commit_job_states("r", [JobState("a", Status.PASSED, claimed_at="t1")],
                                       ended_at="t") is CommitOutcome.ALREADY_ENDED
        assert store.update_job_state("r", JobState("a", Status.RUNNING, session_id="s")) is False
        assert store.try_claim_job("r", "b", claimed_at="t2") is False
        assert store.project_state("r", projected) is False
        assert raw() == before


def _count_file_reads(monkeypatch, path: Path) -> list:
    """记下以读的方式打开 path 的每一次，打开照常执行：经 `io.open` 与内建的 `open` 的（pathlib 的 read_text 与 read_bytes 都经前者）
    记下 mode；经 `os.open` 以只读方式打开、得到的描述符与 path 是同一个文件的（含相对于目录描述符打开的）记 "os.open"。"""
    import builtins
    import io
    import os

    reads: list = []
    real_open, real_os_open, target = io.open, os.open, os.path.realpath(path)

    def counting_open(file, mode="r", *args, **kw):
        if (isinstance(file, (str, bytes, os.PathLike)) and not any(c in mode for c in "wax+")
                and os.path.realpath(os.fsdecode(file)) == target):
            reads.append(mode)
        return real_open(file, mode, *args, **kw)

    def counting_os_open(file, flags, *args, **kw):
        fd = real_os_open(file, flags, *args, **kw)
        if not flags & (os.O_WRONLY | os.O_RDWR):
            try:
                same = os.path.samestat(os.fstat(fd), os.stat(target))
            except OSError:
                same = False
            if same:
                reads.append("os.open")
        return fd

    monkeypatch.setattr(io, "open", counting_open)
    monkeypatch.setattr(builtins, "open", counting_open)
    monkeypatch.setattr(os, "open", counting_os_open)
    return reads


def _count_get_items(ddb_run_store) -> tuple[list, object]:
    """记下这个 DynamoDBRunStore 的表发出的每一次 GetItem（记下请求的键，在组装请求之前记），返回（记录, 停止记录的函数）。"""
    calls: list = []
    events = ddb_run_store._table.meta.client.meta.events

    def record(params, **_):
        calls.append(params["Key"])

    events.register("before-parameter-build.dynamodb.GetItem", record)
    return calls, lambda: events.unregister("before-parameter-build.dynamodb.GetItem", record)


def test_a_commit_with_bad_arguments_is_rejected_before_the_run_is_found_finished(tmp_path: Path, ddb_run_store):
    """终态写不依赖运行态的参数校验先于读运行态（`run_status.check_commit_write`）：run 已结束、其余部分坏了时，空的、重复的与不是终态的
    参数照样抛 ValueError，不因 run 已结束而按已结束放过；运行态一次也不读（本机不打开 run_state.json，云端不发 GetItem），读取本身会
    失败时调用方收到的也是参数错误；记录不动。"""
    from gherkai_core.model import JobState

    bad_arguments = ([], [JobState("a", Status.PASSED), JobState("a", Status.FAILED)], [JobState("a", Status.RUNNING)])
    for store, raw in _ended_with_a_damaged_rest(tmp_path, ddb_run_store, "without-jobs"):
        before = raw()
        for bad in bad_arguments:
            with pytest.MonkeyPatch.context() as mp:
                if store is ddb_run_store:
                    reads, stop = _count_get_items(ddb_run_store)
                else:
                    reads, stop = _count_file_reads(mp, tmp_path / "r" / "run_state.json"), lambda: None
                try:
                    with pytest.raises(ValueError) as raised:
                        store.commit_job_states("r", bad, ended_at="t")
                finally:
                    stop()
            assert type(raised.value) is ValueError, (type(store).__name__, bad)
            assert reads == [], (type(store).__name__, bad)
        assert raw() == before


def test_an_unfinished_run_whose_state_cannot_be_read_is_unreadable_on_every_conditional_write_that_reads_it(tmp_path: Path,
                                                                                                         ddb_run_store):
    """run 未结束而公共部分读不出（本机 job 的 scope_id 不是字符串，云端写入序号不是整数）：读记录的条件写入口（两个 adapter 的结束写与
    终态写、云端条件不成立的执行中的写，本机的每个写入口）照常按读不出抛出，抛的与 `load_run_state` 对同一条记录抛出的相同（公共部分的
    `CommonPartUnreadable`、同一句），处置与显示完整运行态的命令因而说同一句；不按已结束返回；记录不动。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore
    from gherkai_core.model import JobState
    from gherkai_core.run_status import RUN_ENDINGS

    (tmp_path / "r").mkdir()
    local_path = tmp_path / "r" / "run_state.json"
    local_path.write_text(json.dumps({"run_id": "r", "status": "running",
                                      "jobs": [{"scope_id": 3, "status": "running"}, {"scope_id": "b", "status": "pending"}]}),
                          encoding="utf-8")
    ddb_run_store._table.put_item(Item={"run_id": "r", "item_type": "STATE", "status": "running", "write_seq": "x",
                                        "jobs": {"a": {"status": "running"}, "b": {"status": "pending"}}})
    local = LocalRunStore(tmp_path)
    before = {"local": local_path.read_bytes(), "cloud": _cloud_state(ddb_run_store)}

    def raises_what_load_run_state_raises(store, write) -> None:
        with pytest.raises(CommonPartUnreadable) as loaded:
            store.load_run_state("r")
        with pytest.raises(UNREADABLE_RECORD_ERRORS) as raised:
            write()
        assert (type(raised.value), str(raised.value)) == (CommonPartUnreadable, str(loaded.value))

    for store in (local, ddb_run_store):
        raises_what_load_run_state_raises(store, lambda: store.end_run("r", RUN_ENDINGS["settle-past-deadline"], ended_at="t"))
        raises_what_load_run_state_raises(
            store, lambda: store.commit_job_states("r", [JobState("b", Status.PASSED)], ended_at="t"))
    # 云端执行中的写对不在 Map 里的 job 条件不成立，据带回的条目判断 run 是否已结束
    raises_what_load_run_state_raises(ddb_run_store, lambda: ddb_run_store.update_job_state("r", JobState("c", Status.RUNNING)))
    for write in (lambda: local.update_job_state("r", JobState("b", Status.RUNNING)),
                  lambda: local.try_claim_job("r", "b", claimed_at="t2"),
                  lambda: local.project_state("r", _projection_of_b())):
        raises_what_load_run_state_raises(local, write)
    assert {"local": local_path.read_bytes(), "cloud": _cloud_state(ddb_run_store)} == before


def test_an_unfinished_run_whose_rest_cannot_be_parsed_is_unreadable_on_every_conditional_write_that_reads_it(tmp_path: Path,
                                                                                                           ddb_run_store):
    """run 未结束、公共部分读得出而其余部分按本格式解析不了（认领计数不是整数）：读记录的条件写入口（本机的五个写入口，云端的结束写与
    终态写）都抛 ValueError，说明点名认领计数与规则，与 `load_run_state` 对同一条记录抛出的相同；不按已结束返回；记录不动。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore
    from gherkai_core.model import JobState
    from gherkai_core.run_status import RUN_ENDINGS

    jobs = {"a": {"status": "running", "claimed_at": "t1"}, "b": {"status": "pending"}}
    (tmp_path / "r").mkdir()
    local_path = tmp_path / "r" / "run_state.json"
    local_path.write_text(json.dumps(_state("running", jobs, cloud=False, claim_count="many")), encoding="utf-8")
    ddb_run_store._table.put_item(Item={**_state("running", jobs, cloud=True, claim_count="many"), "item_type": "STATE"})
    local = LocalRunStore(tmp_path)
    before = {"local": local_path.read_bytes(), "cloud": _cloud_state(ddb_run_store)}
    writes = [(local, lambda: local.end_run("r", RUN_ENDINGS["settle-past-deadline"], ended_at="t")),
              (local, lambda: local.commit_job_states("r", [JobState("b", Status.PASSED)], ended_at="t")),
              (local, lambda: local.update_job_state("r", JobState("b", Status.RUNNING))),
              (local, lambda: local.try_claim_job("r", "b", claimed_at="t2")),
              (local, lambda: local.project_state("r", _projection_of_b())),
              (ddb_run_store, lambda: ddb_run_store.end_run("r", RUN_ENDINGS["settle-past-deadline"], ended_at="t")),
              (ddb_run_store, lambda: ddb_run_store.commit_job_states("r", [JobState("b", Status.PASSED)], ended_at="t"))]
    for store, write in writes:
        with pytest.raises(ValueError) as raised:
            write()
        assert type(raised.value) is ValueError
        assert "claim_count" in str(raised.value)
        assert "须为整数" in str(raised.value)
        with pytest.raises(ValueError) as loaded:
            store.load_run_state("r")
        assert str(raised.value) == str(loaded.value)
    assert {"local": local_path.read_bytes(), "cloud": _cloud_state(ddb_run_store)} == before


def _cloud_state(ddb_run_store) -> dict:
    """云端 run r 的整个 STATE 条目（强一致读）。"""
    return ddb_run_store._table.get_item(Key={"run_id": "r", "item_type": "STATE"}, ConsistentRead=True)["Item"]


def _projection_of_b():
    """一次把 b 投影为执行中的投影写的参数。"""
    from gherkai_core.model import JobState, RunState

    return RunState(run_id="r", status=Status.RUNNING, high_water_mark=1, jobs={"b": JobState("b", Status.RUNNING)})


@pytest.mark.parametrize("content", [b"null", b"[]"], ids=["json-null", "not-an-object"])
def test_a_local_state_file_that_is_not_an_object_is_unreadable_on_every_write(tmp_path: Path, content):
    """本机 run_state.json 在而内容不是对象（含 JSON 的 null）：各写入口按读不出抛出，不当作运行态不存在（不抛 FileNotFoundError、不按
    写不成返回 False）；文件不动。只有文件不在才算不存在。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore
    from gherkai_core.model import JobState
    from gherkai_core.run_status import RUN_ENDINGS

    (tmp_path / "r").mkdir()
    (tmp_path / "r" / "run_state.json").write_bytes(content)
    store = LocalRunStore(tmp_path)
    for write in (lambda: store.end_run("r", RUN_ENDINGS["settle-past-deadline"], ended_at="t"),
                  lambda: store.commit_job_states("r", [JobState("a", Status.PASSED)], ended_at="t"),
                  lambda: store.update_job_state("r", JobState("a", Status.RUNNING)),
                  lambda: store.try_claim_job("r", "a", claimed_at="t2"),
                  lambda: store.project_state("r", _projection_of_b())):
        with pytest.raises(CommonPartUnreadable):
            write()
    assert (tmp_path / "r" / "run_state.json").read_bytes() == content
