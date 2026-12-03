"""SqliteEventLog（ADR 0034；ADR 0042 决策七起同步 run 也写）：本机后端的持久事件通道。

worker 事件（原始 ADR 0024 JSON 行 + worker 段单调 seq）+ 平台侧退出记录（task_exited，独立键空间）
都落一个本机 SQLite 文件；reconciler 从这里全量重放（`records()` → `project()` 的 EventRecord 列表）。

**为何存原始 JSON 行、不存结构化 Event**：worker fd3 吐的本就是 ADR 0024 JSON 行；存原样 + 读回用现有
`wire.event_from_line`（零新序列化，不在 wire 加 event_to_json 破坏其 worker→core 单向契约）。

**表结构镜像 DDB events 表**（[0024]/[0034]）：
- events 表：(scope_id, seq) 复合主键，line 存原始 JSON 行，emit_ts 存 worker emit 墙钟（reduce_event 的 now）。
  worker 段单调数值 seq——per-run 进程读 fd3 时按到达顺序 1,2,3… 赋（worker 一个 scope 串行 emit）。
- exits 表：(scope_id) 主键，exit_code（NULL 表示退出码未知：tick 的 launch 失败补偿、启动器因事件流截断而停掉 worker、wait 取不到退出码时出现；
  投影判 ERROR、非宽限）+ timed_out（超时标志：发过超时的停止请求，来源见 record_exit 与 [0034]「job timeout」节）+
  reason（退出原因的归因串：本机由 tick 的 launch 失败补偿写「起 worker 失败：异常文本」；观察到真实退出码的记录不带）+ exited_at（退出时刻，UTC 的 ISO 串，经 `serialize.instant_to_iso` 写、`instant_from_iso` 读；NULL 表示没有可观察的
  退出时刻）+ truncation（「事件流截断」一项：截断的原因，即 `errors.EventStreamFailed` 的那一句；NULL 表示没有截断）。独立表即独立键空间（机制一：退出记录不占 worker 数值 seq 段，续号用的 `max_seq` 只看 events 表）。
  一条退出记录分两组写入（ADR 0034 机制二「事件流截断」小节「截断的事实源」条）：退出信息（exit_code、timed_out、reason、exited_at，
  经 `record_exit`）与「事件流截断」一项（truncation，经 `record_truncation`，后台的启动器则随退出信息在同一条语句里写下）。两组都按
  scope_id 合并写入、各自只更新自己的列，前台的两组可以先后到达，后到的一组补到已有的记录上、不改写另一组。

**读端截断**（ADR 0034 机制二「事件流截断」小节「读端怎样截断」条）：`records()` 按 scope、按 seq 经共用的 `_truncate.truncate_scope`
逐行解析，按当前的协议核对读不回的那一行与它之后的行不交出，交出一条截断记录。经事件通道写进本库的行都在落库之前解析得出（坏行不进
库），这一支只在库被改动过、或写库与读库的发行版本对协议核对的收紧不同时走到。

并发：detached 下后台推进进程写、reconciler 读（同进程内两职责）；本机一个 run 任何时刻至多一个推进器（[0034]「推进器与触发源」），
别的进程不往这个库里写；explain 在另一进程只读。同步 run 下 schedule 的各 worker 读线程各持一个 scope 的闭包写（每条一次连接加一次
提交，SQLite 文件锁串行）。SQLite WAL 模式 + 短事务，多读少写足够。`records()` 的两表在同一读事务内读取，保证一份快照：WAL 下自动
提交模式每条 SELECT 各取一个快照，分两次读可能读到某 scope 的退出记录、却漏掉在它之前提交的末尾事件（如 scope_done），投影会把它
判成 ERROR。

库文件路径的长度上限 `DB_PATH_MAX_BYTES`：报告目录路径长度的入口检查由它推出（ADR 0030 决定四「报告目录的路径长度」条）。
"""
from __future__ import annotations

import contextlib
import itertools
import sqlite3
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Final

from gherkai_core.adapters.event_log._truncate import truncate_scope
from gherkai_core.project import EventRecord, TaskExited
from gherkai_core.serialize import instant_from_iso, instant_to_iso
from gherkai_core.wire import event_from_line

# 库文件路径的字节数上限：SQLite 按缺省构建时打开库文件的路径上限（按解析之后的真实路径计，经相对路径或符号链接打开同样受限）。
# 实测（macOS，uv 装的 Python 3.13 链接的 SQLite 3.53.1 与 Homebrew 的 Python 3.15 链接的 SQLite 3.54.1）504 字节能打开、505 字节
# 得到 unable to open database file；`-journal`、`-wal`、`-shm` 文件由 SQLite 在它自己的上限里核。前提是所用 Python 链接的 SQLite
# 按缺省构建、上限不小于这个数（ADR 0030 决定四「报告目录的路径长度」条），测试在当前解释器上打开恰好这个长度的库守住它
DB_PATH_MAX_BYTES: Final = 504


class SqliteEventLog:
    """本机 SQLite 事件日志（组合根注入路径；per-run 进程写、reconciler 读）。"""

    def __init__(self, db_path: str | Path) -> None:
        self._path = Path(db_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """一次调用一个短连接：块正常结束时提交、异常时回滚，随后关闭连接。

        `with sqlite3.connect(...)` 只管事务、不关连接，靠垃圾回收收尾会逐个发 ResourceWarning，故此处显式关闭。"""
        conn = sqlite3.connect(str(self._path), timeout=30.0)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            # 多读单写并发（reconciler 读 + per-run 写）；WAL 是库文件级的持久设置，建库时设一次即可，不必每次连接都设
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS events ("
                "  scope_id TEXT NOT NULL,"
                "  seq INTEGER NOT NULL,"
                "  line TEXT NOT NULL,"       # 原始 ADR 0024 JSON 行
                "  emit_ts REAL NOT NULL,"    # worker emit 墙钟（reduce_event 的 now）
                "  PRIMARY KEY (scope_id, seq)"  # 镜像 DDB 的 (PK, SK) 段；幂等重写同 (scope,seq) 无副作用
                ")"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS exits ("
                "  scope_id TEXT PRIMARY KEY,"  # 独立键空间（机制一）：退出记录不占 events 的 seq 段
                "  exit_code INTEGER,"          # NULL 表示退出码未知（投影判 ERROR，机制二「退出码缺失」条）
                "  timed_out INTEGER NOT NULL DEFAULT 0,"  # 超时标志（ADR 0034「job timeout」节）
                "  reason TEXT,"                # 退出原因的归因串（launch 失败补偿时带）
                "  exited_at TEXT,"             # 退出时刻（UTC 的 ISO 串）；NULL 表示没有可观察的退出时刻
                "  truncation TEXT"             # 「事件流截断」一项：截断的原因；NULL 表示没有截断
                ")"
            )
            # 不做加列迁移：读端在打开本库之前先按提交记录核对这个 run 的 run 记录格式版本、不读别的格式写出的 run（ADR 0037
            # 决策 7），本库只会遇到同一个格式的表结构。表结构的改动按同一决策「加号的纪律」归类：改列名、删列或加不可为空的列，
            # 给 run 记录格式版本加号；加可为空的列不用加号，同一个格式里早先建的库没有这一列，读端按登记的缺席含义读它。

    def append_event(self, scope_id: str, seq: int, line: str, emit_ts: float) -> None:
        """追加一条 worker 事件（原始 JSON 行）。INSERT OR REPLACE：同 (scope,seq) 幂等（重放/重试无副作用）。"""
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO events (scope_id, seq, line, emit_ts) VALUES (?, ?, ?, ?)",
                (scope_id, seq, line, emit_ts),
            )

    def record_exit(self, scope_id: str, exit_code: int | None, *, timed_out: bool = False,
                    reason: str | None = None, exited_at: datetime | None = None, truncation: str | None = None) -> None:
        """写平台侧退出记录的退出信息一组（per-run 进程 proc.wait() 拿到 exitcode 后调，机制二）。按 scope_id 合并写入：退出信息
        覆盖同键已有的那一组，「事件流截断」一项只在传入时写下，已有的不被清除（见模块头 exits 表一段）。

        timed_out：发过超时的停止请求（本机启动器的检查线程到点停过 worker，ADR 0034「job timeout」节归因链），或事件流截断时启动器
        的仲裁在那一刻已过截止时刻（ADR 0034 机制二「事件流截断」小节「停止原因由在现场作决定的一方当场记下」条）。
        reason：退出原因的归因串（port 对称 DDB）。本机宿主拿得到真实退出码，观察到的退出不带它；带它的只有 tick 的 launch 失败补偿
        （worker 没能启动、无退出码可观察，退出码记为未知）：「起 worker 失败：异常文本」。
        exited_at：退出时刻（带时区）。启动器写它看到 worker 退出的那一刻（因事件流截断而停掉的，写决定停止的那一刻），launch 失败
        补偿写失败的那一刻；None 即不记。
        truncation：「事件流截断」一项（截断的原因，`EventStreamFailed` 的那一句）。后台的启动器在截断时与退出信息在同一条语句里写下：
        分两次写时，推进循环可能在两次之间读到「退出码未知、不带截断」的记录，写下错误的终态。前台的记录器不经这里写它，经
        `record_truncation` 另写一组。
        写入方只记这些事实，是否已过截止时刻由投影判断。"""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO exits (scope_id, exit_code, timed_out, reason, exited_at, truncation) VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(scope_id) DO UPDATE SET exit_code = excluded.exit_code, timed_out = excluded.timed_out,"
                " reason = excluded.reason, exited_at = excluded.exited_at,"
                " truncation = COALESCE(excluded.truncation, exits.truncation)",
                (scope_id, exit_code, 1 if timed_out else 0, reason,
                 instant_to_iso(exited_at) if exited_at is not None else None, truncation),
            )

    def record_truncation(self, scope_id: str, reason: str) -> None:
        """写退出记录的「事件流截断」一项（前台的记录器在截断的异常经过它时调，ADR 0034 机制二「事件流截断」小节「截断的事实源」
        条）。按 scope_id 合并写入、只更新这一项：退出信息已在时补到它上面；还没有时先建一条退出信息为空的记录（退出码未知、不带超时
        标志），之后的退出信息补到它上面、不清除这一项。前台的事件库不供判定，这条只带截断的记录只供查看时补取。"""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO exits (scope_id, truncation) VALUES (?, ?)"
                " ON CONFLICT(scope_id) DO UPDATE SET truncation = excluded.truncation",
                (scope_id, reason),
            )

    def records(self) -> list[EventRecord]:
        """读回全量 records（供 project() 全量重放）：worker 事件（解析回 Event）、截断记录与退出记录。

        events 行的原始 JSON 用 wire.event_from_line 解析回 model.Event（零新序列化），按 scope 经共用的截断一处
        （`_truncate.truncate_scope`）：一个 scope 读不回的第一行处交出截断记录、之后的行不交出（见模块头「读端截断」段）；解析
        代码自身的缺陷原样抛出。exits 行成 TaskExited，「事件流截断」一项读回 truncation。
        两表在同一读事务内读取，保证一份快照（见模块头「并发」段）：读到某 scope 的退出记录时，写端在它之前提交的
        事件必然也在。
        """
        with self._connect() as conn:
            # deferred 读事务：WAL 下第一条 SELECT 起固定单一快照，块结束时提交即结束读事务
            conn.execute("BEGIN")
            rows = conn.execute("SELECT scope_id, seq, line, emit_ts FROM events ORDER BY scope_id, seq").fetchall()
            exits = conn.execute("SELECT scope_id, exit_code, timed_out, reason, exited_at, truncation FROM exits").fetchall()
        recs: list[EventRecord] = []
        for scope_id, scope_rows in itertools.groupby(rows, key=lambda row: row[0]):
            recs.extend(truncate_scope(scope_id, scope_rows, decode=_event_record, position=lambda row: row[1]))
        for scope_id, exit_code, timed_out, reason, exited_at, truncation in exits:
            recs.append(EventRecord(
                scope_id=scope_id, kind="exit",
                exited=TaskExited(scope_id=scope_id, exit_code=exit_code, timed_out=bool(timed_out), reason=reason,
                                  exited_at=instant_from_iso(exited_at) if exited_at is not None else None,
                                  truncation=truncation),
            ))
        return recs

    def max_seq(self, scope_id: str) -> int:
        """某 scope 当前 events 的 max seq（per-run 进程读 fd3 时续号用；空 → 0）。"""
        with self._connect() as conn:
            row = conn.execute("SELECT MAX(seq) FROM events WHERE scope_id = ?", (scope_id,)).fetchone()
            return row[0] or 0 if row else 0


def _event_record(row: tuple[str, int, str, float]) -> EventRecord:
    """events 表的一行解成 kind='event' 的记录；原始行不合协议时 `wire.event_from_line` 抛 `EventProtocolViolation`。"""
    scope_id, seq, line, emit_ts = row
    return EventRecord(scope_id=scope_id, kind="event", seq=seq, event=event_from_line(line), emit_ts=emit_ts)
