"""运行期限的算式（ADR 0054 决策二）：一次性余量 900 秒，加上各 job 的墙钟预算与每 job 尾段之和；尾段本机取 2G + 10、云端取 210。
建 run 时的各个时刻由创建时刻那一次读数算出（`run_times`），隧道边缘的到点时刻是期限加 300 秒。"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from gherkai_core.model import Job
from gherkai_core.run_deadline import overdue_at
from gherkai_core.serialize import instant_from_iso
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from gherkai_runtime import compose, deadline

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import Raised, outcome, typed  # noqa: E402


def _job(sid: str, timeout_s: float) -> Job:
    return Job(scope_id=sid, scope_name=sid, engine="novaact", scenarios=(), timeout_s=timeout_s)


def test_margins_and_per_job_tails():
    """一次性余量 900 秒；云端每 job 尾段是调度精度 60、Fargate 停止宽限上限 120 与事件链尾延迟 30 之和（210 秒）；本机 2G + 10。"""
    assert deadline.STARTUP_MARGIN_S == 900.0
    assert deadline.CLOUD_PER_JOB_TAIL_S == 210.0 == 60.0 + compose.FARGATE_STOP_TIMEOUT_MAX_S + 30.0
    assert deadline.local_per_job_tail_s(31.0) == 72.0
    assert deadline.local_per_job_tail_s(150.0) == 310.0


def test_deadline_sums_budgets_and_per_job_tails_without_concurrency_discount():
    created = "2026-11-15T08:00:00.123456+00:00"
    jobs = [_job("a", 300.0), _job("b", 1500.0), _job("c", 7200.0)]
    got = deadline.compute_deadline_at(created, jobs, per_job_tail_s=deadline.CLOUD_PER_JOB_TAIL_S)
    local = deadline.compute_deadline_at(created, jobs, per_job_tail_s=deadline.local_per_job_tail_s(150.0))
    # 云端合计 900 + (300 + 1500 + 7200) + 3 × 210 即 10530 秒，本机合计 900 + (300 + 1500 + 7200) + 3 × 310 即 10830 秒
    assert (got, local) == ("2026-11-15T10:55:30.123456+00:00", "2026-11-15T11:00:30.123456+00:00")


def test_deadline_is_written_in_the_same_form_as_created_at():
    """与 compose.now_iso 同一写法（带微秒与 +00:00 的 UTC 时刻），别的机器读到的是同一个时刻。"""
    created = compose.now_iso()
    got = deadline.compute_deadline_at(created, [_job("a", 300.0)], per_job_tail_s=210.0)
    # 创建时刻取自真实的钟，期望按这次读数拼出：同一时刻加 1410 秒、换算到 UTC 的 ISO 写法
    assert got == (datetime.fromisoformat(created) + timedelta(seconds=1410)).astimezone(timezone.utc).isoformat()
    # 别的时区写出的创建时刻也换算成 UTC
    assert deadline.compute_deadline_at("2026-11-15T16:00:00+08:00", [], per_job_tail_s=210.0) == "2026-11-15T08:15:00+00:00"


def test_record_instants_read_by_the_core_rules_round_trip_in_the_same_form():
    """组合根写下的时刻（创建时刻、算出的期限）经 core 的解析与写法往返不变：执行方比较的是同一个时刻，认领时刻写回记录时与
    `now_iso` 同一写法。"""
    from gherkai_core.model import RunMeta
    from gherkai_core.run_deadline import deadline_of
    from gherkai_core.serialize import instant_from_iso, instant_to_iso

    created = compose.now_iso()
    got = deadline.compute_deadline_at(created, [_job("a", 300.0)], per_job_tail_s=210.0)
    for written in (created, got):
        assert instant_to_iso(instant_from_iso(written)) == written
    meta = RunMeta(run_id="r", created_at=created, jobs=(_job("a", 300.0),), deadline_at=got,
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)
    # 创建时刻取自真实的钟，期望按这次读数拼出
    assert typed(deadline_of(meta)) == datetime.fromisoformat(created) + timedelta(seconds=1410)


def test_created_at_without_timezone_is_rejected():
    assert outcome(deadline.compute_deadline_at, "2026-11-15T08:00:00", [_job("a", 300.0)], per_job_tail_s=210.0) == Raised(
        ValueError, "时刻须带时区，现为 '2026-11-15T08:00:00'")


def test_run_times_derive_every_instant_from_the_one_creation_reading():
    """创建时刻只读一次：记录里的创建时刻是它的写法，期限由它按算式推出，隧道的到点时刻是期限加 300 秒。别的时区的读数同样换算成 UTC
    写进记录，`created` 原样保留（run 标识的时间前缀取它）。"""
    created = datetime(2026, 11, 20, 18, 0, 0, 250000, tzinfo=timezone(timedelta(hours=8)))
    jobs = [_job("a", 300.0), _job("b", 1500.0)]
    t = deadline.run_times(created, jobs, per_job_tail_s=deadline.CLOUD_PER_JOB_TAIL_S)
    # 期限是创建时刻之后 900 + (300 + 1500) + 2 × 210 秒，即 10:52:00.25（UTC）；隧道到点时刻再晚 300 秒
    assert (typed(t), t.created is created) == (typed(deadline.RunTimes(
        created=datetime(2026, 11, 20, 18, 0, 0, 250000, tzinfo=timezone(timedelta(hours=8))),
        created_at="2026-11-20T10:00:00.250000+00:00",
        deadline_at="2026-11-20T10:52:00.250000+00:00",
        tunnel_closes_at=datetime(2026, 11, 20, 10, 57, 0, 250000, tzinfo=timezone.utc))), True)
    # 同源：期限出自 compute_deadline_at 那一条算式，隧道到点时刻就是 core 处置条件里的时刻（overdue_at）。上面的字面量只钉住现在的
    # 值：两处各自改了常量、又各自改了自己的用例时，字面量照不出两处分开，这一句照得出
    assert typed((t.deadline_at, t.tunnel_closes_at)) == typed((
        deadline.compute_deadline_at(t.created_at, jobs, per_job_tail_s=deadline.CLOUD_PER_JOB_TAIL_S),
        overdue_at(instant_from_iso(t.deadline_at))))


def test_run_times_consume_a_one_shot_job_iterable_once():
    """jobs 可以是只能遍历一次的迭代器：期限只算一次。"""
    created = datetime(2026, 11, 20, 10, 0, 0, tzinfo=timezone.utc)
    t = deadline.run_times(created, iter([_job("a", 300.0)]), per_job_tail_s=deadline.local_per_job_tail_s(31.0))
    # 期限是创建时刻之后 900 + 300 + 72 秒
    assert typed(t) == typed(deadline.RunTimes(
        created=datetime(2026, 11, 20, 10, 0, 0, tzinfo=timezone.utc), created_at="2026-11-20T10:00:00+00:00",
        deadline_at="2026-11-20T10:21:12+00:00", tunnel_closes_at=datetime(2026, 11, 20, 10, 26, 12, tzinfo=timezone.utc)))


def test_run_times_reject_a_naive_creation_reading():
    assert outcome(deadline.run_times, datetime(2026, 11, 20, 10, 0, 0), [_job("a", 300.0)], per_job_tail_s=210.0) == Raised(
        ValueError, "时刻须带时区，现为 datetime.datetime(2026, 11, 20, 10, 0)")
