"""运行期限的规则（ADR 0054 决策二）：停止启动的提前量 60 秒、「已过」取严格晚于、job 截止时刻取认领时刻加预算与期限中较早的
一个（相等算预算），以及记录里的时刻与 core 里的墙钟类型（带时区的 datetime）之间的解析与写法。

纯函数直测，绿即够：结论只靠这里的比较与算术，不依赖时钟、进程或存储的真实行为。
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gherkai_core import run_deadline as rd
from gherkai_core.errors import DefinitionContractError
from gherkai_core.model import RunMeta
from gherkai_core.serialize import instant_from_iso, instant_to_iso, run_meta_from_dict, run_meta_to_dict
from gherkai_core.wire import WORKER_PROTOCOL_VERSION

# 整份出口的共用辅助在 cli/tests（与 _doc_rules.py 同样经 sys.path 复用）
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import Raised, outcome  # noqa: E402

UTC = timezone.utc
DEADLINE = datetime(2026, 11, 15, 10, 0, 0, tzinfo=UTC)
S = timedelta(seconds=1)


def test_stop_start_is_sixty_seconds_before_the_deadline():
    assert rd.STOP_START_LEAD_S == 60.0
    assert rd.stop_start_at(DEADLINE) == datetime(2026, 11, 15, 9, 59, 0, tzinfo=UTC)


@pytest.mark.parametrize("now, past", [
    (DEADLINE - 61 * S, False),
    (DEADLINE - 60 * S, False),  # 恰在停止启动的时刻：还没有「已过」
    (DEADLINE - 60 * S + timedelta(microseconds=1), True),
    (DEADLINE + 3600 * S, True),
])
def test_past_stop_start_is_strictly_after_the_stop_start_time(now, past):
    assert rd.past_stop_start(now, DEADLINE) is past


@pytest.mark.parametrize("now, past", [
    (DEADLINE - S, False),
    (DEADLINE, False),
    (DEADLINE + timedelta(microseconds=1), True),
])
def test_past_deadline_is_strictly_after_the_deadline(now, past):
    assert rd.past_deadline(now, DEADLINE) is past


def test_overdue_at_is_three_hundred_seconds_after_the_deadline():
    """期限加 300 秒：处置条件与隧道边缘的到点拒绝共用这一个时刻（ADR 0054 决策六、ADR 0051 决策 13）。"""
    assert rd.OVERDUE_MARGIN_S == 300.0
    assert rd.overdue_at(DEADLINE) == datetime(2026, 11, 15, 10, 5, 0, tzinfo=UTC)


def test_overdue_at_keeps_the_instant_and_sub_seconds_across_time_zones():
    east8 = timezone(timedelta(hours=8))
    got = rd.overdue_at(datetime(2026, 11, 15, 18, 0, 0, 500000, tzinfo=east8))
    assert got == datetime(2026, 11, 15, 10, 5, 0, 500000, tzinfo=UTC) and got.tzinfo is not None


@pytest.mark.parametrize("now, past", [
    (DEADLINE + 299 * S, False),
    (datetime(2026, 11, 15, 10, 5, 0, tzinfo=UTC), False),  # 恰在期限加 300 秒：还没有「已过」
    (datetime(2026, 11, 15, 10, 5, 0, 1, tzinfo=UTC), True),
    (datetime(2026, 11, 15, 18, 5, 0, 1, tzinfo=timezone(timedelta(hours=8))), True),  # 同一个时刻换个时区写
    (DEADLINE + 3600 * S, True),
])
def test_past_overdue_is_strictly_after_three_hundred_seconds_past_the_deadline(now, past):
    """处置条件里的「已过期限加 300 秒」（ADR 0054 决策六）：严格晚于期限加 300 秒才算已过。期望值按 10:00:00 的期限手写。"""
    assert rd.past_overdue(now, DEADLINE) is past


# 不带时区的时刻与带时区的期限相比时 Python 自己抛出的那一句
_NAIVE_COMPARED = Raised(TypeError, "can't compare offset-naive and offset-aware datetimes")


def test_past_overdue_rejects_a_naive_wall_clock():
    assert outcome(rd.past_overdue, datetime(2026, 11, 15, 11, 0, 0), DEADLINE) == _NAIVE_COMPARED


def test_comparisons_hold_across_time_zones():
    """同一个时刻换个时区写，结论不变：比较的是时刻，不是字面。"""
    east8 = timezone(timedelta(hours=8))
    assert rd.past_stop_start(datetime(2026, 11, 15, 17, 59, 30, tzinfo=east8), DEADLINE) is True
    assert rd.past_deadline(datetime(2026, 11, 15, 17, 59, 30, tzinfo=east8), DEADLINE) is False


def test_naive_wall_clock_is_rejected_rather_than_compared():
    """不带时区的时刻不能与期限比较：Python 抛 TypeError，误注入的时钟不会悄悄得出结论。"""
    assert outcome(rd.past_stop_start, datetime(2026, 11, 15, 9, 59, 30), DEADLINE) == _NAIVE_COMPARED


def test_job_cutoff_is_the_budget_when_it_ends_before_the_deadline():
    claimed = DEADLINE - 1000 * S
    assert rd.job_cutoff(claimed, 300.0, DEADLINE) == rd.JobCutoff(at=claimed + 300 * S, by="budget")


def test_job_cutoff_is_capped_by_the_deadline():
    claimed = DEADLINE - 100 * S
    assert rd.job_cutoff(claimed, 300.0, DEADLINE) == rd.JobCutoff(at=DEADLINE, by="deadline")


def test_job_cutoff_equal_to_the_deadline_counts_as_the_budget():
    """认领时刻加预算恰等于期限：算 job 自己的预算到点，超时说明仍是预算那一句。"""
    claimed = DEADLINE - 300 * S
    assert rd.job_cutoff(claimed, 300.0, DEADLINE) == rd.JobCutoff(at=DEADLINE, by="budget")


def test_job_cutoff_keeps_sub_second_budgets():
    claimed = DEADLINE - 10 * S
    got = rd.job_cutoff(claimed, 2.5, DEADLINE)
    assert got == rd.JobCutoff(at=claimed + timedelta(seconds=2.5), by="budget")


def _meta(deadline_at: str) -> RunMeta:
    return RunMeta(run_id="r", created_at="2026-11-15T08:00:00+00:00", jobs=(), deadline_at=deadline_at,
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)


def test_deadline_of_reads_the_definition_into_an_aware_datetime():
    got = rd.deadline_of(_meta("2026-11-15T18:00:00+08:00"))
    assert got == DEADLINE and got.tzinfo is not None


# 本身解析得出、而离 datetime 可表示范围的两端不到两天的期限：加 300 秒越界、换算到 UTC 越界（上下两端）、减去停止启动的提前量
# 越界，以及只在换算到本机时区来显示时才越界的两个（上端换算到 UTC 以东、下端换算到 UTC 以西）
_OUT_OF_RANGE_DEADLINES = ["9999-12-31T23:59:00+00:00", "9999-12-31T20:00:00-10:00", "0001-01-01T00:00:00+05:00",
                           "0001-01-01T00:00:30+00:00", "9999-12-31T23:50:00+00:00", "0001-01-01T06:00:00+00:00"]


@pytest.mark.parametrize("bad, rejected", [
    ("2026-11-15T10:00:00", "时刻须带时区，现为 '2026-11-15T10:00:00'"),
    # 不是 ISO 时刻的两个：Python 解析 ISO 时刻时自己抛出的那一句
    ("不是时刻", "Invalid isoformat string: '不是时刻'"),
    ("", "Invalid isoformat string: ''"),
    *((bad, f"期限越出可表示的范围，现为 {bad!r}") for bad in _OUT_OF_RANGE_DEADLINES),
])
def test_deadline_of_and_the_definition_reader_reject_the_same_values(bad, rejected):
    """执行方取期限与读 definition 时的校验共用一处解析（`deadline_from_iso`）：读端拒绝的值，deadline_of 同样拒绝，含由它推出的时刻
    越出可表示范围的值。"""
    assert outcome(rd.deadline_of, _meta(bad)) == Raised(ValueError, rejected)
    d = run_meta_to_dict(_meta("2026-11-15T10:00:00+00:00"))
    d["deadline_at"] = bad
    assert outcome(run_meta_from_dict, d) == Raised(
        DefinitionContractError, f"definition 里 run_meta 的 deadline_at 须为带时区的 ISO 时刻，且在可表示的时刻范围之内（现为 {bad!r}）")


@pytest.mark.parametrize("bad", _OUT_OF_RANGE_DEADLINES)
def test_deadline_from_iso_rejects_a_deadline_whose_derived_times_are_out_of_range(bad):
    """期限本身是带时区的合法时刻、`instant_from_iso` 读得出，而换算到 UTC 或本机时区、减去停止启动的提前量或加 300 秒时会抛
    OverflowError：`deadline_from_iso` 以 ValueError 拒绝它，用到期限的各处按「不是合法时刻」处理，不在推算或显示时抛出。"""
    instant_from_iso(bad)  # 单看时刻本身读得出
    assert outcome(rd.deadline_from_iso, bad) == Raised(ValueError, f"期限越出可表示的范围，现为 {bad!r}")


def test_deadline_from_iso_keeps_two_days_from_both_ends_of_the_representable_range():
    """合法的期限离可表示范围的两端各留两天：恰在界上的照常读出，越过一微秒的被拒。留出的这段盖住时区偏移（至多一天）与由期限推出的
    几个时刻，所以界上的期限推算、换算到 UTC 以东与以西各 14 小时的时区都不越界。"""
    last, first = "9999-12-29T23:59:59.999999+00:00", "0001-01-03T00:00:00+00:00"
    for edge in (last, first):
        deadline = rd.deadline_from_iso(edge)
        assert deadline == instant_from_iso(edge)
        rd.overdue_at(deadline), rd.stop_start_at(deadline)
        for hours in (14, -14):
            rd.overdue_at(deadline).astimezone(timezone(timedelta(hours=hours)))
            rd.stop_start_at(deadline).astimezone(timezone(timedelta(hours=hours)))
    for beyond in ("9999-12-30T00:00:00+00:00", "0001-01-02T23:59:59.999999+00:00"):
        assert outcome(rd.deadline_from_iso, beyond) == Raised(ValueError, f"期限越出可表示的范围，现为 {beyond!r}")


def test_instant_parse_and_write_round_trip_in_utc():
    east8 = timezone(timedelta(hours=8))
    t = datetime(2026, 11, 15, 18, 0, 0, 123456, tzinfo=east8)
    written = instant_to_iso(t)
    assert written == "2026-11-15T10:00:00.123456+00:00"
    assert instant_from_iso(written) == t
    assert instant_to_iso(instant_from_iso(written)) == written


@pytest.mark.parametrize("bad, rejected", [
    (None, "时刻须为 ISO 字符串，现为 None"),
    (1731664800, "时刻须为 ISO 字符串，现为 1731664800"),
    ("2026-11-15T10:00:00", "时刻须带时区，现为 '2026-11-15T10:00:00'"),
    ("x", "Invalid isoformat string: 'x'"),  # Python 解析 ISO 时刻时自己抛出的那一句
])
def test_instant_from_iso_rejects_values_that_are_not_aware_iso_strings(bad, rejected):
    assert outcome(instant_from_iso, bad) == Raised(ValueError, rejected)


def test_instant_to_iso_rejects_naive_datetimes():
    assert outcome(instant_to_iso, datetime(2026, 11, 15, 10, 0, 0)) == Raised(
        ValueError, "时刻须带时区，现为 datetime.datetime(2026, 11, 15, 10, 0)")


def test_system_wall_clock_is_aware_utc():
    now = rd.system_wall_clock()
    assert now.utcoffset() == timedelta(0)
    assert abs((now - datetime.now(UTC)).total_seconds()) < 5
