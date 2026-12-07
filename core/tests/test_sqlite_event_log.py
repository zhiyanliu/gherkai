"""SqliteEventLog 测试（ADR 0034）：持久事件通道往返 + 与 project 联通。

存原始 JSON 行→读回解析成 Event、退出记录独立键空间、max_seq 续号；records() 喂 project() 得正确 RunState。两张表经三个写入口
写下之后读回整份、与字面量比对，两个读方不理会多出的可为空的列（ADR 0037 决策 7「加号的纪律」与「机械护栏（暂不做）」的前提）。
纯逻辑 + 本地 SQLite（无 AWS、无 mock 外真实行为）→ 绿即够。库文件路径的长度上限（`DB_PATH_MAX_BYTES`）是解释器自带的 SQLite
的真实行为，用真实的长路径打开一次守住前提（ADR 0030 决定四「报告目录的路径长度」条）。
"""
from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

from gherkai_core.adapters.event_log import SqliteEventLog
from gherkai_core.adapters.event_log.sqlite import DB_PATH_MAX_BYTES
from gherkai_core.model import Job, JobState, RunMeta, RunState, Scenario, ScenarioDone, ScopeDone, ScopeStarted, Status, Step
from gherkai_core.project import EventRecord, TaskExited, project
from gherkai_core.wire import WORKER_PROTOCOL_VERSION

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import FileOp, Raised, file_ops, outcome, tree, typed  # noqa: E402


def _log(tmp_path) -> SqliteEventLog:
    return SqliteEventLog(tmp_path / "events.db")


# 期望里的记录与事件：各字段按关键字写全，没有给出的一项是空值（超时标志为 False）

def _event(scope_id: str, seq: int, event, emit_ts: float) -> EventRecord:
    return EventRecord(scope_id=scope_id, kind="event", seq=seq, event=event, emit_ts=emit_ts, exited=None, reason=None)


def _exit(scope_id: str, exit_code: int | None, *, timed_out: bool = False, reason: str | None = None, exited_at=None,
          truncation: str | None = None) -> EventRecord:
    return EventRecord(scope_id=scope_id, kind="exit", seq=None, event=None, emit_ts=None, reason=None,
                       exited=TaskExited(scope_id=scope_id, exit_code=exit_code, timed_out=timed_out, reason=reason,
                                         exited_at=exited_at, truncation=truncation))


def _started(scope_id: str, session_id: str | None = None) -> ScopeStarted:
    return ScopeStarted(scope_id=scope_id, session_id=session_id, type="scope_started")


def _done(scope_id: str) -> ScopeDone:
    return ScopeDone(scope_id=scope_id, session_id=None, report_refs=(), status=None, error_type=None, message=None, type="scope_done")


# 期望里的记录经被测的同一组构造函数，构造时改写了某一项对两侧同样起作用：各用例要守的那几项另从读回的记录里取出，与字面量相比

def _positions(records) -> list[tuple]:
    """读回的各条记录的 (scope_id, kind, seq)，按先后；退出记录的 seq 为 None。"""
    return [(r.scope_id, r.kind, r.seq) for r in records]


def test_append_and_read_back_events(tmp_path):
    log = _log(tmp_path)
    log.append_event("a", 1, '{"type":"scope_started","scopeId":"a","sessionId":"s1"}', 100.0)
    log.append_event("a", 2, '{"type":"scope_done","scopeId":"a"}', 101.0)
    recs = log.records()
    assert typed((recs, [(r.seq, r.emit_ts, r.event.type, r.event.session_id) for r in recs])) == typed((
        [_event("a", 1, _started("a", "s1"), 100.0), _event("a", 2, _done("a"), 101.0)],
        [(1, 100.0, "scope_started", "s1"), (2, 101.0, "scope_done", None)]))


_LINE_1 = '{"type":"scope_started","scopeId":"a","sessionId":"s1"}'
_LINE_2 = '{"type":"scope_done","scopeId":"a"}'
_CUT = "worker 异常：事件行不是 JSON"


def _write_each_kind(log: SqliteEventLog) -> None:
    """经事件库的三个写入口各写一次：两条事件、带全部退出信息的一条退出记录、只带截断的一条、只带退出码的一条，以及推进步骤起 worker
    失败时补写的那种退出码未知、带原因与退出时刻的一条。"""
    from datetime import datetime, timedelta, timezone

    log.append_event("a", 1, _LINE_1, 100.0)
    log.append_event("a", 2, _LINE_2, 101.5)
    log.record_exit("a", 3, timed_out=True, reason="起 worker 失败：x",
                    exited_at=datetime(2026, 7, 19, 8, 0, 1, tzinfo=timezone(timedelta(hours=8))))
    log.record_truncation("b", _CUT)
    log.record_exit("c", 0)
    log.record_exit("d", None, reason="起 worker 失败：boom", exited_at=datetime(2026, 7, 19, 0, 0, 2, tzinfo=timezone.utc))


def test_the_event_library_reads_back_whole_as_written(tmp_path):
    """本机事件库经三个写入口写下之后读回整份（ADR 0037 决策 7「机械护栏（暂不做）」的前提；表结构归 run 记录格式版本管）：库里恰是
    两张表，各表的列名与每一行的每一列，与逐项写出的字面量相等。"""
    import contextlib
    import sqlite3

    _write_each_kind(_log(tmp_path))
    with contextlib.closing(sqlite3.connect(tmp_path / "events.db")) as conn:
        tables = [name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
        whole = {}
        for table in tables:
            cursor = conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2")  # 按前两列排序，行的次序不随写入的先后变
            whole[table] = ([column[0] for column in cursor.description], cursor.fetchall())
    assert typed(whole) == typed({
        "events": (["scope_id", "seq", "line", "emit_ts"], [("a", 1, _LINE_1, 100.0), ("a", 2, _LINE_2, 101.5)]),
        "exits": (["scope_id", "exit_code", "timed_out", "reason", "exited_at", "truncation"], [
            ("a", 3, 1, "起 worker 失败：x", "2026-07-19T00:00:01+00:00", None),
            ("b", None, 0, None, None, _CUT),
            ("c", 0, 0, None, None, None),
            ("d", None, 0, "起 worker 失败：boom", "2026-07-19T00:00:02+00:00", None)]),
    })


def test_nullable_columns_the_readers_do_not_know_leave_the_records_unchanged(tmp_path):
    """本机事件库的两个读方（写方自己的读回与 explain 用的只读读方）不理会表里多出的列（ADR 0037 决策 7「加号的纪律」：加可为空的列
    不用加号）：两张表各加一个可为空的列、并给已有的行填上值之后，读出的记录与加列之前相同。"""
    import contextlib
    import sqlite3
    from datetime import datetime, timezone

    from gherkai_core.adapters.event_log.sqlite import SqliteEventReader

    log = _log(tmp_path)
    _write_each_kind(log)
    written = [
        _event("a", 1, _started("a", "s1"), 100.0), _event("a", 2, _done("a"), 101.5),
        _exit("a", 3, timed_out=True, reason="起 worker 失败：x", exited_at=datetime(2026, 7, 19, 0, 0, 1, tzinfo=timezone.utc)),
        _exit("b", None, truncation=_CUT), _exit("c", 0),
        _exit("d", None, reason="起 worker 失败：boom", exited_at=datetime(2026, 7, 19, 0, 0, 2, tzinfo=timezone.utc)),
    ]
    before = (log.records(), SqliteEventReader(tmp_path / "events.db").records())
    kinds = ["event", "event", "exit", "exit", "exit", "exit"]
    assert typed((before, [r.kind for r in before[0]])) == typed(((written, written), kinds)), "前提：两个读方都读出两条事件与四条退出记录"
    with contextlib.closing(sqlite3.connect(tmp_path / "events.db")) as conn, conn:
        conn.execute("ALTER TABLE events ADD COLUMN written_by_a_later_release TEXT")
        conn.execute("ALTER TABLE exits ADD COLUMN future_count INTEGER")
        conn.execute("UPDATE events SET written_by_a_later_release = 'x'")
        conn.execute("UPDATE exits SET future_count = 7")
    assert typed((log.records(), SqliteEventReader(tmp_path / "events.db").records())) == typed((written, written))


def test_exit_record_independent_keyspace(tmp_path):
    """退出记录走独立键空间（机制一）：不占 events 的 seq，records() 里 kind='exit'。"""
    log = _log(tmp_path)
    log.append_event("a", 1, '{"type":"scope_started","scopeId":"a"}', 1.0)
    log.record_exit("a", 0)
    recs = log.records()
    assert typed((recs, _positions(recs), recs[1].exited.exit_code)) == typed((
        [_event("a", 1, _started("a"), 1.0), _exit("a", 0)], [("a", "event", 1), ("a", "exit", None)], 0))
    # events 段的 max_seq 不受 exit 影响
    assert log.max_seq("a") == 1


def test_exit_code_none_stored(tmp_path):
    """exit_code=None（退出码未知：启动失败补偿、wait 取不到退出码等）可存、读回仍是 None——投影侧判 ERROR、不是宽限态（ADR 0034 机制二「退出码缺失」条）。"""
    log = _log(tmp_path)
    log.record_exit("a", None)
    recs = log.records()
    assert typed((recs, recs[0].exited.exit_code)) == typed(([_exit("a", None)], None))


def test_append_idempotent_same_seq(tmp_path):
    """同 (scope,seq) 重写幂等（重放/重试无副作用，镜像 DDB PutItem 幂等）：不重复，后写覆盖。"""
    log = _log(tmp_path)
    log.append_event("a", 1, '{"type":"scope_started","scopeId":"a"}', 1.0)
    log.append_event("a", 1, '{"type":"scope_started","scopeId":"a"}', 2.0)  # 重写
    recs = log.records()
    assert typed((recs, [r.emit_ts for r in recs])) == typed(([_event("a", 1, _started("a"), 2.0)], [2.0]))


def test_max_seq_empty_is_zero(tmp_path):
    assert _log(tmp_path).max_seq("nope") == 0


def test_records_feed_project_to_terminal(tmp_path):
    """端到端：SQLite records() → project() 推出正确终态（两件都要齐 → passed）。"""
    log = _log(tmp_path)
    log.append_event("a", 1, '{"type":"scope_started","scopeId":"a","sessionId":"s"}', 1.0)
    log.append_event("a", 2, '{"type":"scenario_done","scenarioId":"a:1","status":"passed"}', 2.0)
    log.append_event("a", 3, '{"type":"scope_done","scopeId":"a"}', 3.0)
    log.record_exit("a", 0)

    meta = RunMeta(run_id="r", created_at="t", jobs=(
        Job(scope_id="a", scope_name="a", engine="novaact",
            scenarios=(Scenario(id="a:1", name="s", steps=(Step(0, "Given", "x"),)),), timeout_s=300.0),
    ), deadline_at="2026-01-01T01:00:00+00:00", worker_protocol_version=WORKER_PROTOCOL_VERSION)
    state = project(meta, log.records())
    assert typed((state, (state.jobs["a"].status, state.jobs["a"].session_id, state.high_water_mark))) == typed((RunState(
        run_id="r", status=Status.PASSED,
        jobs={"a": JobState(scope_id="a", status=Status.PASSED, session_id="s", claimed_at=None, result_id=None, message=None)},
        started_at=None, ended_at=None, high_water_mark=3, message=None, claim_count=0), (Status.PASSED, "s", 3)))


def test_record_exit_reason_roundtrip(tmp_path):
    """reason（平台侧归因串，port 对称 DDB）随退出记录落库、records() 读回；不传则 None。"""
    log = _log(tmp_path)
    log.record_exit("a", 255, reason="TaskFailedToStart: CannotPullContainerError")
    log.record_exit("b", 0)
    recs = log.records()
    assert typed((recs, [(r.exited.exit_code, r.exited.reason) for r in recs])) == typed((
        [_exit("a", 255, reason="TaskFailedToStart: CannotPullContainerError"), _exit("b", 0)],
        [(255, "TaskFailedToStart: CannotPullContainerError"), (0, None)]))


def test_record_exit_exited_at_roundtrip(tmp_path):
    """退出时刻（带时区）随退出记录落库、读回为同一时刻；记录里写成 UTC 的 ISO 串（serialize.instant_to_iso）。不传则 None。"""
    import contextlib
    import sqlite3
    from datetime import datetime, timedelta, timezone

    log = _log(tmp_path)
    at = datetime(2026, 7, 19, 8, 0, 1, 250000, tzinfo=timezone(timedelta(hours=8)))
    log.record_exit("a", 3, exited_at=at)
    log.record_exit("b", 0)
    got = log.records()
    utc = datetime(2026, 7, 19, 0, 0, 1, 250000, tzinfo=timezone.utc)
    # 时刻的相等不比时区：读回的那一个另核为 UTC
    assert typed((got, [r.exited.exited_at for r in got], got[0].exited.exited_at.utcoffset())) == typed((
        [_exit("a", 3, exited_at=utc), _exit("b", 0)], [utc, None], timedelta(0)))
    with contextlib.closing(sqlite3.connect(tmp_path / "events.db")) as conn:
        stored = conn.execute("SELECT * FROM exits ORDER BY scope_id").fetchall()
    assert typed(stored) == typed([("a", 3, 0, None, "2026-07-19T00:00:01.250000+00:00", None), ("b", 0, 0, None, None, None)])


def test_record_exit_overwrites_the_same_scope(tmp_path):
    """退出信息一组按 scope 覆盖同键：同一个 scope 后写的退出信息整组替换先写的一组（含超时标志与退出时刻），别的 scope 不受影响。"""
    from datetime import datetime, timezone

    log = _log(tmp_path)
    at = datetime(2026, 7, 19, tzinfo=timezone.utc)
    log.record_exit("a", None, timed_out=True)
    log.record_exit("b", 1)
    log.record_exit("a", 0, exited_at=at)
    recs = log.records()
    assert typed((recs, [(r.scope_id, r.exited.exit_code, r.exited.timed_out, r.exited.exited_at) for r in recs])) == typed((
        [_exit("a", 0, exited_at=at), _exit("b", 1)], [("a", 0, False, at), ("b", 1, False, None)]))


# 读两张表的那两条 SELECT（不含查表在不在的那一条），按执行的先后
_TWO_SELECTS = ["SELECT scope_id, seq, line, emit_ts FROM events ORDER BY scope_id, seq",
                "SELECT scope_id, exit_code, timed_out, reason, exited_at, truncation FROM exits"]


def test_records_reads_events_and_exits_from_one_snapshot(tmp_path, monkeypatch):
    """records() 的两表在同一读事务内读取：两条 SELECT 之间另一连接按真实次序先提交末尾事件、再提交退出记录，结果里两者要么都在、
    要么都不在。

    分两次各取快照时会读到退出记录、却漏掉在它之前提交的 scope_done，投影把「退出码 0、无 scope_done」判成 ERROR。插入点由包住
    reader 连接的一层给出：第二条 SELECT 执行之前提交，与两表谁先读、读出的行何时解析无关。读事务的快照在第一条 SELECT 时已经固定，
    两次提交都在它之后，所以单一快照读出的恰是之前的两条事件、没有退出记录（读出的整份比对）。写端的两次提交确实落了库：之后再读，
    两者都在。"""
    import contextlib

    path = tmp_path / "events.db"
    reader = SqliteEventLog(path)
    writer = SqliteEventLog(path)
    reader.append_event("a", 1, '{"type":"scope_started","scopeId":"a"}', 1.0)
    reader.append_event("a", 2, '{"type":"scenario_done","scenarioId":"a:1","status":"passed"}', 2.0)

    real_connect = reader._connect
    selects: list[str] = []

    class _Interleaving:
        """reader 的连接：第二条 SELECT 执行之前，写端先提交 scope_done、再提交退出记录。"""

        def __init__(self, conn) -> None:
            self._conn = conn

        def execute(self, sql, *params):
            if sql.lstrip().upper().startswith("SELECT") and "sqlite_master" not in sql:  # 只数读两张表的那两条
                selects.append(sql)
                if len(selects) == 2:
                    writer.append_event("a", 3, '{"type":"scope_done","scopeId":"a"}', 3.0)
                    writer.record_exit("a", 0)
            return self._conn.execute(sql, *params)

    @contextlib.contextmanager
    def interleaving_connect():
        with real_connect() as conn:
            yield _Interleaving(conn)

    monkeypatch.setattr(reader, "_connect", interleaving_connect)
    recs = reader.records()
    assert selects == _TWO_SELECTS, "records() 没有分两条 SELECT 读两表，插入点不在两次读取之间"
    later = writer.records()
    first_two = [_event("a", 1, _started("a"), 1.0),
                 _event("a", 2, ScenarioDone(scenario_id="a:1", status=Status.PASSED, report_refs=(), type="scenario_done"), 2.0)]
    assert typed((recs, _positions(recs), later, _positions(later))) == typed((
        first_two, [("a", "event", 1), ("a", "event", 2)],
        [*first_two, _event("a", 3, _done("a"), 3.0), _exit("a", 0)],
        [("a", "event", 1), ("a", "event", 2), ("a", "event", 3), ("a", "exit", None)]))


def test_every_call_closes_its_connection(tmp_path):
    """每次调用的短连接都显式关闭：`with sqlite3.connect(...)` 只管事务，不关闭的连接被回收时逐个发 ResourceWarning。"""
    import gc
    import warnings

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        log = _log(tmp_path)
        log.append_event("a", 1, '{"type":"scope_started","scopeId":"a"}', 1.0)
        log.record_exit("a", 0)
        log.records()
        log.max_seq("a")
        gc.collect()
    assert [w for w in caught if issubclass(w.category, ResourceWarning)] == []


def _path_of_exactly(base, total: int, *, filename: str = "events.db"):
    """base 之下一条按文件系统编码恰好 total 字节的库文件路径（base 先解析成真实路径：SQLite 按解析之后的真实路径计长度）。中间
    各层名字不超过 200 字节，最后一层是 filename。"""
    base = base.resolve()
    fixed = len(os.fsencode(str(base / filename)))
    room = total - fixed  # 中间各层连同各自前面的「/」共占的字节数
    assert room >= 2, "前提：临时目录的路径比上限短"
    parts = []
    while room > 0:
        take = min(201, room)  # 一层：「/」加至多 200 字节的名字
        if room - take == 1:   # 不留下只够一个「/」的零头
            take -= 1
        parts.append("d" * (take - 1))
        room -= take
    path = base.joinpath(*parts, filename)
    assert len(os.fsencode(str(path))) == total
    return path


def test_a_database_path_of_exactly_the_limit_opens_with_this_interpreters_sqlite(tmp_path):
    """前提守护：当前解释器链接的 SQLite 打开恰好 `DB_PATH_MAX_BYTES` 字节的库文件路径成功（WAL 模式，写入与读回各一次）。报告目录
    的长度上限由这个数推出；所用的 SQLite 上限更小时这条失败，470 字节之内的报告目录上也可能打不开事件库（ADR 0030 决定四「报告
    目录的路径长度」条）。"""
    import contextlib
    import sqlite3

    path = _path_of_exactly(tmp_path, DB_PATH_MAX_BYTES)
    log = SqliteEventLog(path)
    log.append_event("a", 1, '{"type":"scope_started","scopeId":"a"}', 1.0)
    log.record_exit("a", 0)
    recs = log.records()
    assert typed((recs, _positions(recs))) == typed((
        [_event("a", 1, _started("a"), 1.0), _exit("a", 0)], [("a", "event", 1), ("a", "exit", None)]))
    with contextlib.closing(sqlite3.connect(str(path))) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)


# ---------- 退出记录的两组与读端截断（ADR 0034 机制二「事件流截断」小节）----------

_CUT = "worker 异常：事件行不是 JSON"


def _truncated(scope_id: str, seq: int | None) -> EventRecord:
    """期望里的一条截断记录（原因是 `_CUT`），各字段按关键字写全。"""
    return EventRecord(scope_id=scope_id, kind="truncated", seq=seq, event=None, emit_ts=None, exited=None, reason=_CUT)


def test_a_new_database_has_an_empty_truncation_item(tmp_path):
    """新建的库里退出记录的「事件流截断」一项为空：只写退出信息的记录读回 truncation 为 None，表里这一列为 NULL。"""
    import contextlib
    import sqlite3

    log = _log(tmp_path)
    log.record_exit("a", 0)
    recs = log.records()
    assert typed((recs, recs[0].exited.truncation)) == typed(([_exit("a", 0)], None))
    with contextlib.closing(sqlite3.connect(tmp_path / "events.db")) as conn:
        assert typed(conn.execute("SELECT * FROM exits").fetchall()) == typed([("a", 0, 0, None, None, None)])


def test_the_two_groups_of_an_exit_record_keep_each_other_in_either_order(tmp_path):
    """退出信息与「事件流截断」一项两组各写一次、可以先后到达，后到的一组补到已有的记录上、不改写另一组（前台的记录器：停止返回时先写
    退出信息、排空期间才读到截断，或截断在先）。先写未知码、之后补成真码时，截断写在补码之前、之间或之后都保留。只写了截断一项的记录
    读回退出码未知、不带超时标志。"""
    log = _log(tmp_path)
    log.record_exit("exit-first", 0)
    log.record_truncation("exit-first", _CUT)
    log.record_truncation("cut-first", _CUT)
    log.record_exit("cut-first", 0)
    log.record_exit("cut-between", None)
    log.record_truncation("cut-between", _CUT)
    log.record_exit("cut-between", -9)
    log.record_truncation("cut-before-unknown", _CUT)
    log.record_exit("cut-before-unknown", None)
    log.record_exit("cut-before-unknown", -9)
    log.record_exit("cut-after-real", None)
    log.record_exit("cut-after-real", -9)
    log.record_truncation("cut-after-real", _CUT)
    log.record_truncation("cut-only", _CUT)
    # 读回退出记录的先后没有约定（exits 表的读取不排序），按 scope_id 排好再整份比
    recs = sorted(log.records(), key=lambda r: r.scope_id)
    assert typed((recs, [(r.scope_id, r.exited.exit_code, r.exited.timed_out, r.exited.reason, r.exited.exited_at, r.exited.truncation)
                         for r in recs])) == typed((
        [_exit("cut-after-real", -9, truncation=_CUT), _exit("cut-before-unknown", -9, truncation=_CUT),
         _exit("cut-between", -9, truncation=_CUT), _exit("cut-first", 0, truncation=_CUT), _exit("cut-only", None, truncation=_CUT),
         _exit("exit-first", 0, truncation=_CUT)],
        [("cut-after-real", -9, False, None, None, _CUT), ("cut-before-unknown", -9, False, None, None, _CUT),
         ("cut-between", -9, False, None, None, _CUT), ("cut-first", 0, False, None, None, _CUT),
         ("cut-only", None, False, None, None, _CUT), ("exit-first", 0, False, None, None, _CUT)]))


def test_the_background_writes_both_groups_in_one_statement(tmp_path, monkeypatch):
    """带「事件流截断」一项的 record_exit 一次写全：退出码未知、超时标志、决定停止的那一刻与截断一项在同一条语句里写下，推进循环读不到
    只有其中一组的记录（分两次写时，两次之间的投影会把「退出码未知、不带截断」的记录写成错误的终态）。之后再写退出信息不清除截断一项。
    后台的启动器截断时只调这一次、不另调 record_truncation，由 runtime 的启动器用例（test_detached_launcher.py）核对。"""
    from datetime import datetime, timezone

    from gherkai_core.adapters.event_log import sqlite as sqlite_mod

    statements: list[str] = []
    real_connect = sqlite_mod.sqlite3.connect

    def traced_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    log = _log(tmp_path)
    at = datetime(2026, 7, 19, tzinfo=timezone.utc)
    monkeypatch.setattr(sqlite_mod.sqlite3, "connect", traced_connect)
    log.record_exit("a", None, timed_out=True, exited_at=at, truncation=_CUT)
    monkeypatch.setattr(sqlite_mod.sqlite3, "connect", real_connect)
    # 这一次调用执行的全部语句：一个事务里只有一条写退出记录的语句，两组一起写下
    assert statements == [
        "BEGIN ",
        ("INSERT INTO exits (scope_id, exit_code, timed_out, reason, exited_at, truncation) VALUES "
         f"('a', NULL, 1, NULL, '2026-07-19T00:00:00+00:00', '{_CUT}') ON CONFLICT(scope_id) DO UPDATE SET "
         "exit_code = excluded.exit_code, timed_out = excluded.timed_out, reason = excluded.reason, exited_at = excluded.exited_at, "
         "truncation = COALESCE(excluded.truncation, exits.truncation)"),
        "COMMIT"]
    written = [_exit("a", None, timed_out=True, exited_at=at, truncation=_CUT)]
    fields = [(None, True, None, at, _CUT)]

    def read() -> tuple:
        recs = log.records()
        return recs, [(r.exited.exit_code, r.exited.timed_out, r.exited.reason, r.exited.exited_at, r.exited.truncation) for r in recs]

    assert typed(read()) == typed((written, fields))
    log.record_exit("a", None, timed_out=True, exited_at=at)
    assert typed(read()) == typed((written, fields))


def test_records_truncate_a_scope_at_a_stored_line_that_does_not_parse(tmp_path):
    """读端截断（库被改动过，或写库与读库的发行版本对协议核对的收紧不同时）：一个 scope 读不回的第一行处交出一条截断记录（位置是那一行
    的 seq，原因是「worker 异常：」加违约的那一句），那一行与之后的行不交出；退出记录照常交出；别的 scope 不受影响。投影按截断判：
    观察到的退出码 0 不用，判 error、engine_error。"""
    log = _log(tmp_path)
    log.append_event("a", 1, '{"type":"scope_started","scopeId":"a"}', 1.0)
    log.append_event("a", 2, "this is not json", 2.0)
    log.append_event("a", 3, '{"type":"scope_done","scopeId":"a"}', 3.0)
    log.append_event("b", 1, '{"type":"scope_started","scopeId":"b"}', 1.0)
    log.record_exit("a", 0)
    recs = log.records()
    assert typed((recs, [(r.scope_id, r.kind, r.seq, r.reason) for r in recs])) == typed((
        [_event("a", 1, _started("a"), 1.0), _truncated("a", 2), _event("b", 1, _started("b"), 1.0), _exit("a", 0)],
        [("a", "event", 1, None), ("a", "truncated", 2, _CUT), ("b", "event", 1, None), ("a", "exit", None, None)]))
    meta = RunMeta(run_id="r", created_at="t", deadline_at="2999-01-01T00:00:00+00:00",
                   worker_protocol_version=WORKER_PROTOCOL_VERSION, jobs=tuple(
        Job(scope_id=s, scope_name=s, engine="novaact", scenarios=(Scenario(id=f"{s}:1", name="s", steps=(Step(0, "Given", "x"),)),),
            timeout_s=300.0) for s in ("a", "b")))
    # 截断记录与它之后没有交出的行都不进 HWM
    state = project(meta, recs)
    assert typed((state, (state.jobs["a"].status, state.jobs["b"].status, state.high_water_mark))) == typed((RunState(
        run_id="r", status=Status.RUNNING,
        jobs={"a": JobState(scope_id="a", status=Status.ERROR, session_id=None, claimed_at=None, result_id=None, message=None),
              "b": JobState(scope_id="b", status=Status.RUNNING, session_id=None, claimed_at=None, result_id=None, message=None)},
        started_at=None, ended_at=None, high_water_mark=1, message=None, claim_count=0), (Status.ERROR, Status.RUNNING, 1)))


def test_records_raise_a_parser_defect_instead_of_truncating(tmp_path, monkeypatch):
    """解析代码自身的缺陷（不是 worker 违约）不当作截断，原样抛出：投影不为它产出判定（ADR 0042 决策七第 1 条）。"""
    from gherkai_core.adapters.event_log import sqlite as sqlite_mod

    log = _log(tmp_path)
    log.append_event("a", 1, '{"type":"scope_started","scopeId":"a"}', 1.0)

    def defect(_line):
        raise RuntimeError("解析代码的缺陷")

    monkeypatch.setattr(sqlite_mod, "event_from_line", defect)
    assert outcome(log.records) == Raised(RuntimeError, "解析代码的缺陷")


def test_truncate_scope_stops_at_the_first_violation():
    """共用的截断一处：按读端给出的次序逐条解码，第一条抛违约类型的交出截断记录（位置取 position，读不出时为 None），之后的不再解码；
    截断的那一句经 `errors.EventLineUnparseable` 生成；违约类型之外的异常原样抛出、不当作截断。"""
    from gherkai_core.adapters.event_log._truncate import truncate_scope
    from gherkai_core.errors import EventLineUnparseable, EventProtocolViolation

    decoded: list[int] = []
    violation = EventProtocolViolation("事件行不是 JSON")

    def decode(entry):
        decoded.append(entry[0])
        if entry[1] == "bad":
            raise violation
        return EventRecord(scope_id="s", kind="event", seq=entry[0])

    # 解码替身交出的那一条，各字段按关键字写全
    decoded_1 = EventRecord(scope_id="s", kind="event", seq=1, event=None, emit_ts=None, exited=None, reason=None)
    def fields(records) -> list[tuple]:
        return [(r.kind, r.seq, r.reason) for r in records]

    out = truncate_scope("s", [(1, "ok"), (2, "bad"), (3, "ok"), (4, "bad")], decode=decode, position=lambda e: e[0])
    assert typed((out, fields(out), decoded, str(EventLineUnparseable("s", violation)))) == typed((
        [decoded_1, _truncated("s", 2)], [("event", 1, None), ("truncated", 2, _CUT)], [1, 2], _CUT))
    unknown = truncate_scope("s", [(None, "bad")], decode=decode, position=lambda e: e[0])
    assert typed((unknown, fields(unknown))) == typed(([_truncated("s", None)], [("truncated", None, _CUT)]))
    single = truncate_scope("s", [(1, "ok")], decode=decode, position=lambda e: e[0])
    assert typed((single, fields(single))) == typed(([decoded_1], [("event", 1, None)]))

    def defect(_entry):
        raise KeyError("body")

    assert outcome(truncate_scope, "s", [(1, "ok")], decode=defect, position=lambda e: e[0]) == Raised(KeyError, "'body'")


# ---- 只读的读方（`SqliteEventReader`，explain 补取用；ADR 0037 决策 7「读的一方」末条：读时不执行建表与库的设置）----
# 读方以只读方式打开、不建表、不设 WAL；只读目录里的 WAL 库能否读、读时会不会建出 -wal 与 -shm，是解释器自带的 SQLite 的真实行为，
# 这几条用真实的文件与目录权限守住。

def _written(tmp_path):
    """建 run 的进程写下的库：一个 scope 的两条事件与它的退出记录，写方的连接都已关闭。返回库文件的路径。"""
    path = tmp_path / "run" / "events.db"
    log = SqliteEventLog(path)
    log.append_event("a", 1, '{"type":"scope_started","scopeId":"a","sessionId":"s1"}', 100.0)
    log.append_event("a", 2, '{"type":"scope_done","scopeId":"a"}', 101.0)
    log.record_exit("a", 0)
    return path


def _written_records() -> list:
    """`_written` 写下的三条记录读回时的样子，照写入的内容写出（不取写方的读法）：a 的 scope_started（会话 s1，到达时刻 100.0）、
    scope_done（101.0）与退出码 0 的退出记录。"""
    return [_event("a", 1, _started("a", "s1"), 100.0), _event("a", 2, _done("a"), 101.0), _exit("a", 0)]


def test_the_reader_reads_the_records_written_without_changing_the_database_file(tmp_path):
    """可写的 run 目录、写方的连接都已关闭（目录里只有 events.db）：读方读出 a 的两条事件与退出记录；库文件的内容与修改时间不变。读完
    之后目录里多出 SQLite 以只读方式打开 WAL 库时建出、关闭时留下的 events.db-wal（0 字节）与 events.db-shm，它们不是记录的一部分
    （ADR 0037 决策 7「读的一方」末条）。读出的记录按值连同类型比。"""
    from gherkai_core.adapters.event_log import SqliteEventReader

    path = _written(tmp_path)
    assert sorted(p.name for p in path.parent.iterdir()) == ["events.db"]  # 构造的前提：写方的连接都已关闭
    before = tree(path, stat=True)
    assert typed(SqliteEventReader(path).records()) == typed(_written_records())
    assert tree(path, stat=True) == before
    assert (sorted(p.name for p in path.parent.iterdir()), path.with_name("events.db-wal").stat().st_size) == (
        ["events.db", "events.db-shm", "events.db-wal"], 0)


def test_the_reader_neither_creates_tables_nor_changes_the_journal_mode(tmp_path):
    """读方不建表、不设 WAL：库文件在而没有表时按没有记录读（建 run 的进程在建表之前就已退出），读完库里仍没有表；不是 WAL 的库读完
    仍不是。库文件与它所在的目录都不在时，读方构造时不建目录，读取时报错（调用方在构造之前先看库文件在不在）。"""
    import sqlite3

    from gherkai_core.adapters.event_log import SqliteEventReader

    path = tmp_path / "events.db"
    path.write_bytes(b"")  # 空文件是一个没有表的 SQLite 库
    assert SqliteEventReader(path).records() == []
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("SELECT name FROM sqlite_master").fetchall() == []
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("delete",)
    finally:
        conn.close()
    missing = tmp_path / "no-such-run" / "events.db"
    reader = SqliteEventReader(missing)
    assert not missing.parent.exists()
    assert outcome(reader.records) == Raised(sqlite3.OperationalError, "unable to open database file")
    assert not missing.parent.exists()


def test_the_reader_reads_a_database_with_only_one_of_the_two_tables(tmp_path):
    """库里只有一张表时另一张按没有行读，不报错。"""
    import sqlite3

    from gherkai_core.adapters.event_log import SqliteEventReader

    path = tmp_path / "events.db"
    conn = sqlite3.connect(path)
    with conn:
        conn.execute("CREATE TABLE events (scope_id TEXT NOT NULL, seq INTEGER NOT NULL, line TEXT NOT NULL,"
                     " emit_ts REAL NOT NULL, PRIMARY KEY (scope_id, seq))")
        conn.execute("INSERT INTO events VALUES ('a', 1, '{\"type\":\"scope_started\",\"scopeId\":\"a\"}', 1.0)")
    conn.close()
    recs = SqliteEventReader(path).records()
    assert typed((recs, _positions(recs))) == typed(([_event("a", 1, _started("a"), 1.0)], [("a", "event", 1)]))


def test_the_reader_reads_a_database_in_a_read_only_directory_without_touching_it(tmp_path):
    """run 目录不可写、写方的连接都已关闭（目录里没有 -wal 与 -shm）：读方照常读出 a 的两条事件与退出记录，不因只读报错。真实的 SQLite
    在这种目录里以只读方式打开 WAL 库会拒绝，读方改用 immutable 再连接一次：两次连接整份比对。目录里的各个文件，内容与修改时间都不变，
    不多出 -wal 与 -shm。读出的记录按值连同类型比。"""
    from gherkai_core.adapters.event_log import SqliteEventReader

    path = _written(tmp_path)
    assert sorted(p.name for p in path.parent.iterdir()) == ["events.db"]  # 构造的前提
    before = tree(path.parent, stat=True)
    with _read_only_dir(path), file_ops(path.parent) as opens:
        got = SqliteEventReader(path).records()
    assert (typed(got), opens) == (typed(_written_records()), [FileOp("sqlite", "events.db", "mode=ro"),
                                                               FileOp("sqlite", "events.db", "mode=ro&immutable=1")])
    assert tree(path.parent, stat=True) == before


def test_the_reader_sees_what_a_writer_still_connected_has_committed_in_a_read_only_directory(tmp_path):
    """写方的连接还开着（目录里有 -wal 与 -shm，写方已提交 b 的一条事件、还在 -wal 里）时目录变成不可写：读方读出 a 的两条事件、b 的
    那一条与 a 的退出记录（按值连同类型比）；只以只读方式连接一次（mode=ro），不改用 immutable（那会跳过 -wal 里的内容）。"""
    import sqlite3

    from gherkai_core.adapters.event_log import SqliteEventReader

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root 不受目录权限限制")
    path = _written(tmp_path)
    held = sqlite3.connect(path)  # 一个开着的写方连接：最后一个连接关闭之前 -wal 与 -shm 都在
    try:
        with held:
            held.execute("INSERT INTO events VALUES ('b', 1, '{\"type\":\"scope_started\",\"scopeId\":\"b\"}', 1.0)")
        assert sorted(p.name for p in path.parent.iterdir()) == ["events.db", "events.db-shm", "events.db-wal"]
        assert path.with_name("events.db-wal").stat().st_size > 0  # 构造的前提：b 的那一条还在 -wal 里
        with _read_only_dir(path), file_ops(path.parent) as opens:
            got = SqliteEventReader(path).records()
    finally:
        held.close()
    a1, a2, a_exit = _written_records()
    assert (typed(got), opens) == (typed([a1, a2, _event("b", 1, _started("b"), 1.0), a_exit]), [FileOp("sqlite", "events.db", "mode=ro")])


# 只读的文件系统上以只读方式打开 WAL 库以 SQLITE_CANTOPEN 失败，-wal 与 -shm 在不在都一样（macOS 上的只读磁盘映像实测，见
# `SqliteEventReader` 的类说明）。测试里没有常驻的只读挂载：这一次失败由替身给出，目录不可写由目录权限给出，库文件与它旁边的文件都是
# 真实的 SQLite 写成的。

def _failing_read_only_open(monkeypatch, code_name: str, message: str, raised: "list | None" = None) -> None:
    """读方以只读方式打开（不带 immutable）的那一次连接抛 OperationalError，其余连接照常。那一次的连接本身仍交给真实的 SQLite、随即关闭
    （不执行语句，不碰库文件），再抛出：真实的 SQLite 在这类拓扑上同样是连接之后才失败，各次连接因此照样进 `file_ops` 的记录。错误对象
    照真实 SQLite 的同一种失败造出：说明为 message，sqlite_errorcode 为 code_name 这个常量的值，sqlite_errorname 为 code_name。给出
    raised 时把抛出的每个错误对象依次记进去（用例据它核读方抛出的是不是这一个）。"""
    import sqlite3

    from gherkai_core.adapters.event_log import sqlite as sqlite_module

    real_connect = sqlite3.connect

    def connect(database, *args, **kwargs):
        if kwargs.get("uri") and str(database).endswith("?mode=ro"):
            real_connect(database, *args, **kwargs).close()
            error = sqlite3.OperationalError(message)
            error.sqlite_errorcode = getattr(sqlite3, code_name)
            error.sqlite_errorname = code_name
            if raised is not None:
                raised.append(error)
            raise error
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite_module.sqlite3, "connect", connect)


def _recorded_open(monkeypatch, raised: list) -> None:
    """读方的各次连接都交给真实的 SQLite（各次连接由 `file_ops` 记下）；真实连接执行语句时抛出的每个错误对象依次记进 raised（真实的
    SQLite 在这类拓扑上打开时不报错，读第一条语句时才报）。"""
    import sqlite3

    from gherkai_core.adapters.event_log import sqlite as sqlite_module

    real_connect = sqlite3.connect

    class _Recording:
        def __init__(self, conn) -> None:
            self._conn = conn

        def __enter__(self):
            self._conn.__enter__()
            return self

        def __exit__(self, *exc):
            return self._conn.__exit__(*exc)

        def execute(self, *args):
            try:
                return self._conn.execute(*args)
            except sqlite3.Error as error:
                raised.append(error)
                raise

        def close(self) -> None:
            self._conn.close()

    def connect(database, *args, **kwargs):
        return _Recording(real_connect(database, *args, **kwargs))

    monkeypatch.setattr(sqlite_module.sqlite3, "connect", connect)


def _read_only_dir(path):
    """把库所在的目录改成不可写，退出时改回原来的权限（改权限不改修改时刻，所以前后的 `tree(…, stat=True)` 可以整份相比）。root 不受
    目录权限限制，跳过。"""
    import contextlib

    import pytest

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root 不受目录权限限制")

    @contextlib.contextmanager
    def held():
        mode = stat.S_IMODE(path.parent.stat().st_mode)
        path.parent.chmod(0o555)
        try:
            yield
        finally:
            path.parent.chmod(mode)

    return held()


@pytest.mark.parametrize("beside, names", [
    ("nothing", ["events.db"]),
    ("an-empty-wal-and-shm", ["events.db", "events.db-shm", "events.db-wal"]),
], ids=["nothing", "an-empty-wal-and-shm"])
def test_the_reader_reads_a_database_on_a_read_only_file_system(tmp_path, monkeypatch, beside, names):
    """只读打开以 SQLITE_CANTOPEN 失败、目录不可写：-wal 不在，或为空（之前在可写的目录里读过一次，留下空的 -wal 与 -shm）时，已提交的
    内容都在库文件里，读方改用 immutable 再连接一次，读出 a 的两条事件与退出记录。两次连接的 URI 整份比对；目录里的各个文件，内容与
    修改时间都不变。读出的记录按值连同类型比。"""
    from gherkai_core.adapters.event_log import SqliteEventReader

    path = _written(tmp_path)
    if beside == "an-empty-wal-and-shm":
        SqliteEventReader(path).records()  # 在可写的目录里读一次：SQLite 留下空的 -wal 与 -shm
        assert path.with_name("events.db-wal").stat().st_size == 0
    assert sorted(p.name for p in path.parent.iterdir()) == names  # 构造的前提
    before = tree(path.parent, stat=True)
    _failing_read_only_open(monkeypatch, "SQLITE_CANTOPEN", "unable to open database file")
    with _read_only_dir(path), file_ops(path.parent) as ops:
        got = SqliteEventReader(path).records()
    assert (typed(got), ops) == (typed(_written_records()), [FileOp("sqlite", "events.db", "mode=ro"),
                                                             FileOp("sqlite", "events.db", "mode=ro&immutable=1")])
    assert tree(path.parent, stat=True) == before


def _snapshot_with_a_non_empty_wal(tmp_path, name: str):
    """「库文件加非空的 -wal、没有 -shm」的一份快照，两个文件都由真实的 SQLite 写成：写方先写下 a 的两条事件、全部连接关闭（内容都写回库
    文件，-wal 随之删去）；再开一个以 wal_autocheckpoint=0 写的连接，提交 a 的末尾事件与退出记录（只在 -wal 里）。连接开着时把库文件与
    -wal 复制到 tmp_path/name（不复制 -shm），之后关闭写方。返回快照里库文件的路径。"""
    import shutil
    import sqlite3

    src = tmp_path / f"{name}-writer" / "events.db"
    log = SqliteEventLog(src)
    log.append_event("a", 1, '{"type":"scope_started","scopeId":"a","sessionId":"s1"}', 100.0)
    log.append_event("a", 2, '{"type":"scenario_done","scenarioId":"a:1","status":"passed"}', 101.0)
    assert sorted(p.name for p in src.parent.iterdir()) == ["events.db"]
    held = sqlite3.connect(src)
    try:
        held.execute("PRAGMA wal_autocheckpoint=0")
        with held:
            held.execute("INSERT INTO events VALUES ('a', 3, '{\"type\":\"scope_done\",\"scopeId\":\"a\"}', 102.0)")
            held.execute("INSERT INTO exits (scope_id, exit_code) VALUES ('a', 0)")
        dst = tmp_path / name / "events.db"
        dst.parent.mkdir()
        shutil.copyfile(src, dst)
        shutil.copyfile(src.with_name("events.db-wal"), dst.with_name("events.db-wal"))
    finally:
        held.close()
    assert dst.with_name("events.db-wal").stat().st_size > 0
    assert sorted(p.name for p in dst.parent.iterdir()) == ["events.db", "events.db-wal"]
    return dst


@pytest.mark.parametrize("where, injected, code_name, message", [
    ("copied-into-a-read-only-directory", False, "SQLITE_CANTOPEN", "unable to open database file"),
    ("on-a-read-only-mount", True, "SQLITE_CANTOPEN", "unable to open database file"),
    ("refused-as-a-read-only-directory", True, "SQLITE_READONLY_DIRECTORY", "attempt to write a readonly database"),
], ids=["copied-into-a-read-only-directory", "on-a-read-only-mount", "refused-as-a-read-only-directory"])
def test_the_reader_does_not_read_the_file_alone_when_a_non_empty_wal_has_no_shm_beside_it(tmp_path, monkeypatch, where, injected,
                                                                                            code_name, message):
    """目录不可写、库文件旁边是非空的 -wal 而没有 -shm，-wal 里有已提交而还没写回库文件的内容（a 的末尾事件与退出记录）：读方把第一次
    打开的那个错误原样抛出，只以只读方式连接这一次（mode=ro），不改用 immutable（那会漏掉这些内容，把对应的 step 显示成没有执行过；
    ADR 0037 决策 7「读的一方」末条）；目录里的各个文件，内容与修改时间都不变。三种输入用同一份快照（`_snapshot_with_a_non_empty_wal`，
    库文件与非空的 -wal 由真实的 SQLite 写成，-shm 确实不在），目录不可写都由目录权限给出：

    - 把库与非空的 -wal 复制进不可写的目录：真实的 SQLite 读第一条语句时以 SQLITE_CANTOPEN「unable to open database file」失败，
      没有替身，连接交给真实的 SQLite、只记下它抛出的错误（`_recorded_open`），各次连接由 `file_ops` 记下；
    - 同样的库在只读挂载的映像上：真实的 SQLite 同样以 SQLITE_CANTOPEN 失败（macOS 上的只读磁盘映像实测）。测试里没有常驻的只读挂载，
      这一次失败由替身给出（`_failing_read_only_open`）；
    - 只读打开以 SQLITE_READONLY_DIRECTORY「attempt to write a readonly database」失败：真实的 SQLite 在 -wal 与 -shm 都不在时才这样报，
      这里由替身给出，核的是读方对这两种失败用同一个判断：-wal 里有内容就不只读库文件。"""
    import sqlite3

    from gherkai_core.adapters.event_log import SqliteEventReader

    path = _snapshot_with_a_non_empty_wal(tmp_path, "snapshot")
    before = tree(path.parent, stat=True)
    raised: list = []
    if injected:
        _failing_read_only_open(monkeypatch, code_name, message, raised)
    else:
        _recorded_open(monkeypatch, raised)
    with _read_only_dir(path), file_ops(path.parent) as ops:
        got = outcome(SqliteEventReader(path).records)
    after = tree(path.parent, stat=True)
    # 抛出的是第一次打开的那个错误本身：记下的错误对象恰是它一个
    assert (got, got.error.sqlite_errorname, raised, ops) == (
        Raised(sqlite3.OperationalError, message), code_name, [got.error], [FileOp("sqlite", "events.db", "mode=ro")])
    assert after == before


def test_a_snapshot_with_a_non_empty_wal_holds_more_than_its_database_file_alone(tmp_path):
    """对照，上一条用的同一种快照：正常经 -wal 读（可写目录，SQLite 照常建出 -shm）读到 a 的三条事件与退出记录；只读库文件本身
    （immutable）只读到前两条事件。只读库文件本身会漏掉 -wal 里已提交的末尾事件与退出记录，所以 -wal 非空时读方不那样读。"""
    import sqlite3

    from gherkai_core.adapters.event_log import SqliteEventReader

    path = _snapshot_with_a_non_empty_wal(tmp_path, "snapshot")
    alone = sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        events = alone.execute("SELECT * FROM events ORDER BY scope_id, seq").fetchall()
        exits = alone.execute("SELECT * FROM exits").fetchall()
    finally:
        alone.close()
    assert typed((events, exits)) == typed(([("a", 1, '{"type":"scope_started","scopeId":"a","sessionId":"s1"}', 100.0),
                                            ("a", 2, '{"type":"scenario_done","scenarioId":"a:1","status":"passed"}', 101.0)], []))
    recs = SqliteEventReader(path).records()
    assert typed((recs, _positions(recs))) == typed((
        [_event("a", 1, _started("a", "s1"), 100.0),
         _event("a", 2, ScenarioDone(scenario_id="a:1", status=Status.PASSED, report_refs=(), type="scenario_done"), 101.0),
         _event("a", 3, _done("a"), 102.0), _exit("a", 0)],
        [("a", "event", 1), ("a", "event", 2), ("a", "event", 3), ("a", "exit", None)]))


def test_the_reader_reads_the_database_file_alone_only_when_it_cannot_write_the_directory(tmp_path, monkeypatch):
    """只读打开以 SQLITE_CANTOPEN「unable to open database file」失败而目录可写（失败另有原因）：读方把第一次打开的那个错误原样抛出，
    只连接这一次，不改用 immutable。"""
    import sqlite3

    from gherkai_core.adapters.event_log import SqliteEventReader

    path = _written(tmp_path)
    raised: list = []
    _failing_read_only_open(monkeypatch, "SQLITE_CANTOPEN", "unable to open database file", raised)
    with file_ops(path.parent) as ops:
        got = outcome(SqliteEventReader(path).records)
    assert (got, raised, ops) == (Raised(sqlite3.OperationalError, "unable to open database file"), [got.error],
                                  [FileOp("sqlite", "events.db", "mode=ro")])


def test_the_reader_raises_other_failures_of_the_read_only_open(tmp_path, monkeypatch):
    """只读打开以别的错误失败（如写方正在写时的 SQLITE_BUSY「database is locked」）：即使目录不可写、-wal 不在，读方也把第一次打开的
    那个错误原样抛出，只连接这一次，不改用 immutable（不加锁地读正在写的库可能读到不一致的页）。"""
    import sqlite3

    from gherkai_core.adapters.event_log import SqliteEventReader

    path = _written(tmp_path)
    assert sorted(p.name for p in path.parent.iterdir()) == ["events.db"]  # 构造的前提：-wal 不在
    raised: list = []
    _failing_read_only_open(monkeypatch, "SQLITE_BUSY", "database is locked", raised)
    with _read_only_dir(path), file_ops(path.parent) as ops:
        got = outcome(SqliteEventReader(path).records)
    assert (got, raised, ops) == (Raised(sqlite3.OperationalError, "database is locked"), [got.error],
                                  [FileOp("sqlite", "events.db", "mode=ro")])


def test_the_reader_reads_events_and_exits_from_one_snapshot(tmp_path, monkeypatch):
    """读方与写方的 `records()` 同一种读法：两张表在同一读事务内读取。读方的连接在读两张表之间，写方先提交末尾事件、再提交退出记录，
    结果里两者要么都在、要么都不在（同 `test_records_reads_events_and_exits_from_one_snapshot`）：快照在第一条 SELECT 时已经固定，
    读出的恰是之前的两条事件、没有退出记录；写方的两次提交确实落了库，之后再读两者都在。"""
    import sqlite3

    from gherkai_core.adapters.event_log import SqliteEventReader
    from gherkai_core.adapters.event_log import sqlite as sqlite_module

    path = tmp_path / "events.db"
    writer = SqliteEventLog(path)
    writer.append_event("a", 1, '{"type":"scope_started","scopeId":"a"}', 1.0)
    writer.append_event("a", 2, '{"type":"scenario_done","scenarioId":"a:1","status":"passed"}', 2.0)
    selects: list[str] = []
    real_connect = sqlite3.connect

    class _Interleaving:
        def __init__(self, conn) -> None:
            self._conn = conn

        def __getattr__(self, name):
            return getattr(self._conn, name)

        def __enter__(self):
            self._conn.__enter__()
            return self

        def __exit__(self, *exc):
            return self._conn.__exit__(*exc)

        def execute(self, sql, *params):
            if sql.lstrip().upper().startswith("SELECT") and "sqlite_master" not in sql:
                selects.append(sql)
                if len(selects) == 2:
                    writer.append_event("a", 3, '{"type":"scope_done","scopeId":"a"}', 3.0)
                    writer.record_exit("a", 0)
            return self._conn.execute(sql, *params)

    def connect(database, *args, **kwargs):
        conn = real_connect(database, *args, **kwargs)
        return _Interleaving(conn) if "mode=ro" in str(database) else conn  # 只包读方的只读连接

    monkeypatch.setattr(sqlite_module.sqlite3, "connect", connect)
    recs = SqliteEventReader(path).records()
    assert selects == _TWO_SELECTS, "读方没有分两条 SELECT 读两表，插入点不在两次读取之间"
    later = writer.records()  # 写端的两次提交确实落了库：之后再读，两者都在
    first_two = [_event("a", 1, _started("a"), 1.0),
                 _event("a", 2, ScenarioDone(scenario_id="a:1", status=Status.PASSED, report_refs=(), type="scenario_done"), 2.0)]
    assert typed((recs, _positions(recs), later, _positions(later))) == typed((
        first_two, [("a", "event", 1), ("a", "event", 2)],
        [*first_two, _event("a", 3, _done("a"), 3.0), _exit("a", 0)],
        [("a", "event", 1), ("a", "event", 2), ("a", "event", 3), ("a", "exit", None)]))
