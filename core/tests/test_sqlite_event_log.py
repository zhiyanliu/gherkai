"""SqliteEventLog 测试（ADR 0034）：持久事件通道往返 + 与 project 联通。

存原始 JSON 行→读回解析成 Event、退出记录独立键空间、max_seq 续号；records() 喂 project() 得正确 RunState。
纯逻辑 + 本地 SQLite（无 AWS、无 mock 外真实行为）→ 绿即够。库文件路径的长度上限（`DB_PATH_MAX_BYTES`）是解释器自带的 SQLite
的真实行为，用真实的长路径打开一次守住前提（ADR 0030 决定四「报告目录的路径长度」条）。
"""
from __future__ import annotations

import os

from gherkai_core.adapters.event_log import SqliteEventLog
from gherkai_core.adapters.event_log.sqlite import DB_PATH_MAX_BYTES
from gherkai_core.model import Job, RunMeta, Scenario, Status, Step
from gherkai_core.project import project


def _log(tmp_path) -> SqliteEventLog:
    return SqliteEventLog(tmp_path / "events.db")


def test_append_and_read_back_events(tmp_path):
    log = _log(tmp_path)
    log.append_event("a", 1, '{"type":"scope_started","scopeId":"a","sessionId":"s1"}', 100.0)
    log.append_event("a", 2, '{"type":"scope_done","scopeId":"a"}', 101.0)
    recs = log.records()
    evs = [r for r in recs if r.kind == "event"]
    assert len(evs) == 2
    assert evs[0].seq == 1 and evs[0].emit_ts == 100.0
    assert evs[0].event.type == "scope_started" and evs[0].event.session_id == "s1"
    assert evs[1].event.type == "scope_done"


def test_exit_record_independent_keyspace(tmp_path):
    """退出记录走独立键空间（机制一）：不占 events 的 seq，records() 里 kind='exit'。"""
    log = _log(tmp_path)
    log.append_event("a", 1, '{"type":"scope_started","scopeId":"a"}', 1.0)
    log.record_exit("a", 0)
    recs = log.records()
    exits = [r for r in recs if r.kind == "exit"]
    assert len(exits) == 1
    assert exits[0].exited.scope_id == "a" and exits[0].exited.exit_code == 0
    # events 段的 max_seq 不受 exit 影响
    assert log.max_seq("a") == 1


def test_exit_code_none_stored(tmp_path):
    """exit_code=None（退出码未知：启动失败补偿、wait 取不到退出码等）可存、读回仍是 None——投影侧判 ERROR、不是宽限态（ADR 0034 机制二「退出码缺失」条）。"""
    log = _log(tmp_path)
    log.record_exit("a", None)
    exits = [r for r in log.records() if r.kind == "exit"]
    assert exits[0].exited.exit_code is None


def test_append_idempotent_same_seq(tmp_path):
    """同 (scope,seq) 重写幂等（重放/重试无副作用，镜像 DDB PutItem 幂等）。"""
    log = _log(tmp_path)
    log.append_event("a", 1, '{"type":"scope_started","scopeId":"a"}', 1.0)
    log.append_event("a", 1, '{"type":"scope_started","scopeId":"a"}', 2.0)  # 重写
    evs = [r for r in log.records() if r.kind == "event"]
    assert len(evs) == 1  # 不重复
    assert evs[0].emit_ts == 2.0  # 后写覆盖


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
    ), deadline_at="2026-01-01T01:00:00+00:00")
    state = project(meta, log.records())
    assert state.jobs["a"].status == Status.PASSED
    assert state.jobs["a"].session_id == "s"
    assert state.high_water_mark == 3


def test_record_exit_reason_roundtrip(tmp_path):
    """reason（平台侧归因串，port 对称 DDB）随退出记录落库、records() 读回；不传则 None。"""
    log = _log(tmp_path)
    log.record_exit("a", 255, reason="TaskFailedToStart: CannotPullContainerError")
    log.record_exit("b", 0)
    exits = {r.scope_id: r.exited for r in log.records() if r.kind == "exit"}
    assert exits["a"].exit_code == 255 and exits["a"].reason == "TaskFailedToStart: CannotPullContainerError"
    assert exits["b"].reason is None


def test_record_exit_exited_at_roundtrip(tmp_path):
    """退出时刻（带时区）随退出记录落库、读回为同一时刻；记录里写成 UTC 的 ISO 串（serialize.instant_to_iso）。不传则 None。"""
    import contextlib
    import sqlite3
    from datetime import datetime, timedelta, timezone

    log = _log(tmp_path)
    at = datetime(2026, 7, 19, 8, 0, 1, 250000, tzinfo=timezone(timedelta(hours=8)))
    log.record_exit("a", 3, exited_at=at)
    log.record_exit("b", 0)
    exits = {r.scope_id: r.exited for r in log.records() if r.kind == "exit"}
    assert exits["a"].exited_at == at and exits["a"].exited_at.utcoffset() == timedelta(0)
    assert exits["b"].exited_at is None
    with contextlib.closing(sqlite3.connect(tmp_path / "events.db")) as conn:
        stored = dict(conn.execute("SELECT scope_id, exited_at FROM exits"))
    assert stored == {"a": "2026-07-19T00:00:01.250000+00:00", "b": None}


def test_record_exit_overwrites_the_same_scope(tmp_path):
    """退出信息一组按 scope 覆盖同键：同一个 scope 后写的退出信息整组替换先写的一组（含超时标志与退出时刻），别的 scope 不受影响。"""
    from datetime import datetime, timezone

    log = _log(tmp_path)
    at = datetime(2026, 7, 19, tzinfo=timezone.utc)
    log.record_exit("a", None, timed_out=True)
    log.record_exit("b", 1)
    log.record_exit("a", 0, exited_at=at)
    exits = {r.scope_id: r.exited for r in log.records() if r.kind == "exit"}
    assert (exits["a"].exit_code, exits["a"].timed_out, exits["a"].exited_at) == (0, False, at)
    assert (exits["b"].exit_code, exits["b"].timed_out) == (1, False)


def test_records_reads_events_and_exits_from_one_snapshot(tmp_path, monkeypatch):
    """records() 的两表在同一读事务内读取：两条 SELECT 之间另一连接按真实次序先提交末尾事件、再提交退出记录，结果里两者要么都在、
    要么都不在。

    分两次各取快照时会读到退出记录、却漏掉在它之前提交的 scope_done，投影把「退出码 0、无 scope_done」判成 ERROR。插入点由包住
    reader 连接的一层给出：第二条 SELECT 执行之前提交，与两表谁先读、读出的行何时解析无关。写端的两次提交确实落了库：之后再读，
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
            if sql.lstrip().upper().startswith("SELECT"):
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
    assert len(selects) == 2, "records() 没有分两条 SELECT 读两表，插入点不在两次读取之间"
    seqs = {r.seq for r in recs if r.kind == "event"}
    got_exit = any(r.kind == "exit" for r in recs)
    assert (3 in seqs) == got_exit
    later = writer.records()
    assert 3 in {r.seq for r in later if r.kind == "event"} and any(r.kind == "exit" for r in later)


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
    assert [r.kind for r in log.records()] == ["event", "exit"]
    with contextlib.closing(sqlite3.connect(str(path))) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)


# ---------- 退出记录的两组与读端截断（ADR 0034 机制二「事件流截断」小节）----------

_CUT = "worker 异常：事件行不是 JSON"


def _exit_of(log: SqliteEventLog, scope_id: str):
    [exited] = [r.exited for r in log.records() if r.kind == "exit" and r.scope_id == scope_id]
    return exited


def test_a_new_database_has_an_empty_truncation_item(tmp_path):
    """新建的库里退出记录的「事件流截断」一项为空：只写退出信息的记录读回 truncation 为 None，表里这一列为 NULL。"""
    import contextlib
    import sqlite3

    log = _log(tmp_path)
    log.record_exit("a", 0)
    assert _exit_of(log, "a").truncation is None
    with contextlib.closing(sqlite3.connect(tmp_path / "events.db")) as conn:
        assert conn.execute("SELECT truncation FROM exits WHERE scope_id = 'a'").fetchone() == (None,)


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
    got = {sid: (e.exit_code, e.timed_out, e.reason, e.exited_at, e.truncation)
           for sid, e in ((r.scope_id, r.exited) for r in log.records() if r.kind == "exit")}
    assert got == {
        "exit-first": (0, False, None, None, _CUT),
        "cut-first": (0, False, None, None, _CUT),
        "cut-between": (-9, False, None, None, _CUT),
        "cut-before-unknown": (-9, False, None, None, _CUT),
        "cut-after-real": (-9, False, None, None, _CUT),
        "cut-only": (None, False, None, None, _CUT),
    }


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
        conn.set_trace_callback(lambda sql: statements.append(sql) if "exits" in sql else None)
        return conn

    log = _log(tmp_path)
    at = datetime(2026, 7, 19, tzinfo=timezone.utc)
    monkeypatch.setattr(sqlite_mod.sqlite3, "connect", traced_connect)
    log.record_exit("a", None, timed_out=True, exited_at=at, truncation=_CUT)
    monkeypatch.setattr(sqlite_mod.sqlite3, "connect", real_connect)
    assert len(statements) == 1 and "truncation" in statements[0]
    e = _exit_of(log, "a")
    assert (e.exit_code, e.timed_out, e.reason, e.exited_at, e.truncation) == (None, True, None, at, _CUT)
    log.record_exit("a", None, timed_out=True, exited_at=at)
    assert _exit_of(log, "a").truncation == _CUT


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
    assert [(r.scope_id, r.kind, r.seq) for r in recs if r.kind != "exit"] == [
        ("a", "event", 1), ("a", "truncated", 2), ("b", "event", 1)]
    [cut] = [r for r in recs if r.kind == "truncated"]
    assert cut.reason == _CUT
    assert [r.scope_id for r in recs if r.kind == "exit"] == ["a"]
    meta = RunMeta(run_id="r", created_at="t", deadline_at="2999-01-01T00:00:00+00:00", jobs=tuple(
        Job(scope_id=s, scope_name=s, engine="novaact", scenarios=(Scenario(id=f"{s}:1", name="s", steps=(Step(0, "Given", "x"),)),),
            timeout_s=300.0) for s in ("a", "b")))
    state = project(meta, recs)
    # 截断记录与它之后没有交出的行都不进 HWM
    assert (state.jobs["a"].status, state.jobs["b"].status, state.high_water_mark) == (Status.ERROR, Status.RUNNING, 1)


def test_records_raise_a_parser_defect_instead_of_truncating(tmp_path, monkeypatch):
    """解析代码自身的缺陷（不是 worker 违约）不当作截断，原样抛出：投影不为它产出判定（ADR 0042 决策七第 1 条）。"""
    import pytest

    from gherkai_core.adapters.event_log import sqlite as sqlite_mod

    log = _log(tmp_path)
    log.append_event("a", 1, '{"type":"scope_started","scopeId":"a"}', 1.0)

    def defect(_line):
        raise RuntimeError("解析代码的缺陷")

    monkeypatch.setattr(sqlite_mod, "event_from_line", defect)
    with pytest.raises(RuntimeError, match="解析代码的缺陷"):
        log.records()


def test_truncate_scope_stops_at_the_first_violation():
    """共用的截断一处：按读端给出的次序逐条解码，第一条抛违约类型的交出截断记录（位置取 position，读不出时为 None），之后的不再解码；
    截断的那一句经 `errors.EventLineUnparseable` 生成；违约类型之外的异常原样抛出、不当作截断。"""
    import pytest

    from gherkai_core.adapters.event_log._truncate import truncate_scope
    from gherkai_core.errors import EventLineUnparseable, EventProtocolViolation
    from gherkai_core.project import EventRecord

    decoded: list[int] = []
    violation = EventProtocolViolation("事件行不是 JSON")

    def decode(entry):
        decoded.append(entry[0])
        if entry[1] == "bad":
            raise violation
        return EventRecord(scope_id="s", kind="event", seq=entry[0])

    out = truncate_scope("s", [(1, "ok"), (2, "bad"), (3, "ok"), (4, "bad")], decode=decode, position=lambda e: e[0])
    assert [(r.kind, r.seq, r.reason) for r in out] == [("event", 1, None), ("truncated", 2, str(EventLineUnparseable("s", violation)))]
    assert out[1].reason == _CUT and decoded == [1, 2]
    unknown = truncate_scope("s", [(None, "bad")], decode=decode, position=lambda e: e[0])
    assert [(r.kind, r.seq) for r in unknown] == [("truncated", None)]
    assert truncate_scope("s", [(1, "ok")], decode=decode, position=lambda e: e[0])[0].kind == "event"

    def defect(_entry):
        raise KeyError("body")

    with pytest.raises(KeyError):
        truncate_scope("s", [(1, "ok")], decode=defect, position=lambda e: e[0])
