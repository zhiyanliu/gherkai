"""运行态的公共部分在 core 一处解析（`serialize.common_run_status`，ADR 0037 决策 7「运行态的公共部分」、ADR 0041 决策七「云端实现」
条末），以及两端都写的运行态属性的同一处读法（整数属性 `serialize.state_integer`，字符串属性 `serialize.state_string`：按本格式的
完整解析按字段的声明核类型）。

公共部分的解析两种形态各测一遍：本机 run_state.json（jobs 为带 scope_id 的列表）与云端 STATE 条目（jobs 为以 scope_id 为键的 Map，
另有写入序号；数值读回是 Decimal）。两个 run store 按标识读运行态的两种读法、各条件写入口判断 run 是否已结束，都对同一组记录一起测。
两个 run store 的列举怎样用它、两端对拍见 test_list_runs.py，闸与结束写的 error 变体怎样用它见 test_ddb_run_store.py 与
test_ddb_error_ending.py。
"""
from __future__ import annotations

import dataclasses
import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from gherkai_core.model import JobState, RunState, Status
from gherkai_core.run_status import RUN_ENDINGS
from gherkai_core.serialize import (
    COMMON_STATUS_VALUES,
    UNFINISHED_STATUS_VALUES,
    UNREADABLE_RECORD_ERRORS,
    CommonPartUnreadable,
    common_run_status,
    listed_status,
    state_integer,
    write_seq_of,
)

# 整份出口的共用辅助在 cli/tests（与 _doc_rules.py 同样经 sys.path 复用）
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import Raised, aws_requests, opened_files  # noqa: E402


def _typed(value):
    """值展开成带确切类型的嵌套元组：数据类逐字段、映射逐项、列表与元组逐项，其余的值连同它的类型。这样比较时 Status 与它的字符串值、
    云端读回的 Decimal 与 int、Decimal(1) 与 True 不相等（它们在 Python 里按值相等，数据类与条目的相等照不出这种差别）。返回值与读回的
    整份记录都按它比。"""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return type(value), tuple((f.name, _typed(getattr(value, f.name))) for f in dataclasses.fields(value))
    if isinstance(value, dict):
        return dict, tuple((key, _typed(item)) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return type(value), tuple(_typed(item) for item in value)
    return type(value), value


def _exit(call, *args, **kwargs):
    """调用一次，给出整份出口：返回值按 `_typed` 展开；抛出时是确切类型与整句（`Raised`），公共部分读不出的另带它的 `what`。"""
    try:
        value = call(*args, **kwargs)
    except CommonPartUnreadable as exc:
        return Raised(type(exc), str(exc)), exc.what
    except Exception as exc:  # noqa: BLE001 —— 异常本身就是要比对的出口
        return Raised(type(exc), str(exc))
    return _typed(value)


def _unreadable(what: str) -> tuple:
    """公共部分读不出时 `_exit` 给出的出口：抛 CommonPartUnreadable，整句与 `what` 同为这一句。"""
    return Raised(CommonPartUnreadable, what), what


def _expected_state(status: Status, jobs: dict, *, text=None, claim_count: int = 0) -> RunState:
    """期望读出的 run r 的运行态，每个字段都写出：jobs 给成 {scope_id: 状态}；run 级的起止时刻与说明、各 job 的会话标识、认领时刻、点名
    明细的标识与说明这七项同为 text；高水位为 None。"""
    return RunState(run_id="r", status=status,
                    jobs={sid: JobState(scope_id=sid, status=job_status, session_id=text, claimed_at=text, result_id=text,
                                        message=text) for sid, job_status in jobs.items()},
                    started_at=text, ended_at=text, high_water_mark=None, message=text, claim_count=claim_count)


def _stored(tmp_path: Path, ddb_run_store, raw: dict, *, cloud: bool):
    """把一份运行态写进一个 run store（本机写 r/run_state.json，云端写 STATE 条目），返回这个 run store。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore

    if cloud:
        ddb_run_store._table.put_item(Item={**raw, "item_type": "STATE"})
        return ddb_run_store
    (tmp_path / "r").mkdir()
    (tmp_path / "r" / "run_state.json").write_text(json.dumps(raw), encoding="utf-8")
    return LocalRunStore(tmp_path)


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
    raw = _state("running", jobs, cloud=cloud, started_at=Decimal(17) if cloud else 17, message={"x": 1}, claim_count="many",
                 status_group="passed")
    assert common_run_status(raw, cloud=cloud) is Status.RUNNING
    raw["status_group"] = "bogus"  # 不是认得的分组值
    assert common_run_status(raw, cloud=cloud) is Status.RUNNING
    raw.pop("status_group")
    assert common_run_status(raw, cloud=cloud) is Status.RUNNING


@pytest.mark.parametrize("cloud", [False, True], ids=["local", "cloud"])
@pytest.mark.parametrize("status", sorted(COMMON_STATUS_VALUES - UNFINISHED_STATUS_VALUES))
def test_an_ended_run_status_is_read_without_checking_jobs_or_the_write_seq(cloud, status):
    """先读 run 级状态：已是终态的到此为止，jobs 的容器形态、各 job 的状态与写入序号坏了都一样读得出（run 是否结束只看 run 级状态）。
    jobs 是列表时，本机条目的 scope_id 是整数，云端的是另一种形态的容器（列表不是 Map）。"""
    expected = {"aborted": Status.ABORTED, "error": Status.ERROR, "failed": Status.FAILED, "passed": Status.PASSED,
                "skipped": Status.SKIPPED}[status]
    as_a_list = [{"scope_id": "a" if cloud else 3, "status": status}]
    for broken in ({"jobs": "broken"}, {"jobs": None}, {"jobs": as_a_list}, {"write_seq": "x"}):
        raw = {**_state(status, {"a": {"status": "queued"}}, cloud=cloud), **broken}
        assert common_run_status(raw, cloud=cloud) is expected, broken


_ABSENT = object()  # 改动里的这个值表示去掉那一项

# (编号, 对一份 pending 记录的改动：本机与云端各自写下的值, 公共部分读不出时的那一句)；云端的数值读回是 Decimal
_UNREADABLE_ANY_FORM = [
    ("status-uppercase", {"status": "PENDING"}, {"status": "PENDING"}, "run 级状态缺失或不是认得的状态值"),
    ("status-cancelled", {"status": "cancelled"}, {"status": "cancelled"}, "run 级状态缺失或不是认得的状态值"),
    ("status-number", {"status": 1}, {"status": Decimal(1)}, "run 级状态缺失或不是认得的状态值"),
    ("status-null", {"status": None}, {"status": None}, "run 级状态缺失或不是认得的状态值"),
    ("status-absent", {"status": _ABSENT}, {"status": _ABSENT}, "run 级状态缺失或不是认得的状态值"),
    ("jobs-null", {"jobs": None}, {"jobs": None}, "job 清单缺失或形态不对"),
    ("jobs-string", {"jobs": "x"}, {"jobs": "x"}, "job 清单缺失或形态不对"),
]


@pytest.mark.parametrize("cloud", [False, True], ids=["local", "cloud"])
@pytest.mark.parametrize("entry", ["common_run_status", "listed_status"])
@pytest.mark.parametrize("local_change, cloud_change, what", [r[1:] for r in _UNREADABLE_ANY_FORM],
                         ids=[r[0] for r in _UNREADABLE_ANY_FORM])
def test_an_unreadable_common_part_says_which_part_in_one_sentence_and_is_listed_without_a_status(
        cloud, entry, local_change, cloud_change, what):
    """run 级状态读不出（值在而不是认得的状态值、为 null 或缺席），或 run 未结束而 jobs 读不出：公共部分的解析抛 CommonPartUnreadable
    （落在「读不出」的口径之内），整句与 `what` 点名读不出的那一项并涵盖实际的情形，不只说缺失；列举时这一行的 run 级状态为 None。"""
    raw = _state("pending", {"a": {"status": "pending"}}, cloud=cloud)
    for key, value in (cloud_change if cloud else local_change).items():
        if value is _ABSENT:
            raw.pop(key)
        else:
            raw[key] = value
    if entry == "common_run_status":
        assert _exit(common_run_status, raw, cloud=cloud) == _unreadable(what)
        assert issubclass(CommonPartUnreadable, UNREADABLE_RECORD_ERRORS)
    else:
        assert _exit(listed_status, raw, cloud=cloud) == (type(None), None)


@pytest.mark.parametrize("cloud", [False, True], ids=["local", "cloud"])
@pytest.mark.parametrize("entry", [{"status": "queued"}, {"status": None}, {"message": "没有状态"}], ids=["queued", "null", "absent"])
def test_an_unfinished_run_with_an_unreadable_job_status_is_unreadable(cloud, entry):
    """未结束的 run 里 job b 的状态缺失或不是认得的取值（job a 照常为 running）：公共部分读不出，整句与 `what` 点名读不出的是某个 job
    的状态，并涵盖实际的情形。"""
    raw = _state("running", {"a": {"status": "running"}, "b": entry}, cloud=cloud)
    assert _exit(common_run_status, raw, cloud=cloud) == _unreadable("某个 job 的状态缺失或不是认得的状态值")


def test_the_local_jobs_must_be_a_list_of_objects_with_a_scope_id():
    """本机未结束的 run：jobs 不是列表、条目不是对象或没有字符串的 scope_id（含 scope_id 是整数），公共部分读不出，整句与 `what` 都是
    「job 清单缺失或形态不对」。"""
    for status in ("pending", "running"):
        for jobs in ({"a": {"status": "pending"}}, ["a"], [{"status": "pending"}], [{"scope_id": 3, "status": "pending"}]):
            got = _exit(common_run_status, {"status": status, "jobs": jobs}, cloud=False)
            assert got == _unreadable("job 清单缺失或形态不对"), (status, jobs)
    assert common_run_status({"status": "pending", "jobs": []}, cloud=False) is Status.PENDING


@pytest.mark.parametrize("cloud, raw, expected", [
    pytest.param(True, {"run_id": "r", "status": "running", "jobs": [{"scope_id": "a", "status": "running"}]},
                 _unreadable("job 清单缺失或形态不对"), id="running-jobs-a-list"),
    pytest.param(True, {"status": "pending", "jobs": [{"scope_id": "a", "status": "pending"}]},
                 _unreadable("job 清单缺失或形态不对"), id="pending-jobs-a-list"),
    pytest.param(True, {"status": "pending", "jobs": {"a": "pending"}},
                 _unreadable("某个 job 的状态缺失或不是认得的状态值"), id="pending-an-entry-not-an-object"),
    *(pytest.param(True, {"run_id": "r", "status": "running", "jobs": {"a": {"status": "running"}}, "write_seq": seq},
                   _unreadable("写入序号不是整数"), id=f"running-write-seq-{name}")
      for name, seq in (("x", "x"), ("2.5", Decimal("2.5")), ("null", None))),
    *(pytest.param(True, {"status": "pending", "jobs": {}, "write_seq": seq}, _unreadable("写入序号不是整数"),
                   id=f"pending-write-seq-{name}")
      for name, seq in (("7", "7"), ("1.5", Decimal("1.5")), ("null", None), ("true", True), ("nan", Decimal("NaN")))),
    # 写入序号缺席不算读不出（条件取「仍没有这个属性」）
    pytest.param(True, {"run_id": "r", "status": "running", "jobs": {"a": {"status": "running"}}},
                 _typed(Status.RUNNING), id="running-write-seq-absent"),
    pytest.param(True, {"run_id": "r", "status": "running", "jobs": {"a": {"status": "running"}}, "write_seq": Decimal(3)},
                 _typed(Status.RUNNING), id="running-write-seq-3"),
    pytest.param(True, {"status": "pending", "jobs": {}}, _typed(Status.PENDING), id="pending-write-seq-absent"),
    # 已结束的不核 jobs 与写入序号
    pytest.param(True, {"run_id": "r", "status": "passed", "jobs": {"a": {"status": "passed"}}, "write_seq": "x"},
                 _typed(Status.PASSED), id="passed-write-seq-x"),
    pytest.param(True, {"run_id": "r", "status": "passed", "jobs": [{"scope_id": "a", "status": "passed"}]},
                 _typed(Status.PASSED), id="passed-jobs-a-list"),
    # 本机的运行态没有写入序号，不核
    pytest.param(False, {"status": "pending", "jobs": [], "write_seq": "x"}, _typed(Status.PENDING), id="local-write-seq-x"),
])
def test_the_cloud_jobs_must_be_a_map_of_objects_and_the_write_seq_an_integer(cloud, raw, expected):
    """云端未结束的条目：jobs 须为 Map、每项须为对象，写入序号在时须为整数，不合即公共部分读不出，整句与 `what` 点名那一项；写入序号
    缺席与整数都读出 run 级状态。已结束的条目不核这两项，照常读出。"""
    assert _exit(common_run_status, raw, cloud=cloud) == expected


@pytest.mark.parametrize("cloud", [False, True], ids=["local", "cloud"])
@pytest.mark.parametrize("raw", [None, [], "pending", 3], ids=["json-null", "a-list", "a-string", "a-number"])
def test_a_record_that_is_not_an_object_is_unreadable(cloud, raw):
    """运行态本身不是对象（JSON 的 null、列表、字符串或数）：公共部分的解析抛 CommonPartUnreadable（恰是这一类），整句与 `what` 都是
    「运行态不是对象」；列举时这一行的 run 级状态为 None。"""
    assert _exit(common_run_status, raw, cloud=cloud) == _unreadable("运行态不是对象")
    assert _exit(listed_status, raw, cloud=cloud) == (type(None), None)


def test_write_seq_of_reads_integers_and_tells_a_null_from_a_missing_attribute():
    """云端读回的 Decimal 读作 int（连同类型比，Decimal 与 int 按值相等照不出差别）。"""
    assert _exit(write_seq_of, {}) == (type(None), None)
    assert _exit(write_seq_of, {"write_seq": Decimal(7)}) == (int, 7)
    assert _exit(write_seq_of, {"write_seq": 0}) == (int, 0)
    assert _exit(write_seq_of, {"write_seq": None}) == _unreadable("写入序号不是整数")


# ---- 两端都写的计数属性：同一处读法 ----

def test_state_integer_takes_integers_from_either_store_and_rejects_the_rest():
    """说明只点名字段与规则，不写读到的值（云端的 Decimal 照写会带出解释器内部的写法，这一句会到使用方终端）。"""
    assert _exit(state_integer, {}, "claim_count", missing=0) == (int, 0)
    assert _exit(state_integer, {}, "high_water_mark", missing=None) == (type(None), None)
    assert _exit(state_integer, {"claim_count": 3}, "claim_count", missing=0) == (int, 3)
    assert _exit(state_integer, {"claim_count": Decimal("3")}, "claim_count", missing=0) == (int, 3)  # 读作 int，不是 Decimal
    for bad in ("3", 3.0, True, None, Decimal("2.5"), [3]):
        assert _exit(state_integer, {"claim_count": bad}, "claim_count", missing=0) == Raised(
            ValueError, "运行态的 claim_count 须为整数"), bad


@pytest.mark.parametrize("attrs, readable", [
    ({"claim_count": "2"}, False),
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
        expected = dataclasses.replace(_expected_state(Status.RUNNING, {"a": Status.RUNNING}, claim_count=3), high_water_mark=5)
        for store in stores:
            assert _exit(store.load_run_state, "r") == _typed(expected), type(store).__name__
    else:
        [key] = attrs
        for store in stores:
            with pytest.raises(UNREADABLE_RECORD_ERRORS) as raised:
                store.load_run_state("r")
            assert type(raised.value) is ValueError  # 两端同一类，只按约定捕获 ValueError 的调用方两端都接得住
            assert str(raised.value) == f"运行态的 {key} 须为整数"  # 两端同一句，不写读到的值


@pytest.mark.parametrize("cloud", [False, True], ids=["local", "cloud"])
@pytest.mark.parametrize("local_value, cloud_value, expected", [
    pytest.param(2.5, Decimal("2.5"), Raised(ValueError, "运行态的 claim_count 须为整数"), id="a-fraction"),
    pytest.param(_ABSENT, _ABSENT, _typed(_expected_state(Status.RUNNING, {"a": Status.RUNNING}, claim_count=0)),
                 id="absent"),
    pytest.param(3, Decimal(3), _typed(_expected_state(Status.RUNNING, {"a": Status.RUNNING}, claim_count=3)), id="three"),
])
def test_both_run_stores_read_a_claim_count_that_is_absent_as_zero_and_an_integer_as_an_int(tmp_path: Path, ddb_run_store,
                                                                                            cloud, local_value, cloud_value,
                                                                                            expected):
    """未结束的 run 的认领计数：带小数的值两端都抛 ValueError，说明点名字段与规则；缺席读作 0，整数（云端读回是 Decimal）读作 int，
    其余字段照常读出。"""
    jobs = {"a": {"status": "running"}} if cloud else [{"scope_id": "a", "status": "running"}]
    value = cloud_value if cloud else local_value
    raw = {"run_id": "r", "status": "running", "jobs": jobs, **({} if value is _ABSENT else {"claim_count": value})}
    store = _stored(tmp_path, ddb_run_store, raw, cloud=cloud)
    assert _exit(store.load_run_state, "r") == expected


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


# 本机解码不了或不是对象的 run_state.json 内容，与按标识读它时 `_exit` 给出的出口（异常的确切类型与整句）
_UNDECODABLE_LOCAL_STATE = {
    "json": (b"{broken", Raised(ValueError, "运行态不是合法的 JSON")),
    "encoding": (b"\xff\xfe", Raised(ValueError, "运行态不是 UTF-8 编码的文本")),
    "not-an-object": (b"[]", _unreadable("运行态不是对象")),
    "json-null": (b"null", _unreadable("运行态不是对象")),
}


def _raise(error: Exception):
    """抛出给定的异常：让一个结果里带着的异常对象经 `_exit` 写成与抛出时同一种出口。"""
    raise error


@pytest.mark.parametrize("case", list(_UNDECODABLE_LOCAL_STATE))
def test_a_local_state_file_that_cannot_be_decoded_is_unreadable_with_the_same_error(tmp_path: Path, case):
    """本机 run_state.json 编码不对、JSON 损坏或不是对象（含 JSON 的 null：文件在而内容不是对象即读不出，只有文件不在才算不存在，与
    列举同一口径）：`load_run_state` 抛出产品语言的一句；`load_run_state_unless_finished` 不抛出，结果是读不出、没有状态，带的原异常
    与前者抛出的类型、整句相同。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore

    content, expected = _UNDECODABLE_LOCAL_STATE[case]
    (tmp_path / "r").mkdir()
    (tmp_path / "r" / "run_state.json").write_bytes(content)
    store = LocalRunStore(tmp_path)
    read = store.load_run_state_unless_finished("r")
    assert (read.status, read.state, read.unreadable, read.finished) == (None, None, True, False)
    assert _exit(_raise, read.error) == expected
    assert _exit(store.load_run_state, "r") == expected


def test_an_unfinished_run_whose_common_part_cannot_be_read_raises_the_common_part_error_on_both_reads(tmp_path: Path,
                                                                                                    ddb_run_store):
    """未结束的 run 公共部分读不出（本机 job 的 scope_id 不是字符串，云端写入序号不是整数）：两种读法都读不出，原异常同是公共部分的
    那一个（`serialize.full_run_state` 先过公共部分的解析），显示完整运行态的命令与处置对它得出同一个读不出。云端那一份其余部分按本格式
    解析得了（完整解析不读写入序号）；本机那一份完整解析同样读不出（scope_id 是必有的字符串字段），抛出的仍是公共部分先给的那一个。"""
    from gherkai_core.adapters.run_store.local import LocalRunStore

    (tmp_path / "r").mkdir()
    (tmp_path / "r" / "run_state.json").write_text(
        json.dumps({"run_id": "r", "status": "running", "jobs": [{"scope_id": 3, "status": "running"}]}), encoding="utf-8")
    ddb_run_store._table.put_item(Item={"run_id": "r", "item_type": "STATE", "status": "running",
                                        "jobs": {"a": {"status": "running"}}, "write_seq": "x"})
    for store, what in ((LocalRunStore(tmp_path), "job 清单缺失或形态不对"), (ddb_run_store, "写入序号不是整数")):
        assert _exit(store.load_run_state, "r") == _unreadable(what)
        read = store.load_run_state_unless_finished("r")
        error = read.error
        assert (read.status, read.state, Raised(type(error), str(error)), getattr(error, "what", None)) == (
            None, None, *_unreadable(what))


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
            assert (type(raised.value), str(raised.value), raised.value.what) == (
                CommonPartUnreadable, "job 清单缺失或形态不对", "job 清单缺失或形态不对")
        else:
            # 整句逐字比：只点名字段与所属的 job（本机条目的 scope_id 不是字符串时那个 job 没有可点的名字）；只比结尾照不出插在前面的
            # 类型名
            owner = "运行态的" if where == "run" else ("运行态里 job 条目的" if key == "scope_id" else "运行态里 job a 的")
            assert type(raised.value) is ValueError and str(raised.value) == f"{owner} {key} 须为字符串", (backend, raised.value)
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
    if status == "running" and key == "scope_id":
        expected = _unreadable("job 清单缺失或形态不对")  # 未结束的 run 的条目缺 scope_id 由公共部分先挡下
    else:
        # 完整解析的说明点名字段，缺席与为 null 各一句；不是 KeyError 的原文（这一句经 `status`、`explain` 到使用方终端）
        owner = "运行态" if where == "run" else "运行态里 job 条目"
        expected = Raised(ValueError, f"{owner}的 {key} {'缺失' if absent else '须为字符串'}")
    assert _exit(store.load_run_state, "r") == expected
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


@pytest.mark.parametrize("status, read_status", [("failed", Status.FAILED), ("running", Status.RUNNING)],
                         ids=["finished", "unfinished"])
def test_local_jobs_that_are_an_empty_list_read_as_no_jobs(tmp_path: Path, status, read_status):
    """本机运行态的 jobs 是空列表：合乎约定，照常读出整份运行态，没有 job，没有写下的可省字段读作 None、认领计数读作 0。"""
    store = _stored(tmp_path, None, {"run_id": "r", "status": status, "jobs": []}, cloud=False)
    assert _exit(store.load_run_state, "r") == _typed(_expected_state(read_status, {}))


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
        for change in (_set(status="cancelled"), lambda raw: raw.pop("status")):
            raw = _state("failed", {"a": {"status": "failed"}}, cloud=cloud)
            change(raw)
            assert _exit(run_state_from_raw, raw, cloud=cloud) == Raised(ValueError, "run 级状态缺失或不是认得的状态值"), raw


def test_mixed_scope_id_types_in_a_finished_local_state_are_unreadable():
    """本机 jobs 里 scope_id 有整数也有字符串（已结束的 run：公共部分不核 jobs）：完整解析读不出，不读出一份 scope_id 混着类型的运行态
    交给排序与组装（那里会以 TypeError 出现在终端上）。"""
    from gherkai_core.serialize import run_state_from_dict

    raw = {"run_id": "r", "status": "passed",
           "jobs": [{"scope_id": "a", "status": "passed"}, {"scope_id": 1, "status": "passed"}]}
    assert _exit(run_state_from_dict, raw) == Raised(ValueError, "运行态里 job 条目的 scope_id 须为字符串")


# 可省的七项字符串字段：run 级的起止时刻与说明，job 条目的会话标识、认领时刻、点名明细的标识与说明
_OPTIONAL_RUN_STRINGS = ("started_at", "ended_at", "message")
_OPTIONAL_JOB_STRINGS = ("session_id", "claimed_at", "result_id", "message")


@pytest.mark.parametrize("cloud", [False, True], ids=["local", "cloud"])
@pytest.mark.parametrize("written, read_back", [(_ABSENT, None), (None, None), ("", "")], ids=["absent", "null", "empty"])
def test_optional_string_fields_absent_or_null_read_as_none_and_empty_reads_back_as_itself_on_both_run_stores(
        tmp_path: Path, ddb_run_store, cloud, written, read_back):
    """可省的七项字符串字段全部缺席或全部为 null（本机写端把没有会话的 job 写成 null）：两端都读作 None；全部为空串：两端都原样读回
    空串，不当作缺席。其余字段照常读出，两端读出的整份运行态相同。"""
    run_fields = {} if written is _ABSENT else dict.fromkeys(_OPTIONAL_RUN_STRINGS, written)
    job = {"status": "running", **({} if written is _ABSENT else dict.fromkeys(_OPTIONAL_JOB_STRINGS, written))}
    jobs = {"a": job} if cloud else [{"scope_id": "a", **job}]
    store = _stored(tmp_path, ddb_run_store, {"run_id": "r", "status": "running", "jobs": jobs, **run_fields}, cloud=cloud)
    assert _exit(store.load_run_state, "r") == _typed(_expected_state(Status.RUNNING, {"a": Status.RUNNING}, text=read_back))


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
        assert _typed(raw()) == _typed(before)


# 终态写的三种参数错误与说明：不依赖运行态，在读运行态之前就核
_BAD_COMMITS = [
    ("empty", [], "终态写至少要给出一个 job"),
    ("scope-id-twice", [JobState("a", Status.PASSED), JobState("a", Status.FAILED)], "终态写里 job a 出现了不止一次"),
    ("not-terminal", [JobState("a", Status.RUNNING)], "终态写只记终态，job a 的状态是 running"),
]


@pytest.mark.parametrize("bad, message", [r[1:] for r in _BAD_COMMITS], ids=[r[0] for r in _BAD_COMMITS])
@pytest.mark.parametrize("cloud", [False, True], ids=["local", "cloud"])
def test_a_commit_with_bad_arguments_is_rejected_before_the_run_is_found_finished(tmp_path: Path, ddb_run_store, monkeypatch,
                                                                                 cloud, bad, message):
    """终态写不依赖运行态的参数校验先于读运行态（`run_status.check_commit_write`）：run 已结束（aborted）而没有 jobs 时，空的、同一个
    scope_id 出现两次的与不是终态的参数照样抛 ValueError（类型恰为它），说明点名错在哪里，不因 run 已结束而返回 ALREADY_ENDED；运行态
    一次也不读（本机不打开 run_state.json，云端不发任何请求），读取本身会失败时调用方收到的也是参数错误；记录不动。"""
    local, remote = _ended_with_a_damaged_rest(tmp_path, ddb_run_store, "without-jobs")
    store, raw = remote if cloud else local
    before = raw()
    requests = aws_requests(monkeypatch)
    with opened_files(tmp_path) as opens:
        got = _exit(store.commit_job_states, "r", bad, ended_at="t")
    assert (got, list(requests), opens) == (Raised(ValueError, message), [], [])
    assert _typed(raw()) == _typed(before)


def _unfinished_record(tmp_path: Path, ddb_run_store, backend: str, raw: dict) -> tuple:
    """把一份未结束的运行态按 backend 写进 run store，返回（run store, 读原始记录的函数：本机读文件字节，云端读整个 STATE 条目）。"""
    store = _stored(tmp_path, ddb_run_store, raw, cloud=backend == "cloud")
    if backend == "cloud":
        return store, lambda: _cloud_state(ddb_run_store)
    return store, lambda: (tmp_path / "r" / "run_state.json").read_bytes()


# 读记录的条件写入口：(编号, 后端, 调用)。云端执行中的写对不在 Map 里的 job c 条件不成立，据带回的条目判断 run 是否已结束
_WRITES_THAT_READ = {
    "local-end_run": ("local", lambda s: s.end_run("r", RUN_ENDINGS["settle-past-deadline"], ended_at="t")),
    "local-commit_job_states": ("local", lambda s: s.commit_job_states("r", [JobState("b", Status.PASSED)], ended_at="t")),
    "local-update_job_state": ("local", lambda s: s.update_job_state("r", JobState("b", Status.RUNNING))),
    "local-try_claim_job": ("local", lambda s: s.try_claim_job("r", "b", claimed_at="t2")),
    "local-project_state": ("local", lambda s: s.project_state("r", _projection_of_b())),
    "cloud-end_run": ("cloud", lambda s: s.end_run("r", RUN_ENDINGS["settle-past-deadline"], ended_at="t")),
    "cloud-commit_job_states": ("cloud", lambda s: s.commit_job_states("r", [JobState("b", Status.PASSED)], ended_at="t")),
    "cloud-update_job_state": ("cloud", lambda s: s.update_job_state("r", JobState("c", Status.RUNNING))),
}
# 未结束而公共部分读不出的两份记录与那一句：本机 job 的 scope_id 是整数，云端写入序号不是整数
_UNREADABLE_COMMON_PART = {
    "local": ({"run_id": "r", "status": "running",
               "jobs": [{"scope_id": 3, "status": "running"}, {"scope_id": "b", "status": "pending"}]},
              "job 清单缺失或形态不对"),
    "cloud": ({"run_id": "r", "status": "running", "write_seq": "x",
               "jobs": {"a": {"status": "running"}, "b": {"status": "pending"}}},
              "写入序号不是整数"),
}


@pytest.mark.parametrize("entry", list(_WRITES_THAT_READ))
def test_an_unfinished_run_whose_state_cannot_be_read_is_unreadable_on_every_conditional_write_that_reads_it(tmp_path: Path,
                                                                                                         ddb_run_store,
                                                                                                         entry):
    """run 未结束而公共部分读不出（本机 job 的 scope_id 是整数 3，云端写入序号是 "x"）：读记录的条件写入口（两个 adapter 的结束写与
    终态写、云端条件不成立的执行中的写，本机的每个写入口）照常按读不出抛 CommonPartUnreadable，整句与 `what` 都点名读不出的那一项
    （本机「job 清单缺失或形态不对」，云端「写入序号不是整数」），与 `load_run_state` 对同一条记录抛出的相同，处置与显示完整运行态的
    命令因而说同一句；不按已结束返回；记录不动。"""
    backend, write = _WRITES_THAT_READ[entry]
    record, what = _UNREADABLE_COMMON_PART[backend]
    store, raw = _unfinished_record(tmp_path, ddb_run_store, backend, record)
    before = raw()
    assert _exit(write, store) == _unreadable(what)
    assert _exit(store.load_run_state, "r") == _unreadable(what)
    assert _typed(raw()) == _typed(before)


@pytest.mark.parametrize("entry", [e for e in _WRITES_THAT_READ if e != "cloud-update_job_state"])
def test_an_unfinished_run_whose_rest_cannot_be_parsed_is_unreadable_on_every_conditional_write_that_reads_it(tmp_path: Path,
                                                                                                           ddb_run_store,
                                                                                                           entry):
    """run 未结束、公共部分读得出而其余部分按本格式解析不了（认领计数是 "many"）：读记录的条件写入口（本机的五个写入口，云端的结束写与
    终态写）都抛 ValueError（类型恰为它），说明是「运行态的 claim_count 须为整数」，与 `load_run_state` 对同一条记录抛出的相同；不按
    已结束返回；记录不动。"""
    backend, write = _WRITES_THAT_READ[entry]
    jobs = {"a": {"status": "running", "claimed_at": "t1"}, "b": {"status": "pending"}}
    store, raw = _unfinished_record(tmp_path, ddb_run_store, backend,
                                    _state("running", jobs, cloud=backend == "cloud", claim_count="many"))
    before = raw()
    assert _exit(write, store) == Raised(ValueError, "运行态的 claim_count 须为整数")
    assert _exit(store.load_run_state, "r") == Raised(ValueError, "运行态的 claim_count 须为整数")
    assert _typed(raw()) == _typed(before)


def _cloud_state(ddb_run_store) -> dict:
    """云端 run r 的整个 STATE 条目（强一致读）。"""
    return ddb_run_store._table.get_item(Key={"run_id": "r", "item_type": "STATE"}, ConsistentRead=True)["Item"]


def _projection_of_b():
    """一次把 b 投影为执行中的投影写的参数。"""
    from gherkai_core.model import JobState, RunState

    return RunState(run_id="r", status=Status.RUNNING, high_water_mark=1, jobs={"b": JobState("b", Status.RUNNING)})


@pytest.mark.parametrize("content", [b"null", b"[]"], ids=["json-null", "not-an-object"])
def test_a_local_state_file_that_is_not_an_object_is_unreadable_on_every_write(tmp_path: Path, content):
    """本机 run_state.json 在而内容不是对象（含 JSON 的 null）：各写入口按读不出抛出 CommonPartUnreadable（恰是这一类），整句是「运行态
    不是对象」，不当作运行态不存在（不抛 FileNotFoundError、不按写不成返回 False）；文件不动。只有文件不在才算不存在。"""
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
        assert _exit(write) == _unreadable("运行态不是对象")
    assert (tmp_path / "r" / "run_state.json").read_bytes() == content
