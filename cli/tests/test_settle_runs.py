"""run 处置的两个入口在命令行一侧的测试：`settle-runs`（含清理暂存目录）与等待中的 `status --wait`（ADR 0054 决策六到八，退出码见
ADR 0031 决定五）。判定与动作在 runtime 的 settle 模块，它自己的用例在 runtime/tests；这里核的是两个入口怎样调用它、中断在哪些
检查点被看到、输出、说明的整句与退出码。

证据边界：run 目录、生命期锁、运行态与报告都是真实的文件与真实的 `flock`（`LocalRunStore` 建 run，持有者是测试里能放开的那一种，
放开即等于管它的进程已退出；同一进程另一次打开同样被挡，所以测试进程里持着的锁对处置方就是「已被持有」）。文件系统类型经 conftest 的
替身取本平台清单的第一项，只在要拒绝的用例里换成清单之外的类型；带 `real_filesystem` 标记、起真实子进程的用例取宿主真实的类型。
故障注入只换边界上的原语（`fcntl.flock`、文件权限、`signal.raise_signal` 落在真实的写里、输出）。真实进程的用例核信号、进程退出与
锁的释放：两种推进器被 SIGKILL 之后等待中的 `status --wait` 下一次轮询即处置，`settle-runs` 在处置期间与开始输出之前收到的真实
SIGINT 只被记下，这次处置与输出照常做完，启动时 SIGINT 已被忽略的 `status --wait` 收到 SIGINT 接着等待。标准输出写不进时收到的
信号见 `test_output_under_interrupts`。
"""
from __future__ import annotations

import builtins
import errno
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import gherkai_cli.__main__ as m
from gherkai_core.adapters.run_store import run_dir
from gherkai_core.adapters.run_store.local import LocalRunStore
from gherkai_core.model import Job, JobState, RunMeta, RunState, Scenario, Status, Step
from gherkai_core.run_status import RUN_ENDINGS, run_status_of
from gherkai_core.serialize import RUN_RECORD_FORMAT_VERSION, instant_to_iso
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from gherkai_runtime import compose, handoff

from _exits import cli_exit, Dir, Exit, File, FileOp, file_ops, json_doc, matching, matching_text, outcome, parse_output, process_exit
from _exits import Raised, Table, tree, typed, worker_env

FUTURE = datetime(2100, 1, 1, tzinfo=timezone.utc)
PAST = datetime(2001, 1, 1, tzinfo=timezone.utc)
NOT_YET = "还没有到可以记为已结束的时刻（允许运行的时间之后再过 5 分钟）"
HELD_BY_SOMEONE = "执行它的 gherkai 进程还在，或另一个 gherkai 命令正在处理它"
UNREADABLE_REMEDY = "settle-runs 与 status --wait 不改动这个 run 的记录，确认不需要之后可以手工移走这个 run 目录"
STAGING_HEADER = "暂存目录（建立 run 时中断留下的）"


class Holder:
    """测试用的锁持有者：收下建 run 交来的描述符，`release` 关掉它——锁随之放开，等于管这个 run 的进程已退出。"""

    def __init__(self) -> None:
        self.fds: list[int] = []

    def hold(self, fd: int) -> None:
        self.fds.append(fd)

    def release(self) -> None:
        while self.fds:
            os.close(self.fds.pop())


@pytest.fixture
def holders():
    made: list[Holder] = []
    yield made
    for h in made:
        h.release()


def _jobs(n: int) -> tuple[Job, ...]:
    return tuple(Job(scope_id=f"f.feature:{i}", scope_name=f"s{i}", engine="novaact", timeout_s=300.0,
                     scenarios=(Scenario(id=f"f.feature:{i}", name=f"s{i}", steps=(Step(index=0, keyword="Given", text="x"),)),))
                 for i in range(n))


def _create(root: Path, run_id: str, holders: list, *, deadline: datetime = FUTURE,
            statuses=(Status.RUNNING, Status.PENDING)) -> Holder:
    """用真实的 LocalRunStore 建一个 run（暂存、取锁、改名），把锁交给返回的持有者；运行态的 job 状态取 statuses（running 的带认领时刻）。"""
    holder = Holder()
    holders.append(holder)
    jobs = _jobs(len(statuses))
    meta = RunMeta(run_id=run_id, created_at="2030-01-01T00:00:00+00:00", jobs=jobs, deadline_at=instant_to_iso(deadline),
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)
    run_status = run_status_of(statuses)  # run 的状态只由 job 的状态算出（与写入口同一处取法）
    state = RunState(run_id=run_id, status=run_status, started_at="2030-01-01T00:00:00+00:00",
                     jobs={j.scope_id: JobState(j.scope_id, s, claimed_at="2030-01-01T00:00:01+00:00" if s is Status.RUNNING else None)
                           for j, s in zip(jobs, statuses)})
    LocalRunStore(root, lock_holder=holder).create_run(meta, state)
    return holder


# 按标准 JSON 读不成的运行态（ADR 0037 决策 7「读的一方」的「标准 JSON」条）：id →（在合法的运行态末尾的 `}` 之前接上的一段原样 JSON
# 文本，读不出的那一句里括号中的说明）。接上的是一个不认识的顶层键，run 级状态与各 job 照旧读得出；NaN 一类字面量说成不是合法的 JSON，
# 文法合法而读不成的三种（读成无穷的数字、不成对的代理项、超出可读范围的整数）照实说是哪一种
NON_STANDARD_STATE = {
    "nan": (', "later_key": NaN', "运行态不是合法的 JSON"),
    "infinity": (', "later_key": [Infinity]', "运行态不是合法的 JSON"),
    "negative-infinity": (', "later_key": -Infinity', "运行态不是合法的 JSON"),
    "nan-overridden-by-a-later-key": (', "later_key": NaN, "later_key": 1', "运行态不是合法的 JSON"),
    "overflowing-number": (', "later_key": 1e400', "运行态里有超出双精度浮点数范围的数字"),
    "lone-surrogate": (', "later_key": "\\ud800"', "运行态里有不成对的代理项"),
    "long-integer": (', "later_key": ' + "1" * 4301, "运行态里有位数超出可读范围的整数"),
}


def _append_to_state(root: Path, run_id: str, extra: str) -> None:
    """在这个 run 的 run_state.json 末尾的 `}` 之前接上 extra（原样的一段 JSON 文本）。"""
    path = root / run_id / "run_state.json"
    text = path.read_bytes().decode("utf-8").rstrip()
    assert text.endswith("}")
    path.write_text(text[:-1] + extra + "}", encoding="utf-8")


def _state(root: Path, run_id: str) -> RunState:
    """经本机 run store 的读取函数读回的运行态：只到模型这一层，落盘的记录多出或少了键读不出差别。本文件的用例比落盘的整份记录
    （`_record`）；`test_output_under_interrupts.py` 从这里导入它。"""
    return LocalRunStore(root).load_run_state(run_id)


def _record(root: Path, run_id: str):
    """这个 run 落盘的 run_state.json：取字节、按 UTF-8 严格解码，读成一份 JSON 文档（文件末尾没有换行），与写出的整份期望按确切类型比。"""
    return json_doc((root / run_id / "run_state.json").read_bytes().decode("utf-8"), end="")


# 记录写法的 UTC 时刻（`compose.now_iso`）
_INSTANT = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{6})?\+00:00"


def _between(lo: datetime, hi: datetime, prefix: str = ""):
    """真实子进程里取的墙钟时刻固定不了，按要素比：恰是 prefix 接一个记录写法的 UTC 时刻，且这个时刻落在 lo 与 hi 之间（测试进程在
    那一段之前与之后各读一次墙钟）。"""
    def within(text: str) -> bool:
        m = re.fullmatch(re.escape(prefix) + f"({_INSTANT})", text)
        return m is not None and lo <= datetime.fromisoformat(m.group(1)) <= hi
    return matching(f"<{prefix}{lo.isoformat()} 与 {hi.isoformat()} 之间的 UTC 时刻>", within)


def _row(out: str, key: str) -> list[str]:
    """人读表格里含 key 的那一行的各格（去掉框线与两侧空白）。"""
    line = next(ln for ln in out.splitlines() if key in ln)
    return [c.strip() for c in line.split("│")[1:-1]]


def _lock_state(path: Path) -> run_dir.LockState:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        return run_dir.try_lock(fd).state
    finally:
        os.close(fd)


def _staging(root: Path, tail: str) -> Path:
    path = root / f"{run_dir.STAGING_PREFIX}{tail}"
    path.mkdir(parents=True)
    return path


def _hold_dir(path: Path) -> int:
    """在 path 上另开一次、取排他锁并一直开着（像正在建 run 的一方或另一个清理方那样持有它）；返回描述符，由调用方关闭。"""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    assert run_dir.try_lock(fd).state is run_dir.LockState.ACQUIRED
    return fd


def _settle(*argv) -> Exit:
    """从命令行的 main 执行一次 `gherkai settle-runs <argv>`，取回整份出口。"""
    return cli_exit(["settle-runs", *argv])


NOW = datetime(2030, 1, 1, 0, 10, tzinfo=timezone.utc)
NOW_ISO = "2030-01-01T00:10:00+00:00"
RUN_TABLE = ["run_id", "处置", "原因"]
STAGING_TABLE = [STAGING_HEADER, "处置", "原因"]
JOB_TABLE = ["scope_id", "状态", "session"]
# 由本命令记为已结束的两种原因：（run 级说明，两个 job 的说明共用的开头）
EXITED = ("执行这个 run 的 gherkai 进程已退出（已记为已结束）", "执行这个 run 的 gherkai 进程已退出")
OVERDUE = ("已超过允许运行的时间（已记为已结束）", "这个 run 已超过允许运行的时间")
# 本机后端支持的文件系统，在不支持时的说明里列出
SUPPORTED_FILESYSTEMS = "macOS 支持 apfs；Linux 支持 ext4、tmpfs、overlay、xfs、btrfs、ext3"


@pytest.fixture
def clock(monkeypatch):
    """墙钟固定在 NOW：处置写下的结束时刻与显示里的 ended_at 由它定。"""
    monkeypatch.setattr(compose, "now", lambda: NOW)


def _settled_record(run_id: str, run_message: str, job_why: str, *, ended_at=NOW_ISO) -> dict:
    """`_create` 缺省建的 run（f.feature:0 执行中、f.feature:1 待执行）由本命令记为已结束之后落盘的整份 run_state.json：执行中的记
    aborted、待执行的记 skipped，各带说明；run_message 是 run 级说明，job_why 是两个 job 的说明共用的开头。没有值的键不落盘（skipped 的
    job 没有认领时刻），session_id 恒写。"""
    return {"run_id": run_id, "status": "aborted", "started_at": "2030-01-01T00:00:00+00:00", "ended_at": ended_at,
            "message": run_message, "claim_count": 0,
            "jobs": [{"scope_id": "f.feature:0", "status": "aborted", "session_id": None, "claimed_at": "2030-01-01T00:00:01+00:00",
                      "message": f"{job_why}，job 没有结果（已记为已结束）"},
                     {"scope_id": "f.feature:1", "status": "skipped", "session_id": None,
                      "message": f"{job_why}，job 没有启动（已记为已结束）"}]}


def _settled_lines(run_id: str, run_message: str, *, ended_at: str = NOW_ISO) -> list:
    """同上的 run，人读的 status 的整份标准输出（经 parse_output 读出）。"""
    return [f"run {run_id}: aborted", f"message={run_message}",
            Table(JOB_TABLE, [["f.feature:0", "aborted", "-"], ["f.feature:1", "skipped", "-"]]), f"ended_at={ended_at}"]


def _settled_document(root: Path, run_id: str, run_message: str, job_why: str) -> dict:
    """同上的 run，status --json 的整份文档。"""
    uri = (root.resolve() / run_id).as_uri()
    return {"run_id": run_id, "status": "aborted", "started_at": "2030-01-01T00:00:00+00:00", "ended_at": NOW_ISO,
            "message": run_message, "claim_count": 0,
            "jobs": [{"scope_id": "f.feature:0", "status": "aborted", "session_id": None, "claimed_at": "2030-01-01T00:00:01+00:00",
                      "message": f"{job_why}，job 没有结果（已记为已结束）"},
                     {"scope_id": "f.feature:1", "status": "skipped", "session_id": None,
                      "message": f"{job_why}，job 没有启动（已记为已结束）"}],
            "deadline_at": "2100-01-01T00:00:00+00:00",
            "artifacts": {"run_meta": f"{uri}/run_meta.json", "run_state": f"{uri}/run_state.json", "jobs_dir": f"{uri}/jobs",
                          "report_index": f"{uri}/index.html"}}


def _pointers(root: Path, run_id: str, *, report: bool = True) -> str:
    """查看命令显示终态的 run 之后写到标准错误的产物落点：一个空行，再是报告（report 为假时没有这一行）、运行元信息与判定明细。"""
    uri = (root.resolve() / run_id).as_uri()
    return ("\n" + (f"报告: {uri}/index.html\n" if report else "")
            + f"运行元信息: {uri}/run_meta.json、{uri}/run_state.json\n判定明细: {uri}/jobs\n")


def _settled_notice(run_id: str) -> str:
    """人读的 status --wait 因执行它的进程已退出而把 run 记为已结束时，写到标准错误的那一句。"""
    return f"本命令已把 run {run_id} 记为已结束：执行它的 gherkai 进程已退出。\n"


def _report_failure(root: Path, run_id: str) -> str:
    """报告的落点 manifest.json 被一个目录占着时报告写不进的原因（正则）：原子写把临时文件改名过去失败的系统报错。临时文件名里 8 位
    随机的部分由 mkstemp 取，输入固定不了，所以这一段按形态比。"""
    where = re.escape(str(root.resolve() / run_id))
    return (re.escape(f"读写这个 run 的记录或报告失败：[Errno {errno.EISDIR}] {os.strerror(errno.EISDIR)}: '")
            + rf"{where}/manifest\.json\.[a-z0-9_]{{8}}\.tmp' -> '{where}/manifest\.json'")


# ---- settle-runs：每一种 reason 的人读与机读输出、退出码 ----

def test_settle_runs_lists_every_local_reason_in_the_table_and_in_json(tmp_path, holders, monkeypatch, clock):
    """一个报告目录里：执行它的进程已退出的、还在的、被暂停且已过期限加 300 秒的、运行态损坏的、提交记录由别的版本写出的、run 目录在
    清单之外的文件系统上的，另有两个暂存目录（一个没人持有、一个被持有）。人读表格与 --json 的每一项、退出码 0；被处置的两个按说明表
    结束（末尾加「（已记为已结束）」）并生成了报告，跳过的记录字节不变；暂存目录一个删去、一个留下。run 表按 run_id 降序（列举次序）。
    别的版本写出的那一行另见 `test_settle_runs_table_states_both_numbers_for_a_local_run_written_in_another_format` 与
    `test_settle_runs_settles_a_same_format_run_beside_one_written_in_another_format`。"""
    root = tmp_path / "reports"
    exited, alive, paused, broken, other, nfs = (f"2030010{i}T000000Z-aaaaaa" for i in range(6, 0, -1))
    _create(root, exited, holders).release()
    _create(root, alive, holders)
    _create(root, paused, holders, deadline=PAST)
    _create(root, broken, holders).release()
    (root / broken / "run_state.json").write_text("{broken", encoding="utf-8")
    _create(root, other, holders).release()
    meta = json_doc((root / other / "run_meta.json").read_bytes().decode("utf-8"), end="").value
    meta.update(schema_version=RUN_RECORD_FORMAT_VERSION + 1, cli_version="9.9.0")
    (root / other / "run_meta.json").write_text(json.dumps(meta), encoding="utf-8")
    _create(root, nfs, holders).release()
    nfs_ino = os.stat(root / nfs).st_ino
    allowed = run_dir.ALLOWED_FILESYSTEMS[sys.platform][0]
    monkeypatch.setattr(run_dir, "filesystem_type", lambda fd: "nfs" if os.fstat(fd).st_ino == nfs_ino else allowed)
    leftover = _staging(root, "0123456789abcdef")
    busy = _staging(root, "fedcba9876543210")
    busy_fd = _hold_dir(busy)
    try:
        before = {rid: tree(root / rid) for rid in (alive, broken, other, nfs)}
        broken_error = "运行态不是合法的 JSON"  # 解析器的报错原文不进说明

        got = _settle("--report-dir", str(root))
        assert (got.code, parse_output(got.out), got.err) == (0, [
            Table(RUN_TABLE, [
                [exited, "已记为已结束", "执行它的 gherkai 进程已退出"],
                [alive, "跳过", f"{HELD_BY_SOMEONE}；{NOT_YET}"],
                [paused, "已记为已结束", "已超过允许运行的时间"],
                [broken, "跳过", f"运行状态记录读不出（{broken_error}）：{UNREADABLE_REMEDY}"],
                [other, "跳过", OTHER_FORMAT_REASONS["format-3"]],
                [nfs, "跳过", "run 目录所在的文件系统是 nfs，本机后端不支持，无法确认执行它的进程是否还在"]]),
            Table(STAGING_TABLE, [
                [leftover.name, "已删除", "-"],
                [busy.name, "跳过", "另一个 gherkai 进程正在使用它（正在建立 run，或另一个 settle-runs 正在处理）"]])], "")
        assert (_record(root, exited), _record(root, paused)) == (_settled_record(exited, *EXITED), _settled_record(paused, *OVERDUE))
        assert (root / exited / "index.html").is_file() and (root / paused / "index.html").is_file()
        assert {rid: tree(root / rid) for rid in before} == before
        assert not leftover.exists() and busy.is_dir()
        assert _lock_state(root / alive) is run_dir.LockState.HELD  # 跳过的那一个：处置方没有留着锁，持有者照旧

        # 同一个报告目录再执行一次 --json：已处置的两个不再出现（不再是未结束的 run），跳过的照旧跳过
        got = _settle("--report-dir", str(root), "--json")
        assert (got.code, json_doc(got.out), got.err) == (0, {
            "backend": "local", "report_dir": str(root.resolve()), "dry_run": False,
            "runs": [{"run_id": alive, "outcome": "skipped", "reason": "lock_held"},
                     {"run_id": broken, "outcome": "skipped", "reason": "unreadable"},
                     {"run_id": other, "outcome": "skipped", "reason": "other_version"},
                     {"run_id": nfs, "outcome": "skipped", "reason": "unsupported_filesystem"}],
            "staging_dirs": [{"name": busy.name, "outcome": "skipped", "reason": "held"}]}, "")
    finally:
        os.close(busy_fd)


@pytest.mark.parametrize("case", list(NON_STANDARD_STATE))
def test_settle_runs_skips_a_run_whose_state_is_not_standard_json(case, tmp_path, holders):
    """运行态按标准 JSON 读不成（执行它的进程已退出，其余照常时本该被处置）：与运行态损坏同一支，跳过、不处置，人读表格的原因列与
    --json 的 reason 都与损坏的运行态相同，退出码 0、标准错误为空，记录字节不变。人读输出恰是表头与这一行，--json 比整份文档。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders, deadline=PAST).release()
    extra, why = NON_STANDARD_STATE[case]
    _append_to_state(root, run_id, extra)
    before = tree(root / run_id)
    got = _settle("--report-dir", str(root))
    assert (got.code, parse_output(got.out), got.err) == (
        0, [Table(RUN_TABLE, [[run_id, "跳过", f"运行状态记录读不出（{why}）：{UNREADABLE_REMEDY}"]])], "")
    got = _settle("--report-dir", str(root), "--json")
    assert (got.code, json_doc(got.out), got.err) == (0, {
        "backend": "local", "report_dir": str(root.resolve()), "dry_run": False,
        "runs": [{"run_id": run_id, "outcome": "skipped", "reason": "unreadable"}], "staging_dirs": []}, "")
    assert tree(root / run_id) == before


def _in_another_format(root: Path, run_id: str, header: str) -> None:
    """把这个 run 的 run_meta.json 头改成别的格式写出的形态：format-3 与 format-1 的记录格式版本为 3 与 1（比本机的 2 高与低）、写出版本
    为 9.9.0；neither-key 两项都删去（记录格式版本读作 0）。"""
    path = root / run_id / "run_meta.json"
    meta = json_doc(path.read_bytes().decode("utf-8"), end="").value
    if header in ("format-3", "format-1"):
        meta.update(schema_version=int(header[-1]), cli_version="9.9.0")
    else:
        assert header == "neither-key", header
        del meta["schema_version"], meta["cli_version"]
    path.write_text(json.dumps(meta), encoding="utf-8")


# settle-runs 人读的原因列对别的格式写出的 run 给的那一句（ADR 0037 决策 7「说明的要点」表「settle-runs 的原因列」一行），按头的形态：
# 陈述两边的号与写出版本，不加固定话；比本机低的号不给升级或重新提交的建议，缺号读作 0、写出版本未知。两个后端同一句
OTHER_FORMAT_REASONS = {
    "format-3": "记录格式版本 3（由 gherkai 9.9.0 写出），本机是 2；没有改动它",
    "format-1": "记录格式版本 1（由 gherkai 9.9.0 写出），本机是 2；没有改动它",
    "neither-key": "记录格式版本 0（由 gherkai 未知写出），本机是 2；没有改动它",
}


@pytest.mark.parametrize("dry_run", [False, True], ids=["settle", "dry-run"])
def test_settle_runs_given_a_local_run_written_in_another_format_skips_it(dry_run, tmp_path, holders):
    """报告目录里一个记录格式版本为 3、写出版本为 9.9.0、执行它的进程已退出的未结束 run（按本格式读本该被处置；ADR 0037 决策 7「各入口比
    什么」表 settle-runs 一行）。给出它的标识：settle-runs <run> --json 以退出码 0 结束、标准错误为空，标准输出整份是本机后端的落点与一项
    skipped、other_version，这一项不另加键（同一决策「--json 下」一段），给了 run 标识所以没有暂存目录一项；带 --dry-run 时只有 dry_run
    为真。文档按值连同类型比（dry_run 是布尔值）。run 目录里的文件一个字节都不变。期望值照 ADR 手写。"""
    root = tmp_path / "reports"
    rid = "20300101T000001Z-aaaaaa"
    _create(root, rid, holders).release()
    _in_another_format(root, rid, "format-3")
    before = tree(root / rid)
    got = cli_exit(["settle-runs", rid, "--report-dir", str(root), "--json", *(["--dry-run"] if dry_run else [])])
    assert (got.code, json_doc(got.out), got.err, tree(root / rid)) == (0, {
        "backend": "local", "report_dir": str(root.resolve()), "dry_run": dry_run,
        "runs": [{"run_id": rid, "outcome": "skipped", "reason": "other_version"}]}, "", before)


@pytest.mark.parametrize("dry_run", [False, True], ids=["settle", "dry-run"])
@pytest.mark.parametrize("given", [True, False], ids=["given-run-id", "listing"])
@pytest.mark.parametrize("header", list(OTHER_FORMAT_REASONS))
def test_settle_runs_table_states_both_numbers_for_a_local_run_written_in_another_format(header, given, dry_run, tmp_path,
                                                                                         holders):
    """报告目录里只有一个执行它的进程已退出的未结束 run（按本格式读本该被处置），它的头的记录格式版本为 3 或 1、写出版本为 9.9.0，或两项
    都没有（号读作 0、写出版本未知）：给出它的标识与不给、带与不带 --dry-run，settle-runs（人读）都以退出码 0 结束、标准错误为空，标准输出
    恰是一张表，表头 run_id、处置、原因，一行是这个 run、跳过与 `OTHER_FORMAT_REASONS` 里的那一句（与云端同一句）。run 目录里的文件一个
    字节都不变。期望值照 ADR 手写。"""
    root = tmp_path / "reports"
    rid = "20300101T000001Z-aaaaaa"
    _create(root, rid, holders).release()
    _in_another_format(root, rid, header)
    before = tree(root / rid)
    got = cli_exit(["settle-runs", *([rid] if given else []), "--report-dir", str(root),
                            *(["--dry-run"] if dry_run else [])])
    assert (got.code, parse_output(got.out), got.err) == (
        0, [Table(["run_id", "处置", "原因"], [[rid, "跳过", OTHER_FORMAT_REASONS[header]]])], "")
    assert tree(root / rid) == before


@pytest.mark.parametrize("form", ["json", "text"])
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "settle"])
@pytest.mark.parametrize("order", ["other-listed-last", "other-listed-first"])
def test_settle_runs_settles_a_same_format_run_beside_one_written_in_another_format(order, dry_run, form, tmp_path,
                                                                                    holders):
    """报告目录里两个未结束、执行它的进程都已退出的 run：A 由本格式写出，B 的记录格式版本为 3、写出版本为 9.9.0；列举按 run_id 降序，
    两种次序都核（B 在 A 之后、B 在 A 之前：别的格式那一行之后的 run 同样照常处置）。不给 run 标识（ADR 0054 决策八「settle-runs」一条）：
    退出码 0、标准错误为空。--json 的标准输出整份里 A 给 would_settle（--dry-run）或 settled 并带 report_written 为真，reason 都是
    advancer_exited，B 给 skipped、other_version，另有空的暂存目录一项，按值连同类型比；人读的标准输出恰是一张表，按列举次序 A 一行是
    处置与「执行它的 gherkai 进程已退出」，B 一行是跳过与陈述两边的号的那一句。B 的 run 目录里的文件一个字节都不变。期望值照 ADR 手写。"""
    root = tmp_path / "reports"
    high, low = "20300102T000000Z-aaaaaa", "20300101T000000Z-aaaaaa"
    a, b = (high, low) if order == "other-listed-last" else (low, high)
    _create(root, a, holders).release()
    _create(root, b, holders).release()
    _in_another_format(root, b, "format-3")
    before = tree(root / b)
    got = cli_exit(["settle-runs", "--report-dir", str(root), *(["--json"] if form == "json" else []),
                            *(["--dry-run"] if dry_run else [])])
    if form == "json":
        items = {a: {"run_id": a, "outcome": "would_settle", "reason": "advancer_exited"} if dry_run else
                    {"run_id": a, "outcome": "settled", "reason": "advancer_exited", "report_written": True},
                 b: {"run_id": b, "outcome": "skipped", "reason": "other_version"}}
        assert (got.code, json_doc(got.out), got.err) == (0, {
            "backend": "local", "report_dir": str(root.resolve()), "dry_run": dry_run,
            "runs": [items[high], items[low]], "staging_dirs": []}, "")
    else:
        rows = {a: [a, "会记为已结束（--dry-run，没有改动）" if dry_run else "已记为已结束", "执行它的 gherkai 进程已退出"],
                b: [b, "跳过", OTHER_FORMAT_REASONS["format-3"]]}
        assert (got.code, parse_output(got.out), got.err) == (0, [Table(["run_id", "处置", "原因"], [rows[high], rows[low]])], "")
    assert tree(root / b) == before


def test_settle_runs_json_reports_settled_runs_with_report_written(tmp_path, holders, clock):
    """--json 的 settled 项带 report_written：生成了报告为 true；提交记录不存在的 run 只凭锁处置、没有报告，为 false，原因作为诊断写在
    标准错误（不打回溯）。只看不写（--dry-run）的结果不带这个键。人读输出在「处置」一栏说明，见下一条。"""
    root = tmp_path / "reports"
    kept, bare = "20300102T000000Z-aaaaaa", "20300101T000000Z-aaaaaa"
    _create(root, kept, holders).release()
    _create(root, bare, holders).release()
    (root / bare / "run_meta.json").unlink()
    got = _settle("--report-dir", str(root), "--json", "--dry-run")
    assert (got.code, json_doc(got.out), got.err) == (0, _local_settle_document(root, [
        {"run_id": kept, "outcome": "would_settle", "reason": "advancer_exited"},
        {"run_id": bare, "outcome": "would_settle", "reason": "advancer_exited"}], dry_run=True, listed=True), "")
    got = _settle("--report-dir", str(root), "--json")
    assert (got.code, json_doc(got.out), got.err) == (0, _local_settle_document(root, [
        {"run_id": kept, "outcome": "settled", "reason": "advancer_exited", "report_written": True},
        {"run_id": bare, "outcome": "settled", "reason": "advancer_exited", "report_written": False}], listed=True),
        f"本命令已把 run {bare} 记为已结束，报告没有生成：这个 run 的提交记录不存在，报告要按提交记录列出各个 job。\n")
    assert (root / kept / "index.html").is_file()
    assert not (root / bare / "index.html").exists()
    assert _record(root, bare) == _settled_record(bare, *EXITED)


# 读不成的判定明细（ADR 0037 决策 7「读的一方」的「标准 JSON」条）：id →（由一份合约定的明细文本（以 `}` 结束）得出存下的字节，报告没有
# 生成时说明里的那一句）。不是 UTF-8 编码的文本、文法不对或带 NaN 一类字面量的，都不带解码器与解析器的原话；文法合法而读不成的三种照实说
# 是哪一种。本机与云端（`test_settle_cloud`）用同一张表
_NON_STANDARD_DETAIL_SAID = {
    "not-utf-8": (lambda text: b"\xff\xfe" + text.encode("utf-8"), "判定明细不是 UTF-8 编码的文本"),
    "broken": (lambda text: text[:-1].encode("utf-8"), "判定明细不是合法的 JSON"),
    "nan": (lambda text: (text[:-1] + ', "later_key": NaN}').encode("utf-8"), "判定明细不是合法的 JSON"),
    "overflowing-number": (lambda text: (text[:-1] + ', "later_key": 1e400}').encode("utf-8"),
                           "判定明细里有超出双精度浮点数范围的数字"),
    "lone-surrogate": (lambda text: (text[:-1] + ', "later_key": "\\ud800"}').encode("utf-8"), "判定明细里有不成对的代理项"),
    "long-integer": (lambda text: (text[:-1] + ', "later_key": ' + "1" * 4301 + "}").encode("utf-8"),
                     "判定明细里有位数超出可读范围的整数"),
}


@pytest.mark.parametrize("case", list(_NON_STANDARD_DETAIL_SAID))
def test_settle_runs_says_which_kind_when_a_named_detail_cannot_be_read(tmp_path, holders, case):
    """执行它的进程已退出的 run，一个 job 已结束、点名的那一份判定明细读不成（不是 UTF-8 编码的文本，或按标准 JSON 读不成）：处置照样
    写成，报告没有生成，说明照实写是哪一种（ADR 0037 决策 7「读的一方」的「标准 JSON」条）。--json 的标准错误恰是那一句，结果里
    report_written 为 false。"""
    from gherkai_core.model import JobResult
    from gherkai_core.serialize import job_result_to_dict

    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    holder = Holder()
    holders.append(holder)
    jobs = _jobs(2)
    meta = RunMeta(run_id=run_id, created_at="2030-01-01T00:00:00+00:00", jobs=jobs, deadline_at=instant_to_iso(FUTURE),
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)
    state = RunState(run_id=run_id, status=Status.RUNNING, started_at="2030-01-01T00:00:00+00:00", jobs={
        jobs[0].scope_id: JobState(jobs[0].scope_id, Status.PASSED, claimed_at="2030-01-01T00:00:01+00:00",
                                   result_id="0123456789abcdef"),
        jobs[1].scope_id: JobState(jobs[1].scope_id, Status.RUNNING, claimed_at="2030-01-01T00:00:01+00:00")})
    LocalRunStore(root, lock_holder=holder).create_run(meta, state)
    holder.release()
    write, said = _NON_STANDARD_DETAIL_SAID[case]
    detail = root / run_id / "jobs" / "0123456789abcdef.json"
    detail.parent.mkdir()
    detail.write_bytes(write(json.dumps(job_result_to_dict(JobResult(job=jobs[0], status=Status.PASSED)))))
    got = _settle(run_id, "--report-dir", str(root), "--json")
    assert (got.code, json_doc(got.out), got.err) == (0, _local_settle_document(root, [
        {"run_id": run_id, "outcome": "settled", "reason": "advancer_exited", "report_written": False}]),
        f"本命令已把 run {run_id} 记为已结束，报告没有生成：这个 run 的记录读不出：{said}。\n")


def test_settle_runs_without_a_report_says_so_in_the_outcome_column(tmp_path, holders):
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()
    (root / run_id / "run_meta.json").unlink()
    got = _settle(run_id, "--report-dir", str(root))
    assert (got.code, parse_output(got.out), got.err) == (0, [Table(RUN_TABLE, [
        [run_id, "已记为已结束，报告没有生成：这个 run 的提交记录不存在，报告要按提交记录列出各个 job", "执行它的 gherkai 进程已退出"]])], "")


def test_settle_runs_dry_run_changes_nothing_and_releases_what_it_tried(tmp_path, holders):
    """--dry-run 只判断、不写：会被处置的给 would_settle，记录字节不变、没有报告，拿到的锁随即放开（另开一次即拿得到）；会删除的暂存目录
    给 would_remove、仍在。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()
    leftover = _staging(root, "0123456789abcdef")
    before = tree(root / run_id)
    got = _settle("--report-dir", str(root), "--dry-run")
    assert (got.code, parse_output(got.out), got.err) == (0, [
        Table(RUN_TABLE, [[run_id, "会记为已结束（--dry-run，没有改动）", "执行它的 gherkai 进程已退出"]]),
        Table(STAGING_TABLE, [[leftover.name, "会删除（--dry-run，没有改动）", "-"]])], "")
    assert tree(root / run_id) == before and leftover.is_dir()
    assert _lock_state(root / run_id) is run_dir.LockState.ACQUIRED and _lock_state(leftover) is run_dir.LockState.ACQUIRED
    got = _settle("--report-dir", str(root), "--dry-run", "--json")
    assert (got.code, json_doc(got.out), got.err) == (0, {
        "backend": "local", "report_dir": str(root.resolve()), "dry_run": True,
        "runs": [{"run_id": run_id, "outcome": "would_settle", "reason": "advancer_exited"}],
        "staging_dirs": [{"name": leftover.name, "outcome": "would_remove", "reason": None}]}, "")


def test_settle_runs_names_a_lock_that_cannot_be_taken(tmp_path, holders, monkeypatch):
    """试拿锁出错且不是「已被持有」（这里把不阻塞的 flock 换成得到 ENOLCK 的替身，阻塞的短锁照常）：期限没到即 undetermined，说明里带
    原错误；暂存目录记 lock_unavailable。已过期限加 300 秒的照常按期限处置。"""
    import fcntl

    real_flock = fcntl.flock

    def flock(fd, op):
        if op & fcntl.LOCK_NB:
            raise OSError(errno.ENOLCK, os.strerror(errno.ENOLCK))
        return real_flock(fd, op)

    root = tmp_path / "reports"
    _create(root, "20300102T000000Z-aaaaaa", holders)
    _create(root, "20300101T000000Z-aaaaaa", holders, deadline=PAST)
    leftover = _staging(root, "0123456789abcdef")
    monkeypatch.setattr(fcntl, "flock", flock)
    got = _settle("--report-dir", str(root))
    assert (got.code, parse_output(got.out), got.err) == (0, [
        Table(RUN_TABLE, [
            ["20300102T000000Z-aaaaaa", "跳过",
             f"无法确认执行它的进程是否还在（在 run 目录上加锁失败：{os.strerror(errno.ENOLCK)}），也{NOT_YET}"],
            ["20300101T000000Z-aaaaaa", "已记为已结束", "已超过允许运行的时间"]]),
        Table(STAGING_TABLE, [[leftover.name, "跳过", f"加锁失败：{os.strerror(errno.ENOLCK)}"]])], "")
    assert leftover.is_dir()
    got = _settle("--report-dir", str(root), "--json")
    assert (got.code, json_doc(got.out), got.err) == (0, {
        "backend": "local", "report_dir": str(root.resolve()), "dry_run": False,
        "runs": [{"run_id": "20300102T000000Z-aaaaaa", "outcome": "skipped", "reason": "undetermined"}],
        "staging_dirs": [{"name": leftover.name, "outcome": "skipped", "reason": "lock_unavailable"}]}, "")


def test_settle_runs_lock_held_without_a_readable_definition(tmp_path, holders):
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders)
    (root / run_id / "run_meta.json").write_text("{", encoding="utf-8")
    got = _settle(run_id, "--report-dir", str(root))
    assert (got.code, parse_output(got.out), got.err) == (0, [Table(RUN_TABLE, [
        [run_id, "跳过", f"{HELD_BY_SOMEONE}；提交记录不完整或形态不对，不知道它允许运行到什么时候"]])], "")


# 按标准 JSON 读不成的提交记录（run_meta.json）：id → 在末尾的 `}` 之前接上的一段原样 JSON 文本，接上的是一个不认识的顶层键
NON_STANDARD_DEFINITION = {
    "nan": ', "later_key": NaN',
    "lone-surrogate": ', "later_key": "\\ud800"',
    "long-integer": ', "later_key": ' + "1" * 4301,
}


@pytest.mark.parametrize("case", list(NON_STANDARD_DEFINITION))
def test_a_definition_that_is_not_standard_json_is_read_as_malformed_by_settle_runs_and_status(case, tmp_path, holders):
    """提交记录按标准 JSON 读不成（ADR 0037 决策 7「读的一方」的「标准 JSON」条）：与提交记录形态不对同一支。持有者还在时 settle-runs
    跳过它（退出码 0、标准错误为空，人读输出恰是表头与这一行），原因列说不知道它允许运行到什么时候；status 与 status --json 以退出码 2
    结束、标准输出为空、标准错误恰是不能显示它的那一句。记录字节不变。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders)
    path = root / run_id / "run_meta.json"
    text = path.read_bytes().decode("utf-8").rstrip()
    path.write_text(text[:-1] + NON_STANDARD_DEFINITION[case] + "}", encoding="utf-8")
    before = tree(root / run_id)
    got = _settle(run_id, "--report-dir", str(root))
    assert (got.code, parse_output(got.out), got.err) == (0, [Table(RUN_TABLE, [
        [run_id, "跳过", f"{HELD_BY_SOMEONE}；提交记录不完整或形态不对，不知道它允许运行到什么时候"]])], "")
    for flags in ((), ("--json",)):
        assert _status(run_id, "--report-dir", str(root), *flags) == Exit(
            2, "", f"run {run_id} 的提交记录不完整或形态不对，本命令不能显示它。\n"), flags
    assert tree(root / run_id) == before


def test_settle_runs_leaves_out_a_run_removed_after_listing_and_goes_on(tmp_path, holders, monkeypatch):
    """列举之后、处置之前被删去的 run 略过：不出现在结果里，也不中止其余的处理（其余的照常处置，暂存目录照常清理），退出码 0。"""
    import shutil

    from gherkai_runtime import settle

    root = tmp_path / "reports"
    first, removed, last = "20300103T000000Z-aaaaaa", "20300102T000000Z-aaaaaa", "20300101T000000Z-aaaaaa"
    for rid in (first, removed, last):
        _create(root, rid, holders).release()
    leftover = _staging(root, "0123456789abcdef")
    real_listing = settle.unfinished_run_ids

    def listing_then_remove(target):
        ids = real_listing(target)
        shutil.rmtree(root / removed)
        return ids

    monkeypatch.setattr(settle, "unfinished_run_ids", listing_then_remove)
    got = _settle("--report-dir", str(root), "--json")
    assert (got.code, json_doc(got.out), got.err) == (0, {
        "backend": "local", "report_dir": str(root.resolve()), "dry_run": False,
        "runs": [{"run_id": first, "outcome": "settled", "reason": "advancer_exited", "report_written": True},
                 {"run_id": last, "outcome": "settled", "reason": "advancer_exited", "report_written": True}],
        "staging_dirs": [{"name": leftover.name, "outcome": "removed", "reason": None}]}, "")
    assert not (root / removed).exists() and not leftover.exists()


def test_settle_runs_cleans_only_staging_directories_in_name_order(tmp_path, holders):
    """清理只认暂存目录：按名字升序逐个处理；以暂存目录的形态命名的文件、以前缀起名而形态不符的目录不出现在结果里、原样留着，run 目录
    不当作暂存目录。只看不删的一次给出「会删除」、什么都不删，随后真删的一次照样拿得到锁、删去。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders, statuses=(Status.PASSED,)).release()
    later = _staging(root, "fedcba9876543210")
    earlier = _staging(root, "0123456789abcdef")
    (root / f"{run_dir.STAGING_PREFIX}{'1' * 16}").write_text("x", encoding="utf-8")
    user_named = _staging(root, "user-named")
    got = _settle("--report-dir", str(root), "--dry-run", "--json")
    assert (got.code, json_doc(got.out), got.err) == (0, {
        "backend": "local", "report_dir": str(root.resolve()), "dry_run": True, "runs": [],
        "staging_dirs": [{"name": earlier.name, "outcome": "would_remove", "reason": None},
                         {"name": later.name, "outcome": "would_remove", "reason": None}]}, "")
    assert earlier.is_dir() and later.is_dir()
    got = _settle("--report-dir", str(root), "--json")
    assert (got.code, json_doc(got.out), got.err) == (0, {
        "backend": "local", "report_dir": str(root.resolve()), "dry_run": False, "runs": [],
        "staging_dirs": [{"name": earlier.name, "outcome": "removed", "reason": None},
                         {"name": later.name, "outcome": "removed", "reason": None}]}, "")
    # 只比报告目录的第一层：run 目录里的内容不在这条用例之内
    assert {name: entry for name, entry in tree(root).items() if "/" not in name} == {
        ".": Dir(), run_id: Dir(), ".gherkai-creating-1111111111111111": File(b"x"), ".gherkai-creating-user-named": Dir()}


def test_settle_runs_given_a_finished_run_skips_it_as_already_finished(tmp_path, holders):
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders, statuses=(Status.PASSED,)).release()
    before = tree(root / run_id)
    got = _settle(run_id, "--report-dir", str(root), "--json")
    assert (got.code, json_doc(got.out), got.err) == (0, {
        "backend": "local", "report_dir": str(root.resolve()), "dry_run": False,
        "runs": [{"run_id": run_id, "outcome": "skipped", "reason": "already_finished"}]}, "")
    got = _settle(run_id, "--report-dir", str(root))
    assert (got.code, parse_output(got.out), got.err) == (0, [Table(RUN_TABLE, [[run_id, "跳过", "已结束"]])], "")
    assert tree(root / run_id) == before


# 对已结束的 run 的运行态的改动：run 级状态之外的部分坏了（作用于解析出的 run_state.json）
_REST_DAMAGE = {
    "job-status-unknown": lambda d: d["jobs"][0].update(status="queued"),
    "without-jobs": lambda d: d.pop("jobs"),
    "jobs-not-a-container": lambda d: d.update(jobs="坏了"),
    "claim-count-not-an-integer": lambda d: d.update(claim_count="many"),
}
# 上面几种改法下按本格式完整解析时括号里的那一句：jobs 缺失或不是列表时与公共部分对 jobs 读不出的是同一句；job 的状态不是认得的取值时
# 点名这个 job
_REST_DAMAGE_WHY = {
    "job-status-unknown": "运行态里 job f.feature:0 的状态缺失或不是认得的状态值",
    "without-jobs": "job 清单缺失或形态不对",
    "jobs-not-a-container": "job 清单缺失或形态不对",
    "claim-count-not-an-integer": "运行态的 claim_count 须为整数",
}


def _finished_with_a_damaged_rest(root: Path, holders: list, damage: str) -> str:
    """建一个已结束（failed）的 run，再按 damage 改坏它的运行态里 run 级状态之外的部分；返回 run 标识。"""
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders, statuses=(Status.FAILED, Status.PASSED)).release()
    path = root / run_id / "run_state.json"
    d = json_doc(path.read_bytes().decode("utf-8"), end="").value
    _REST_DAMAGE[damage](d)
    path.write_text(json.dumps(d), encoding="utf-8")
    return run_id


def _ended_with_a_damaged_rest(root: Path, holders: list, damage: str) -> str:
    """建一个 run，执行它的进程退出之后由结束写记为已结束（aborted），再按 damage 改坏它的运行态里 run 级状态之外的部分；返回 run 标识。"""
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()
    assert LocalRunStore(root).end_run(run_id, RUN_ENDINGS["settle-advancer-exited"],
                                       ended_at="2030-01-01T00:10:00+00:00") is True
    path = root / run_id / "run_state.json"
    d = json_doc(path.read_bytes().decode("utf-8"), end="").value
    _REST_DAMAGE[damage](d)
    path.write_text(json.dumps(d), encoding="utf-8")
    return run_id


def _local_settle_document(root: Path, runs: list, *, dry_run: bool = False, listed: bool = False) -> dict:
    """本机 settle-runs --json 的整份文档：runs 是各项；不给 run 标识（listed）时另带空的暂存目录清单。"""
    doc = {"backend": "local", "report_dir": str(root.resolve()), "dry_run": dry_run, "runs": runs}
    return {**doc, "staging_dirs": []} if listed else doc


def _given_run_opens(run_id: str) -> list:
    """给出 run 标识的一次处置在报告目录之下的全部打开：报告目录本身两次，再各读一次提交记录与运行态；run 目录本身没有打开，即没有做
    边界检查与试拿。"""
    return [FileOp("opendir", ".", "O_RDONLY"), FileOp("opendir", ".", "O_RDONLY"), FileOp("open", f"{run_id}/run_meta.json", "O_RDONLY"),
            FileOp("open", f"{run_id}/run_state.json", "O_RDONLY")]


@pytest.mark.parametrize("flags", [[], ["--dry-run"], ["--json"], ["--dry-run", "--json"]],
                         ids=["text", "dry-run", "json", "dry-run-json"])
@pytest.mark.parametrize("damage", list(_REST_DAMAGE))
def test_settle_runs_given_a_finished_run_whose_rest_cannot_be_parsed_skips_it_as_already_finished(damage, flags, tmp_path,
                                                                                                   holders):
    """run 级状态已是终态（由结束写记为 aborted）、其余部分解析不了（ADR 0054 决策六末条）：给出 run 标识时人读与 --dry-run 的标准输出
    是一张表，只有表头与这个 run 的一行「跳过 / 已结束」，--json 的整份文档里它的原因是 already_finished；都以退出码 0 结束、标准错误为空，
    不说记录读不出。这次处置运行态文件恰好打开一次，run 目录没有打开（没有边界检查与试拿）；记录字节不变。"""
    root = tmp_path / "reports"
    run_id = _ended_with_a_damaged_rest(root, holders, damage)
    before = tree(root / run_id)
    with file_ops(root) as opens:
        got = cli_exit(["settle-runs", run_id, "--report-dir", str(root), *flags])
    if "--json" in flags:
        runs = [{"run_id": run_id, "outcome": "skipped", "reason": "already_finished"}]
        assert (got.code, json_doc(got.out), got.err) == (0, _local_settle_document(root, runs, dry_run="--dry-run" in flags), "")
    else:
        assert (got.code, parse_output(got.out), got.err) == (
            0, [Table(["run_id", "处置", "原因"], [[run_id, "跳过", "已结束"]])], "")
    assert opens == _given_run_opens(run_id)
    assert tree(root / run_id) == before


@pytest.mark.parametrize("damage", list(_REST_DAMAGE))
def test_settle_runs_without_a_run_id_leaves_out_a_finished_run_whose_rest_cannot_be_parsed(damage, tmp_path, holders):
    """不给 run 标识：run 级状态已是终态（aborted）、其余部分解析不了的 run 不在处置范围里，与给出它时得已结束是同一条判断；--json 以
    退出码 0 结束、标准错误为空，整份文档的 runs 与暂存目录清单都为空；记录字节不变。"""
    root = tmp_path / "reports"
    run_id = _ended_with_a_damaged_rest(root, holders, damage)
    before = tree(root / run_id)
    got = cli_exit(["settle-runs", "--report-dir", str(root), "--json"])
    assert (got.code, json_doc(got.out), got.err) == (0, _local_settle_document(root, [], listed=True), "")
    assert tree(root / run_id) == before


# 不给 run 标识时列举到、以 unreadable 出现的两种运行态（作用于解析出的 run_state.json）：run 未结束而 jobs 不是列表，run 级状态不是
# 认得的取值
_LISTED_AS_UNREADABLE = {
    "running-jobs-not-a-container": lambda d: d.update(jobs="坏了"),
    "run-status-cancelled": lambda d: d.update(status="cancelled"),
}


@pytest.mark.parametrize("damage", list(_LISTED_AS_UNREADABLE))
def test_settle_runs_without_a_run_id_lists_a_run_it_cannot_read_as_unreadable(damage, tmp_path, holders):
    """不给 run 标识：run 未结束（running）而 jobs 为字符串「坏了」，或 run 级状态为 "cancelled"：这个 run 在处置范围里，--json 以退出码
    0 结束、标准错误为空，整份文档的 runs 只有它一项、原因是 unreadable，暂存目录清单为空；记录字节不变。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()
    path = root / run_id / "run_state.json"
    d = json_doc(path.read_bytes().decode("utf-8"), end="").value
    _LISTED_AS_UNREADABLE[damage](d)
    path.write_text(json.dumps(d), encoding="utf-8")
    before = tree(root / run_id)
    got = cli_exit(["settle-runs", "--report-dir", str(root), "--json"])
    runs = [{"run_id": run_id, "outcome": "skipped", "reason": "unreadable"}]
    assert (got.code, json_doc(got.out), got.err) == (0, _local_settle_document(root, runs, listed=True), "")
    assert tree(root / run_id) == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root 不受文件权限限制")
@pytest.mark.parametrize("finished", [True, False], ids=["finished", "unfinished"])
def test_settle_runs_whose_definition_cannot_be_read_decides_a_damaged_run_by_its_run_status(finished, tmp_path,
                                                                                             holders):
    """读提交记录本身失败（run_meta.json 没有读权限），运行态里 job f.feature:0 的状态为 queued（ADR 0054 决策八「处置的次序」）：运行态
    已结束（aborted）时 settle-runs <id> --json 以退出码 0 结束、标准错误为空，它的原因是 already_finished；运行态未结束（running）时
    settle-runs <id> 按读写记录失败以退出码 2 结束、标准输出为空，标准错误说读写这个 run 的记录失败（系统的报错原文）、没有改动任何
    记录、请检查报告目录的读写权限。两种都只打开一次运行态文件，记录字节不变。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()
    if finished:
        assert LocalRunStore(root).end_run(run_id, RUN_ENDINGS["settle-advancer-exited"],
                                           ended_at="2030-01-01T00:10:00+00:00") is True
    path = root / run_id / "run_state.json"
    d = json_doc(path.read_bytes().decode("utf-8"), end="").value
    d["jobs"][0]["status"] = "queued"
    path.write_text(json.dumps(d), encoding="utf-8")
    before = tree(root / run_id)
    meta = root.resolve() / run_id / "run_meta.json"
    denied = f"[Errno {errno.EACCES}] {os.strerror(errno.EACCES)}: '{meta}'"  # 系统对这个文件给出的报错原文
    meta.chmod(0)
    try:
        assert outcome(meta.read_bytes) == Raised(PermissionError, denied)  # 前提：这个文件确实读不了
        with file_ops(root) as opens:
            got = cli_exit(["settle-runs", run_id, "--report-dir", str(root), *(["--json"] if finished else [])])
    finally:
        meta.chmod(0o644)
    if finished:
        runs = [{"run_id": run_id, "outcome": "skipped", "reason": "already_finished"}]
        assert (got.code, json_doc(got.out), got.err) == (0, _local_settle_document(root, runs), "")
    else:
        assert got == Exit(2, "", f"读写 run {run_id} 的记录失败：{denied}。没有改动任何记录；请检查报告目录 {root.resolve()} 的"
                                  f"读写权限后重新执行。\n")
    assert opens == _given_run_opens(run_id)
    assert tree(root / run_id) == before


@pytest.mark.parametrize("entry", ["settle-runs", "status-wait", "status-wait-json"])
def test_a_report_that_cannot_be_written_is_said_once_without_a_traceback(entry, tmp_path, holders, clock):
    """处置写成之后报告写不进（报告的落点被一个目录占着）：处置照样算写成，两个入口都说明已记为已结束、报告没有生成及原因，不打回溯，
    status --wait 不给报告那一行；status --wait --json 照常给出 JSON 文档，报告没有生成及其原因是诊断、写到标准错误；--json 的
    report_written 为 false。原因里临时文件名的随机部分按形态比（`_report_failure`），其余整份比。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()
    (root / run_id / "manifest.json").mkdir()
    failure = _report_failure(root, run_id)
    if entry == "settle-runs":
        got = _settle("--report-dir", str(root))
        assert typed((got.code, parse_output(got.out), got.err)) == (0, [Table(RUN_TABLE, [
            [run_id, matching_text(re.escape("已记为已结束，报告没有生成：") + failure), "执行它的 gherkai 进程已退出"]])], "")
    elif entry == "status-wait-json":
        got = _status(run_id, "--report-dir", str(root), "--wait", "--json")
        assert typed((got.code, json_doc(got.out), got.err)) == (
            1, _settled_document(root, run_id, *EXITED),
            matching_text(re.escape(f"本命令已把 run {run_id} 记为已结束，报告没有生成：") + failure + re.escape("。\n")))
    else:
        got = _status(run_id, "--report-dir", str(root), "--wait")
        assert typed((got.code, parse_output(got.out), got.err)) == (1, _settled_lines(run_id, EXITED[0]), matching_text(
            re.escape(f"本命令已把 run {run_id} 记为已结束：执行它的 gherkai 进程已退出；报告没有生成：") + failure
            + re.escape("。\n" + _pointers(root, run_id, report=False))))
    assert _record(root, run_id) == _settled_record(run_id, *EXITED)
    assert not (root / run_id / "index.html").exists()


# ---- settle-runs：以 2 结束的几种、报告目录不存在 ----

@pytest.mark.parametrize("name", ["20300101T000000Z-nonexist", ".gherkai-creating-0123456789abcdef", "", "a/b"],
                         ids=["missing", "staging-name", "empty", "with-slash"])
def test_settle_runs_given_a_run_that_does_not_exist_exits_2(name, tmp_path, holders):
    """给出的 run 不存在（含暂存目录的名字与不合名字规则的标识）：「未找到 run」那一句、退出码 2、标准输出为空，什么都不动。"""
    root = tmp_path / "reports"
    _create(root, "20300101T000000Z-aaaaaa", holders).release()
    staging = _staging(root, "0123456789abcdef")
    before = tree(root)
    assert _settle(name, "--report-dir", str(root), "--json") == Exit(
        2, "", f"未找到 run：{name}（--report-dir 是否与产生这个 run 的 run 或 submit 一致？）\n")
    assert staging.is_dir() and tree(root) == before


def test_settle_runs_on_a_report_dir_that_does_not_exist(tmp_path):
    """报告目录不存在：不给标识时照常结束（人读一句、--json 是空的两个数组），给了标识按 run 不存在以 2 结束；都不建出这个目录。"""
    root = tmp_path / "nowhere" / "reports"
    assert _settle("--report-dir", str(root)) == Exit(0, f"报告目录 {root} 不存在，这里还没有 run。\n", "")
    got = _settle("--report-dir", str(root), "--json")
    assert (got.code, json_doc(got.out), got.err) == (0, {
        "backend": "local", "report_dir": str(root), "dry_run": False, "runs": [], "staging_dirs": []}, "")
    assert _settle("20300101T000000Z-aaaaaa", "--report-dir", str(root)) == Exit(
        2, "", "未找到 run：20300101T000000Z-aaaaaa（--report-dir 是否与产生这个 run 的 run 或 submit 一致？）\n")
    assert not (tmp_path / "nowhere").exists()


def test_settle_runs_on_an_empty_report_dir_says_there_is_no_unfinished_run(tmp_path, holders):
    root = tmp_path / "reports"
    _create(root, "20300101T000000Z-aaaaaa", holders, statuses=(Status.PASSED,)).release()
    assert _settle("--report-dir", str(root)) == Exit(0, "没有列出未结束的 run。\n", "")


def test_settle_runs_refuses_a_report_dir_outside_the_supported_filesystems(tmp_path, holders, monkeypatch):
    root = tmp_path / "reports"
    _create(root, "20300101T000000Z-aaaaaa", holders).release()
    before = tree(root / "20300101T000000Z-aaaaaa")
    monkeypatch.setattr(run_dir, "filesystem_type", lambda fd: "nfs")
    assert _settle("--report-dir", str(root)) == Exit(2, "", (
        f"报告目录 {root} 所在的文件系统是 nfs，本机后端不支持：在这样的目录上无法确认执行 run 的 gherkai 进程是否还在，没有处理其中的 run。"
        f"请把报告目录（--report-dir 选项，或配置文件里的 report-dir）换到本机磁盘上的目录（{SUPPORTED_FILESYSTEMS}）；多台机器共用运行记录"
        "请用云端后端。\n"))
    assert tree(root / "20300101T000000Z-aaaaaa") == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root 不受目录权限限制")
def test_settle_runs_stops_at_a_record_it_cannot_read_and_keeps_what_it_did(tmp_path, holders):
    """打开 run 目录得到「不存在」之外的失败（目录权限 0o300，运行态照样读得出）是读写记录失败：就此停止，先输出已处理的部分，再说明，
    退出码 2；出错的那个与其余的没有改动，暂存目录不清理。"""
    root = tmp_path / "reports"
    done, stuck, rest = "20300103T000000Z-aaaaaa", "20300102T000000Z-aaaaaa", "20300101T000000Z-aaaaaa"
    for rid in (done, stuck, rest):
        _create(root, rid, holders).release()
    leftover = _staging(root, "0123456789abcdef")
    before = {rid: tree(root / rid) for rid in (stuck, rest)}
    (root / stuck).chmod(0o300)
    try:
        got = _settle("--report-dir", str(root), "--json")
    finally:
        (root / stuck).chmod(0o755)
    assert (got.code, json_doc(got.out), got.err) == (2, _local_settle_document(root, [
        {"run_id": done, "outcome": "settled", "reason": "advancer_exited", "report_written": True}], listed=True), (
        f"读写 run {stuck} 的记录失败：[Errno {errno.EACCES}] {os.strerror(errno.EACCES)}: '{root / stuck}'。"
        f"上面列出的已处理完，出错的那个与其余的没有改动；请检查报告目录 {root} 的读写权限后重新执行。\n"))
    assert {rid: tree(root / rid) for rid in before} == before and leftover.is_dir()


def test_settle_runs_local_record_failure_other_than_permissions_points_at_the_disk(tmp_path, holders, monkeypatch):
    """本机读写记录得到权限之外的系统错误（结束写建原子写的临时文件时 EIO）：类别是其余，说检查报告目录所在的磁盘，不说读写权限；失败出在
    结束写这一步，与云端同一判据，说不确定本命令有没有把它记为已结束、重新执行即可看到；退出码 2。等待中的 status --wait 同一句。"""
    import tempfile

    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()
    before = tree(root / run_id)

    def mkstemp(*args, **kwargs):
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    monkeypatch.setattr(tempfile, "mkstemp", mkstemp)
    uncertain = "不确定本命令有没有把它记为已结束，重新执行同一条命令即可看到"
    assert _settle(run_id, "--report-dir", str(root)) == Exit(2, "", (
        f"读写 run {run_id} 的记录失败：[Errno {errno.EIO}] {os.strerror(errno.EIO)}。"
        f"{uncertain}；请检查报告目录 {root} 所在的磁盘后重新执行。\n"))
    assert _status(run_id, "--report-dir", str(root), "--wait") == Exit(2, "", (
        f"读写 run {run_id} 的记录失败：[Errno {errno.EIO}] {os.strerror(errno.EIO)}。"
        f"{uncertain}；请检查报告目录 {root.resolve()} 所在的磁盘后重新执行。\n"))
    assert tree(root / run_id) == {**before, ".runstate.lock": File(b"")}  # 另多出的只有结束写取过的短锁文件


@pytest.mark.skipif(os.geteuid() == 0, reason="root 不受文件权限限制")
def test_settle_runs_that_cannot_list_does_not_say_there_is_nothing(tmp_path, holders):
    """列举本身失败（某个 run 的运行态读不了）：以 2 结束、一个都不处理，人读输出不说「没有未结束的 run」。"""
    root = tmp_path / "reports"
    _create(root, "20300101T000000Z-aaaaaa", holders).release()
    before = tree(root / "20300101T000000Z-aaaaaa")
    state_file = root / "20300101T000000Z-aaaaaa" / "run_state.json"
    state_file.chmod(0o000)
    try:
        got = _settle("--report-dir", str(root))
    finally:
        state_file.chmod(0o644)
    assert got == Exit(2, "", (
        f"读写记录失败：[Errno {errno.EACCES}] {os.strerror(errno.EACCES)}: '{state_file}'。"
        f"没有改动任何记录；请检查报告目录 {root} 的读写权限后重新执行。\n"))
    assert tree(root / "20300101T000000Z-aaaaaa") == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root 不受目录权限限制")
@pytest.mark.parametrize("given", [False, True], ids=["all", "given-run-id"])
def test_settle_runs_that_stops_before_settling_any_listed_run_does_not_say_there_is_nothing(given, tmp_path, holders):
    """列举完成、却在第一个 run 上就因读写记录失败停下（最新那个 run 的目录权限 0o300：运行态读得出，打开 run 目录失败）：一个都没有
    处理完，人读标准输出为空、不说「没有未结束的 run」，标准错误是读写失败那一句，退出码 2；给了 run 标识（就是这个 run）时同样不说。
    两个 run 的记录都没有改动。"""
    root = tmp_path / "reports"
    newest, older = "20300102T000000Z-aaaaaa", "20300101T000000Z-aaaaaa"
    for rid in (newest, older):
        _create(root, rid, holders).release()
    before = {rid: tree(root / rid) for rid in (newest, older)}
    (root / newest).chmod(0o300)
    try:
        got = _settle(*([newest] if given else []), "--report-dir", str(root))
    finally:
        (root / newest).chmod(0o755)
    assert got == Exit(2, "", (
        f"读写 run {newest} 的记录失败：[Errno {errno.EACCES}] {os.strerror(errno.EACCES)}: '{root / newest}'。"
        f"没有改动任何记录；请检查报告目录 {root} 的读写权限后重新执行。\n"))
    assert {rid: tree(root / rid) for rid in before} == before


# ---- settle-runs：中断 ----
# 列举之前装上只记标志的处理器：Ctrl-C 只记下、不打断正在做的一项，每一项之前（于是列举之后与每一项之后）看一次，输出只做一次（ADR 0054
# 决策八「中断」）。信号是真实的：`signal.raise_signal` 在主线程里发给本进程，命令装的处理器照常收到。

def _signal_inside_end_run(monkeypatch, *, times: int = 1, signum: int = signal.SIGINT, at: "int | None" = None) -> list:
    """在真实的结束写里给本进程发一次真实的信号（之后照常写）：处理器只记下，不打断这次结束写。前 times 次结束写里各发一次；给了 at 时
    只在第 at 次里发。返回记下各次结束写的列表。"""
    real_end_run = LocalRunStore.end_run
    calls: list = []

    def end_run(self, run_id, ending, *, ended_at):
        calls.append(run_id)
        if (len(calls) == at) if at is not None else (len(calls) <= times):
            signal.raise_signal(signum)
        return real_end_run(self, run_id, ending, ended_at=ended_at)

    monkeypatch.setattr(LocalRunStore, "end_run", end_run)
    return calls


@pytest.mark.parametrize("machine", [False, True], ids=["text", "json"])
def test_ctrl_c_during_a_settle_is_handled_after_it_and_the_rest_is_left(machine, tmp_path, holders, monkeypatch, clock):
    """处置中途（结束写里）按下的 Ctrl-C 不打断这次处置（结束写写成、报告生成）：它出现在输出里，其余的 run 与暂存目录没有处理；先输出
    已处理的部分（--json 下是单个对象），再说明，以 130 结束、不打回溯，命令结束之后信号的处置恢复原状。"""
    root = tmp_path / "reports"
    first, second = "20300102T000000Z-aaaaaa", "20300101T000000Z-aaaaaa"
    _create(root, first, holders).release()
    _create(root, second, holders).release()
    leftover = _staging(root, "0123456789abcdef")
    before = tree(root / second)
    calls = _signal_inside_end_run(monkeypatch)
    got = _settle("--report-dir", str(root), *(["--json"] if machine else []))
    stopped = "已停止：上面列出的已处理完，其余的没有处理；可以再执行同一条命令。\n"
    assert calls == [first]
    if machine:
        assert (got.code, json_doc(got.out), got.err) == (130, {
            "backend": "local", "report_dir": str(root.resolve()), "dry_run": False, "staging_dirs": [],
            "runs": [{"run_id": first, "outcome": "settled", "reason": "advancer_exited", "report_written": True}]}, stopped)
    else:
        assert (got.code, parse_output(got.out), got.err) == (
            130, [Table(RUN_TABLE, [[first, "已记为已结束", "执行它的 gherkai 进程已退出"]])], stopped)
    assert _record(root, first) == _settled_record(first, *EXITED) and (root / first / "index.html").is_file()
    assert tree(root / second) == before and leftover.is_dir()
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def _signal_inside_sweep(monkeypatch, *, at: int = 1) -> list:
    """在第 at 次真实的清理暂存目录里给本进程发一次真实的 SIGINT（之后照常清理）。返回记下各次清理的列表。"""
    real_sweep = LocalRunStore.sweep_staging_dir
    calls: list = []

    def sweep(self, name, *, dry_run):
        calls.append(name)
        if len(calls) == at:
            signal.raise_signal(signal.SIGINT)
        return real_sweep(self, name, dry_run=dry_run)

    monkeypatch.setattr(LocalRunStore, "sweep_staging_dir", sweep)
    return calls


@pytest.mark.parametrize("last", ["given-run-id", "last-run", "last-staging-dir"])
@pytest.mark.parametrize("machine", [False, True], ids=["text", "json"])
def test_ctrl_c_during_the_last_item_does_not_change_the_result(last, machine, tmp_path, holders, monkeypatch, clock):
    """最后一项期间才收到的中断（这里在最后一项真实的结束写或清理里发出真实的 SIGINT）没有让命令少做事：每一项都处理完、出现在输出里，
    没有停止的说明，退出码与没有中断时相同（0）。三种最后一项：给了 run 标识时那唯一的一次处置；不给时没有暂存目录、最后一个 run 的
    处置；最后一个暂存目录的清理。"""
    root = tmp_path / "reports"
    first, second = "20300102T000000Z-aaaaaa", "20300101T000000Z-aaaaaa"
    _create(root, first, holders).release()
    _create(root, second, holders).release()
    given = [first] if last == "given-run-id" else []
    staging = [_staging(root, "0123456789abcdef"), _staging(root, "fedcba9876543210")] if last == "last-staging-dir" else []
    if last == "last-staging-dir":
        calls = _signal_inside_sweep(monkeypatch, at=2)
    else:
        calls = _signal_inside_end_run(monkeypatch, at=1 if given else 2)
    got = _settle(*given, "--report-dir", str(root), *(["--json"] if machine else []))
    settled = [first] if given else [first, second]
    assert calls == ([s.name for s in staging] if staging else settled)
    if machine:
        runs = [{"run_id": rid, "outcome": "settled", "reason": "advancer_exited", "report_written": True} for rid in settled]
        doc = {"backend": "local", "report_dir": str(root.resolve()), "dry_run": False, "runs": runs}
        if not given:  # 不给 run 标识时另有暂存目录一项
            doc["staging_dirs"] = [{"name": s.name, "outcome": "removed", "reason": None} for s in staging]
        assert (got.code, json_doc(got.out), got.err) == (0, doc, "")
    else:
        tables = [Table(RUN_TABLE, [[rid, "已记为已结束", "执行它的 gherkai 进程已退出"] for rid in settled])]
        if staging:
            tables.append(Table(STAGING_TABLE, [[s.name, "已删除", "-"] for s in staging]))
        assert (got.code, parse_output(got.out), got.err) == (0, tables, "")
    assert [_record(root, rid) for rid in settled] == [_settled_record(rid, *EXITED) for rid in settled]
    assert not any(s.exists() for s in staging)
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


@pytest.mark.parametrize("machine", [False, True], ids=["text", "json"])
def test_ctrl_c_before_the_settle_of_a_given_run_changes_nothing(machine, tmp_path, holders, monkeypatch):
    """给了 run 标识时，那一次处置之前同样看一次标志：装上处理器之后、处置之前收到的 Ctrl-C（这里在报告目录的边界检查里发出真实的
    SIGINT）使它不处置，说明没有改动任何记录，以 130 结束；人读输出为空，--json 是 runs 为空数组的那一个对象；记录字节不变。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()
    before = tree(root / run_id)
    real_check = run_dir.check_existing_dir

    def check_existing_dir(path):
        signal.raise_signal(signal.SIGINT)
        return real_check(path)

    monkeypatch.setattr(run_dir, "check_existing_dir", check_existing_dir)
    settles = _count_settles(monkeypatch)
    got = _settle(run_id, "--report-dir", str(root), *(["--json"] if machine else []))
    stopped = "已停止，没有改动任何记录；可以再执行同一条命令。\n"
    assert settles == []
    if machine:
        assert (got.code, json_doc(got.out), got.err) == (130, {
            "backend": "local", "report_dir": str(root.resolve()), "dry_run": False, "runs": []}, stopped)
    else:
        assert got == Exit(130, "", stopped)
    assert tree(root / run_id) == before


def test_sigterm_during_a_settle_is_handled_like_ctrl_c_and_exits_143(tmp_path, holders, monkeypatch):
    """SIGTERM 由同一个处理器记下：这次处置照样做完，其余的没有处理，说明相同，退出码按信号取 143；SIGTERM 的处置随后恢复原状。"""
    root = tmp_path / "reports"
    first, second = "20300102T000000Z-aaaaaa", "20300101T000000Z-aaaaaa"
    _create(root, first, holders).release()
    _create(root, second, holders).release()
    untouched = tree(root / second)
    before = signal.getsignal(signal.SIGTERM)
    _signal_inside_end_run(monkeypatch, signum=signal.SIGTERM)
    got = _settle("--report-dir", str(root), "--json")
    assert (got.code, json_doc(got.out), got.err) == (143, _local_settle_document(root, [
        {"run_id": first, "outcome": "settled", "reason": "advancer_exited", "report_written": True}], listed=True),
        "已停止：上面列出的已处理完，其余的没有处理；可以再执行同一条命令。\n")
    assert tree(root / second) == untouched and signal.getsignal(signal.SIGTERM) is before


def test_ctrl_c_while_cleaning_a_staging_dir_is_handled_after_that_one(tmp_path, holders, monkeypatch):
    """清理暂存目录时按下的 Ctrl-C（这里在真实的清理里给本进程发一次真实的 SIGINT）不打断这一项：它已删去、出现在输出里，下一个
    暂存目录没有处理；先输出已处理的部分，再说明，以 130 结束。"""
    root = tmp_path / "reports"
    first, second = _staging(root, "0123456789abcdef"), _staging(root, "fedcba9876543210")
    calls = _signal_inside_sweep(monkeypatch)
    got = _settle("--report-dir", str(root), "--json")
    assert calls == [first.name]
    assert (got.code, json_doc(got.out), got.err) == (130, {
        "backend": "local", "report_dir": str(root.resolve()), "dry_run": False, "runs": [],
        "staging_dirs": [{"name": first.name, "outcome": "removed", "reason": None}]},
        "已停止：上面列出的已处理完，其余的没有处理；可以再执行同一条命令。\n")
    assert not first.exists() and second.is_dir()


def _signal_after_listing(monkeypatch, *, during: bool) -> None:
    """列举 run 时给本进程发一次真实的 SIGINT：during 为真时在列举里面（读运行态的那一步），为假时在列举返回之后、第一项之前。列举照常
    完成、返回真实的结果。"""
    from gherkai_runtime import settle

    if during:
        real_list_runs = LocalRunStore.list_runs

        def list_runs(self, statuses, *, limit):
            signal.raise_signal(signal.SIGINT)
            return real_list_runs(self, statuses, limit=limit)

        monkeypatch.setattr(LocalRunStore, "list_runs", list_runs)
        return
    real_listing = settle.unfinished_run_ids

    def listing(target):
        ids = real_listing(target)
        signal.raise_signal(signal.SIGINT)
        return ids

    monkeypatch.setattr(settle, "unfinished_run_ids", listing)


@pytest.mark.parametrize("during", [True, False], ids=["while-listing", "after-listing"])
def test_ctrl_c_before_the_first_settle_does_not_say_there_is_nothing(during, tmp_path, holders, monkeypatch):
    """列举期间或列举之后、第一项之前按下的 Ctrl-C：列举完成，第一项之前看到标志，一个都不处理；列出的 run 一个都没有处理完，人读输出
    为空、不说「没有未结束的 run」，--json 是空的两个数组；说明没有改动任何记录，以 130 结束，记录字节不变、暂存目录不动。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()
    leftover = _staging(root, "0123456789abcdef")
    before = tree(root / run_id)
    _signal_after_listing(monkeypatch, during=during)
    stopped = "已停止，没有改动任何记录；可以再执行同一条命令。\n"
    assert _settle("--report-dir", str(root)) == Exit(130, "", stopped)
    got = _settle("--report-dir", str(root), "--json")
    assert (got.code, json_doc(got.out), got.err) == (130, _local_settle_document(root, [], listed=True), stopped)
    assert tree(root / run_id) == before and leftover.is_dir()


@pytest.mark.parametrize("machine", [False, True], ids=["text", "json"])
def test_ctrl_c_just_before_the_output_still_prints_what_was_done(machine, tmp_path, holders, monkeypatch):
    """处理完全部各项之后、开始输出之前按下的 Ctrl-C（这里在进入输出的那一步发出真实的 SIGINT）：输出照常做一次，已处理的两个 run 与
    删去的暂存目录都在里面（人读表格；--json 下是一个完整的对象）；这个中断没有让命令少做事，没有停止的说明，以 0 结束。"""
    root = tmp_path / "reports"
    first, second = "20300102T000000Z-aaaaaa", "20300101T000000Z-aaaaaa"
    _create(root, first, holders).release()
    _create(root, second, holders).release()
    leftover = _staging(root, "0123456789abcdef")
    real_emit = m._emit_settle_runs

    def emit(*a, **k):
        signal.raise_signal(signal.SIGINT)
        return real_emit(*a, **k)

    monkeypatch.setattr(m, "_emit_settle_runs", emit)
    got = _settle("--report-dir", str(root), *(["--json"] if machine else []))
    if machine:
        assert (got.code, json_doc(got.out), got.err) == (0, {
            "backend": "local", "report_dir": str(root.resolve()), "dry_run": False,
            "runs": [{"run_id": first, "outcome": "settled", "reason": "advancer_exited", "report_written": True},
                     {"run_id": second, "outcome": "settled", "reason": "advancer_exited", "report_written": True}],
            "staging_dirs": [{"name": leftover.name, "outcome": "removed", "reason": None}]}, "")
    else:
        assert (got.code, parse_output(got.out), got.err) == (0, [
            Table(RUN_TABLE, [[first, "已记为已结束", "执行它的 gherkai 进程已退出"],
                              [second, "已记为已结束", "执行它的 gherkai 进程已退出"]]),
            Table(STAGING_TABLE, [[leftover.name, "已删除", "-"]])], "")
    assert not leftover.exists()


def test_ctrl_c_while_printing_the_result_lets_the_output_finish_once(tmp_path, holders, monkeypatch):
    """输出期间按下的 Ctrl-C 不打断输出：标准输出恰是一个完整的 JSON 对象（没有第二次输出）；它没有让命令少做事，没有停止的说明，以 0
    结束。"""
    root = tmp_path / "reports"
    _create(root, "20300101T000000Z-aaaaaa", holders).release()
    real_print = builtins.print
    printed: list = []

    def print_(*a, **k):
        if k.get("file") is None:  # 只数写到标准输出的那几次；说明经同一个 print 写到标准错误
            printed.append(a)
            if a and str(a[0]).lstrip().startswith("{"):
                signal.raise_signal(signal.SIGINT)
        return real_print(*a, **k)

    monkeypatch.setattr(builtins, "print", print_)
    got = _settle("--report-dir", str(root), "--json")
    assert (got.code, json_doc(got.out), got.err) == (0, _local_settle_document(root, [
        {"run_id": "20300101T000000Z-aaaaaa", "outcome": "settled", "reason": "advancer_exited", "report_written": True}],
        listed=True), "")
    assert len(printed) == 1


def test_a_record_failure_that_comes_with_an_interrupt_ends_as_the_failure(tmp_path, holders, monkeypatch):
    """列举时收到 Ctrl-C、列举本身又以读写失败结束：停下的原因是读写失败，按它说明、以 2 结束，不另给中断的那一句；什么都没有处理。"""
    root = tmp_path / "reports"
    _create(root, "20300101T000000Z-aaaaaa", holders).release()
    denied = PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(root / "20300101T000000Z-aaaaaa" / "run_state.json"))

    def list_runs(self, statuses, *, limit):
        signal.raise_signal(signal.SIGINT)
        raise denied

    monkeypatch.setattr(LocalRunStore, "list_runs", list_runs)
    assert _settle("--report-dir", str(root)) == Exit(
        2, "", f"读写记录失败：{denied}。没有改动任何记录；请检查报告目录 {root} 的读写权限后重新执行。\n")


# ---- 等待中的 status --wait（本机） ----

def _status(*argv) -> Exit:
    """从命令行的 main 执行一次 `gherkai status <argv>`，取回整份出口（`cli_exit`：含真实进程里会写到标准错误的 WARNING 日志）。"""
    return cli_exit(["status", *argv])


def _polls(monkeypatch, on_poll) -> list:
    """把等待间隔里的 sleep 换成不真等的函数：每一小段都不超过 0.2 秒，凑满一个轮询间隔记一次（记下这个间隔的长度），第 n 个间隔凑满时
    执行 on_poll(n)。"""
    polls: list = []
    slices: list = []

    def sleep(s):
        assert 0 < s <= 0.2, s
        slices.append(s)
        if round(sum(slices), 6) >= m._LOCAL_WAIT_POLL_S:
            polls.append(round(sum(slices), 6))
            slices.clear()
            on_poll(len(polls))

    monkeypatch.setattr(time, "sleep", sleep)
    return polls


def test_status_wait_settles_once_the_holder_is_gone_and_renders_the_terminal_state(tmp_path, holders, monkeypatch, clock):
    """锁被持有、期限没到：继续等待且不说明；持有者放开之后的下一次轮询即处置（锁拿到了那一行），标准错误说一句本命令已把它记为已结束，
    标准输出照不带 --wait 的规则渲染终态，退出码 1；报告生成了，所以报告那一行在。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    holder = _create(root, run_id, holders)
    polls = _polls(monkeypatch, lambda n: holder.release() if n == 3 else None)
    got = _status(run_id, "--report-dir", str(root), "--wait")
    assert polls == [1.0, 1.0, 1.0]
    assert (got.code, parse_output(got.out), got.err) == (
        1, _settled_lines(run_id, EXITED[0]), _settled_notice(run_id) + _pointers(root, run_id))


def test_status_wait_json_says_nothing_and_shows_the_settled_run_in_the_document(tmp_path, holders, monkeypatch, clock):
    """--json 下「已把它记为已结束」不给，报告生成了也就没有诊断：标准错误为空，本命令处置了它由 JSON 文档里的状态与结束原因体现，
    退出码 1。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    holder = _create(root, run_id, holders)
    _polls(monkeypatch, lambda n: holder.release() if n == 2 else None)
    got = _status(run_id, "--report-dir", str(root), "--wait", "--json")
    assert (got.code, json_doc(got.out), got.err) == (1, _settled_document(root, run_id, *EXITED), "")


def test_status_wait_json_merges_settling_into_the_line_it_exits_2_with(tmp_path, holders, monkeypatch, clock):
    """--json 下等待中的说明不给（这里是会说明「不知道允许运行到什么时候」的那一种）；本命令处置了它而随后显示不了、没有 JSON 文档时，
    「已把它记为已结束」只出现在以 2 结束的那一句诊断里。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    holder = _create(root, run_id, holders)
    (root / run_id / "run_meta.json").write_text("{", encoding="utf-8")
    _polls(monkeypatch, lambda n: holder.release() if n == 2 else None)
    # 提交记录不完整：处置之后显示时与不带 --wait 的 status 一样以 2 结束、没有 JSON 文档；--json 下标准错误只有诊断，已把它记为已结束
    # 这件事（连同报告没有生成）并进以 2 结束的那一句
    assert _status(run_id, "--report-dir", str(root), "--wait", "--json") == Exit(2, "", (
        f"本命令已把 run {run_id} 记为已结束（报告没有生成：这个 run 的提交记录不完整或形态不对，报告要按提交记录列出各个 job），"
        f"但显示不了它：run {run_id} 的提交记录不完整或形态不对，本命令不能显示它。\n"))
    assert _record(root, run_id) == _settled_record(run_id, *EXITED)


@pytest.mark.parametrize("machine", [False, True], ids=["text", "json"])
def test_status_wait_that_settles_and_then_cannot_show_says_it_settled_once(machine, tmp_path, holders, monkeypatch, clock):
    """处置写成（报告也生成了）之后显示时读记录失败、以 2 结束：--json 下标准输出为空，「已把它记为已结束」并进那一句诊断；人读方式下
    这件事在处置之后那一句里已经说过，诊断里不重复。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()

    def unreadable_header(self, rid):
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(root / rid / "run_meta.json"))

    monkeypatch.setattr(LocalRunStore, "peek_definition_header", unreadable_header)  # 只有显示的一步读头，处置读整份提交记录
    got = _status(run_id, "--report-dir", str(root), "--wait", *(["--json"] if machine else []))
    failure = (f"读取 run {run_id} 的记录失败：[Errno {errno.EACCES}] {os.strerror(errno.EACCES)}: "
               f"'{root / run_id / 'run_meta.json'}'。请检查报告目录 {root.resolve()} 的读权限后重新执行。\n")
    if machine:
        assert got == Exit(2, "", f"本命令已把 run {run_id} 记为已结束，但显示不了它：{failure}")
    else:
        assert got == Exit(2, "", _settled_notice(run_id) + failure)
    assert _record(root, run_id) == _settled_record(run_id, *EXITED) and (root / run_id / "index.html").is_file()


def test_status_wait_on_a_malformed_definition_tells_once_then_settles_and_shows_like_status(tmp_path, holders,
                                                                                           monkeypatch):
    """提交记录不完整（不是别的版本）：期限读不出、只凭锁；等待中说明一次（之后的轮询不重复），持有者放开即处置，先说已记为已结束、报告
    没有生成，再按不带 --wait 的 status 的显示规则以 2 结束。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    holder = _create(root, run_id, holders)
    (root / run_id / "run_meta.json").write_text("{", encoding="utf-8")
    _polls(monkeypatch, lambda n: holder.release() if n == 3 else None)
    assert _status(run_id, "--report-dir", str(root), "--wait") == Exit(2, "", (
        f"run {run_id} 的提交记录不完整或形态不对，不知道它允许运行到什么时候：本命令只在执行它的 gherkai 进程退出之后"
        "把它记为已结束；可按 Ctrl-C 停止等待。\n"
        f"本命令已把 run {run_id} 记为已结束：执行它的 gherkai 进程已退出；报告没有生成：这个 run 的提交记录不完整或形态"
        "不对，报告要按提交记录列出各个 job。\n"
        f"run {run_id} 的提交记录不完整或形态不对，本命令不能显示它。\n"))


@pytest.mark.parametrize("content, why", [
    (b"{broken", "运行态不是合法的 JSON"),
    (b"\xff\xfe{}", "运行态不是 UTF-8 编码的文本"),
    (b"NaN", "运行态不是合法的 JSON"),
], ids=["not-json", "not-utf-8", "nan"])
@pytest.mark.parametrize("machine", [False, True], ids=["text", "json"])
def test_status_wait_on_an_unreadable_state_exits_2_like_status_without_waiting(machine, content, why, tmp_path, holders,
                                                                                 monkeypatch):
    """运行态读不出：本命令不处置它，也不等待（读不出是持续的状态，等不出结果），以退出码 2 结束；说明与不带 --wait 的 status 是同一句
    （--json 下同样给出，它是以 2 结束的原因），记录字节不变。状态文件不是合法的 JSON（文法不对，或整份只有 NaN 这个字面量，按标准 JSON
    不读作一个值）、或不是 UTF-8 编码的文本时，括号里是产品语言的一句，解析器与解码器的报错原文不进说明（整份标准错误与样例逐字相等）。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()
    (root / run_id / "run_state.json").write_bytes(content)
    before = tree(root / run_id)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("运行态读不出时不等待"))
    json_flag = ["--json"] if machine else []
    expected = Exit(2, "", _cannot_show(root, run_id, why))
    assert cli_exit(["status", run_id, "--report-dir", str(root), "--wait", *json_flag]) == expected
    assert cli_exit(["status", run_id, "--report-dir", str(root), *json_flag]) == expected
    assert tree(root / run_id) == before


@pytest.mark.parametrize("case", list(NON_STANDARD_STATE))
def test_status_on_a_state_that_is_not_standard_json_exits_2_in_all_four_forms(case, tmp_path, holders, monkeypatch):
    """运行态里一个不认识的键按标准 JSON 读不成，run 级状态与 job 都是 passed：status、status --json、status --wait、status --wait --json
    都落到运行态读不出的那一支，以退出码 2 结束、标准输出为空、标准错误恰是那一句（括号里是产品语言的说明，不带解释器的原话），不等待，
    记录字节不变。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders, statuses=(Status.PASSED,)).release()
    extra, why = NON_STANDARD_STATE[case]
    _append_to_state(root, run_id, extra)
    before = tree(root / run_id)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("运行态读不出时不等待"))
    told = (f"run {run_id} 的运行状态记录读不出（{why}），本命令不能显示它：settle-runs 与 status --wait 不改动这个 run 的记录，"
            f"确认不需要之后可以手工移走 run 目录 {root.resolve() / run_id}。\n")
    for flags in ((), ("--json",), ("--wait",), ("--wait", "--json")):
        assert _status(run_id, "--report-dir", str(root), *flags) == Exit(2, "", told), flags
    assert tree(root / run_id) == before


@pytest.mark.parametrize("machine", [False, True], ids=["text", "json"])
def test_status_wait_with_an_unavailable_lock_and_no_deadline_exits_2_without_waiting(machine, tmp_path, holders,
                                                                                       monkeypatch):
    """锁不可用（这里把不阻塞的 flock 换成得到 ENOLCK 的替身）而提交记录也读不出：既不能凭锁判断，也没有可以等到的时刻，所以不等待，
    以退出码 2 结束；说明写出加锁失败的原因、读不到允许运行到什么时候、为什么不等与怎么办（--json 下同样给出），记录字节不变。"""
    import fcntl

    real_flock = fcntl.flock

    def flock(fd, op):
        if op & fcntl.LOCK_NB:
            raise OSError(errno.ENOLCK, os.strerror(errno.ENOLCK))
        return real_flock(fd, op)

    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()
    (root / run_id / "run_meta.json").unlink()
    before = tree(root / run_id)
    monkeypatch.setattr(fcntl, "flock", flock)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("锁不可用而期限也读不出时不等待"))
    assert _status(run_id, "--report-dir", str(root), "--wait", *(["--json"] if machine else [])) == Exit(2, "", (
        f"无法确认执行 run {run_id} 的 gherkai 进程是否还在（在 run 目录上加锁失败：{os.strerror(errno.ENOLCK)}），它的提交记录也不存在，"
        "不知道它允许运行到什么时候。本命令既不能凭锁判断执行它的进程是否已退出，也不知道该等到什么时刻，所以不等待，也没有改动它的记录。"
        f"请检查 run 目录 {root.resolve() / run_id} 所在的文件系统与访问权限后重新执行；只查看它现在的状态可用 "
        f"gherkai status {run_id} --backend local --report-dir {root.resolve()}。\n"))
    assert tree(root / run_id) == before


@pytest.mark.parametrize("zone, local", [pytest.param("Asia/Shanghai", "2030-01-01 09:05:00", id="east8"),
                                         pytest.param("UTC", "2030-01-01 01:05:00", id="utc")])
def test_status_wait_with_an_unavailable_lock_tells_when_it_will_settle_and_settles_past_the_deadline(
        tmp_path, holders, monkeypatch, request, zone, local):
    """锁不可用、期限读得到：说明一次原因与本命令按期限处置的时刻；墙钟过了期限加 300 秒的那次轮询按期限处置。说明里点名的时刻是期限
    加 300 秒换算到本机时区、写到秒（ADR 0047「渲染面单点」条），本机时区东八区与 UTC 各一组。整份标准错误与标准输出比（表格比
    各格），退出码 1；读回的运行态整份比。"""
    import fcntl
    import time as _time

    monkeypatch.setenv("TZ", zone)
    _time.tzset()
    request.addfinalizer(lambda: (monkeypatch.undo(), _time.tzset()))

    real_flock = fcntl.flock

    def flock(fd, op):
        if op & fcntl.LOCK_NB:
            raise OSError(errno.ENOLCK, os.strerror(errno.ENOLCK))
        return real_flock(fd, op)

    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    deadline = datetime(2030, 1, 1, 1, 0, 0, tzinfo=timezone.utc)
    _create(root, run_id, holders, deadline=deadline)
    clock = {"now": deadline}
    monkeypatch.setattr(compose, "now", lambda: clock["now"])
    monkeypatch.setattr(fcntl, "flock", flock)
    _polls(monkeypatch, lambda n: clock.update(now=deadline + timedelta(seconds=300, microseconds=1)) if n == 2 else None)
    got = _status(run_id, "--report-dir", str(root), "--wait")
    ended_at = "2030-01-01T01:05:00.000001+00:00"
    assert (got.code, parse_output(got.out), got.err) == (1, _settled_lines(run_id, OVERDUE[0], ended_at=ended_at), (
        f"无法确认执行 run {run_id} 的 gherkai 进程是否还在（在 run 目录上加锁失败：{os.strerror(errno.ENOLCK)}）。到 {local} 仍没有"
        "结束时，本命令把它记为已超过允许运行的时间；可按 Ctrl-C 停止等待。\n"
        f"本命令已把 run {run_id} 记为已结束：已超过允许运行的时间。\n" + _pointers(root, run_id)))
    assert _record(root, run_id) == _settled_record(run_id, *OVERDUE, ended_at=ended_at)


def _count_settles(monkeypatch) -> list:
    """记下等待中的 status --wait 做了几次处置（真实的 `settle.settle_run` 照常执行）。"""
    from gherkai_runtime import settle

    real_settle = settle.settle_run
    calls: list = []

    def settle_run(*a, **k):
        calls.append(a[1])
        return real_settle(*a, **k)

    monkeypatch.setattr(settle, "settle_run", settle_run)
    return calls


def test_status_wait_ctrl_c_before_settling_changes_nothing(tmp_path, holders, monkeypatch):
    """等待的间隔里按下的 Ctrl-C（在第一个间隔凑满时发出真实的 SIGINT）：不再做下一次处置，说明没有改动，130，不打回溯；记录字节不变，
    命令结束之后信号的处置恢复原状。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders)
    before = tree(root / run_id)
    settles = _count_settles(monkeypatch)
    polls = _polls(monkeypatch, lambda n: signal.raise_signal(signal.SIGINT))
    assert _status(run_id, "--report-dir", str(root), "--wait") == Exit(
        130, "", f"已停止等待，本命令没有改动 run {run_id} 的记录；可以再执行同一条命令接着等待。\n")
    assert polls == [1.0] and settles == [run_id]
    assert tree(root / run_id) == before and signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_status_wait_ctrl_c_while_waiting_stops_within_one_slice(tmp_path, holders, monkeypatch):
    """等待的间隔分成不超过 0.2 秒的小段、每段之前看一次标志：在第一小段里按下的 Ctrl-C，这一小段睡完即停止等待，不再睡余下的部分、不再
    处置；说明没有改动，130。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders)
    settles = _count_settles(monkeypatch)
    slept: list = []

    def sleep(s):
        slept.append(s)
        signal.raise_signal(signal.SIGINT)

    monkeypatch.setattr(time, "sleep", sleep)
    assert _status(run_id, "--report-dir", str(root), "--wait") == Exit(
        130, "", f"已停止等待，本命令没有改动 run {run_id} 的记录；可以再执行同一条命令接着等待。\n")
    assert slept == [0.2] and settles == [run_id]


@pytest.mark.parametrize(("signum", "rc"), [(signal.SIGINT, 130), (signal.SIGTERM, 143)], ids=["SIGINT", "SIGTERM"])
def test_status_wait_ctrl_c_during_the_settle_is_handled_after_it(signum, rc, tmp_path, holders, monkeypatch, clock):
    """处置中途（结束写里）收到的中断不打断这次处置：记录已结束、报告已生成；处置之后看到标志，不再显示，说明已把它记为已结束并给出
    查看的命令，退出码按信号取（SIGINT 130、SIGTERM 143）。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()
    _signal_inside_end_run(monkeypatch, signum=signum)
    assert _status(run_id, "--report-dir", str(root), "--wait") == Exit(
        rc, "", f"已停止：本命令已把 run {run_id} 记为已结束，可用 gherkai status {run_id} --backend local --report-dir {root} 查看。\n")
    assert _record(root, run_id) == _settled_record(run_id, *EXITED) and (root / run_id / "index.html").is_file()


@pytest.mark.parametrize("case", ["local-wait", "local-no-wait", "cloud"])
def test_status_interrupted_before_any_wait_says_what_this_command_knows(case, tmp_path, holders, monkeypatch):
    """`status` 在只记标志的处理器没有装着时被 Ctrl-C 打断（带 --wait 的在装上处理器之前，不带的在显示时）：两个后端都说明本命令没有
    改动这个 run 的记录，不说它仍在执行（本命令这时不知道，它可能早已没有推进器）。都以 130 结束，标准输出为空。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    if case == "local-wait":
        monkeypatch.setattr(m._InterruptState, "install", interrupt)
    else:
        monkeypatch.setattr(m, {"local-no-wait": "_show_status", "cloud": "_status_cloud"}[case], interrupt)
    argv = {"local-wait": [run_id, "--report-dir", str(root), "--wait"], "local-no-wait": [run_id, "--report-dir", str(root)],
            "cloud": [run_id, "--backend", "cloud"]}[case]
    assert _status(*argv) == Exit(130, "", f"已停止，本命令没有改动 run {run_id} 的记录。\n")


@pytest.mark.parametrize("machine", [False, True], ids=["text", "json"])
@pytest.mark.parametrize(("signum", "rc"), [(signal.SIGINT, 130), (signal.SIGTERM, 143)], ids=["SIGINT", "SIGTERM"])
def test_status_wait_interrupted_during_a_settle_whose_report_cannot_be_written_says_why(machine, signum, rc, tmp_path,
                                                                                        holders, monkeypatch, clock):
    """处置中途收到中断、处置写成而报告写不进（报告的落点被一个目录占着）：被打断时的那一句除了已记为已结束，还带上报告没有生成及
    原因。这一半是诊断，两种输出方式都给，被打断时也不省；标准输出为空，退出码按信号取。原因里临时文件名的随机部分按形态比。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()
    (root / run_id / "manifest.json").mkdir()
    _signal_inside_end_run(monkeypatch, signum=signum)
    argv = [run_id, "--report-dir", str(root), "--wait"] + (["--json"] if machine else [])
    assert typed(_status(*argv)) == Exit(rc, "", matching_text(
        re.escape(f"已停止：本命令已把 run {run_id} 记为已结束，报告没有生成：") + _report_failure(root, run_id)
        + re.escape(f"；可用 gherkai status {run_id} --backend local --report-dir {root} 查看。\n")))
    assert _record(root, run_id) == _settled_record(run_id, *EXITED)
    assert not (root / run_id / "index.html").exists()


@pytest.mark.parametrize("zone, local", [pytest.param("Asia/Shanghai", "2030-01-01 09:05:00", id="east8"),
                                         pytest.param("UTC", "2030-01-01 01:05:00", id="utc")])
def test_status_wait_tells_again_when_the_lock_error_code_changes_and_once_per_code(tmp_path, holders, monkeypatch,
                                                                                    request, zone, local):
    """等待中的说明按结构化的原因与错误码去重：加锁失败的错误码不变时连续多轮只说明一次，错误码变了（ENOLCK 变为 EOPNOTSUPP）再说明
    一次；期限读得出，墙钟过了期限加 300 秒的那一轮按期限处置。不阻塞的 flock 换成按轮次给出错误码的替身（错误的归类是我们的逻辑）。
    说明里点名的时刻是期限加 300 秒换算到本机时区、写到秒（ADR 0047「渲染面单点」条），本机时区东八区与 UTC 各一组。照记录回显的
    键值行保留记录里的 ISO 原值，不换算。"""
    import fcntl
    import time as _time

    monkeypatch.setenv("TZ", zone)
    _time.tzset()
    request.addfinalizer(lambda: (monkeypatch.undo(), _time.tzset()))

    real_flock = fcntl.flock
    tries: list = []

    def flock(fd, op):
        if op & fcntl.LOCK_NB:
            tries.append(op)
            code = errno.ENOLCK if len(tries) <= 3 else errno.EOPNOTSUPP
            raise OSError(code, os.strerror(code))
        return real_flock(fd, op)

    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    deadline = datetime(2030, 1, 1, 1, 0, 0, tzinfo=timezone.utc)
    _create(root, run_id, holders, deadline=deadline)
    clock = {"now": deadline}
    monkeypatch.setattr(compose, "now", lambda: clock["now"])
    monkeypatch.setattr(fcntl, "flock", flock)
    _polls(monkeypatch, lambda n: clock.update(now=deadline + timedelta(seconds=300, microseconds=1)) if n == 6 else None)
    got = _status(run_id, "--report-dir", str(root), "--wait")
    tail = f"）。到 {local} 仍没有结束时，本命令把它记为已超过允许运行的时间；可按 Ctrl-C 停止等待。\n"
    head = f"无法确认执行 run {run_id} 的 gherkai 进程是否还在（在 run 目录上加锁失败："
    assert len(tries) == 7
    assert (got.code, parse_output(got.out), got.err) == (
        1, _settled_lines(run_id, OVERDUE[0], ended_at="2030-01-01T01:05:00.000001+00:00"),
        f"{head}{os.strerror(errno.ENOLCK)}{tail}{head}{os.strerror(errno.EOPNOTSUPP)}{tail}"
        f"本命令已把 run {run_id} 记为已结束：已超过允许运行的时间。\n" + _pointers(root, run_id))


@pytest.mark.skipif(os.geteuid() == 0, reason="root 不受目录权限限制")
def test_status_wait_record_failure_that_comes_with_an_interrupt_ends_as_the_failure(tmp_path, holders, monkeypatch):
    """处置期间收到 Ctrl-C、这次处置又以读写记录失败结束（run 目录权限 0o300，打开它失败）：按读写失败那一句以 2 结束，不另给中断的那一句；
    记录字节不变。"""
    from gherkai_runtime import settle

    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()
    before = tree(root / run_id)
    real_settle = settle.settle_run

    def settle_run(*a, **k):
        signal.raise_signal(signal.SIGINT)
        return real_settle(*a, **k)

    monkeypatch.setattr(settle, "settle_run", settle_run)
    (root / run_id).chmod(0o300)
    try:
        got = _status(run_id, "--report-dir", str(root), "--wait")
    finally:
        (root / run_id).chmod(0o755)
    assert got == Exit(2, "", (
        f"读写 run {run_id} 的记录失败：[Errno {errno.EACCES}] {os.strerror(errno.EACCES)}: '{root.resolve() / run_id}'。"
        f"本命令没有把它记为已结束；请检查报告目录 {root.resolve()} 的读写权限后重新执行。\n"))
    assert tree(root / run_id) == before


@pytest.mark.parametrize("machine", [False, True], ids=["text", "json"])
def test_status_wait_ctrl_c_while_showing_the_run_does_not_change_the_result(machine, tmp_path, holders, monkeypatch, clock):
    """处置之后、显示期间才收到的 Ctrl-C（这里在生成显示内容的那一步发出真实的 SIGINT）没有让命令少做事：照常显示，按 run 的状态给退出码
    （aborted 为 1），没有停止等待的说明。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()
    real_text, real_doc = m.render.render_run_state, m.render.status_to_dict

    def text(state):
        signal.raise_signal(signal.SIGINT)
        return real_text(state)

    def doc(state, **kwargs):
        signal.raise_signal(signal.SIGINT)
        return real_doc(state, **kwargs)

    monkeypatch.setattr(m.render, "render_run_state", text)
    monkeypatch.setattr(m.render, "status_to_dict", doc)
    got = _status(run_id, "--report-dir", str(root), "--wait", *(["--json"] if machine else []))
    if machine:
        assert (got.code, json_doc(got.out), got.err) == (1, _settled_document(root, run_id, *EXITED), "")
    else:
        assert (got.code, parse_output(got.out), got.err) == (
            1, _settled_lines(run_id, EXITED[0]), _settled_notice(run_id) + _pointers(root, run_id))


# ---- 进入命令时已被忽略的信号；恢复处理器的次序 ----
# 进入命令时已被设为忽略的信号不装处理器、保持忽略（非交互 shell 的后台作业即是如此）；恢复时先 SIGTERM、后 SIGINT，恢复 SIGINT 之后
# 才到的 SIGINT 不会使 SIGTERM 留在只记标志的处理器上（ADR 0054 决策八「中断」）。信号都是真实的（`signal.raise_signal`）。

@pytest.fixture
def sigint_ignored():
    """在用例期间把 SIGINT 设为忽略，像非交互 shell 起的后台作业那样；用例结束时恢复。"""
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


def test_settle_runs_keeps_an_ignored_sigint_ignored(tmp_path, holders, monkeypatch, sigint_ignored):
    """SIGINT 进入命令时已被忽略：第一个 run 的结束写里收到的 SIGINT 不被记下，两个 run 都处理完，以 0 结束、没有停止的说明；命令结束之后
    SIGINT 仍是忽略。"""
    root = tmp_path / "reports"
    first, second = "20300102T000000Z-aaaaaa", "20300101T000000Z-aaaaaa"
    _create(root, first, holders).release()
    _create(root, second, holders).release()
    calls = _signal_inside_end_run(monkeypatch)
    got = _settle("--report-dir", str(root), "--json")
    assert calls == [first, second]
    assert (got.code, json_doc(got.out), got.err) == (0, _local_settle_document(root, [
        {"run_id": first, "outcome": "settled", "reason": "advancer_exited", "report_written": True},
        {"run_id": second, "outcome": "settled", "reason": "advancer_exited", "report_written": True}], listed=True), "")
    assert signal.getsignal(signal.SIGINT) is signal.SIG_IGN


def test_settle_runs_with_sigint_ignored_still_records_sigterm(tmp_path, holders, monkeypatch, sigint_ignored):
    """只有被忽略的那一个保持忽略：SIGINT 被忽略、SIGTERM 没有，第一个 run 的结束写里收到的 SIGTERM 照常被记下，第二个 run 没有处理，
    以 143 结束；命令结束之后 SIGINT 仍是忽略，SIGTERM 恢复原状。"""
    root = tmp_path / "reports"
    first, second = "20300102T000000Z-aaaaaa", "20300101T000000Z-aaaaaa"
    _create(root, first, holders).release()
    _create(root, second, holders).release()
    untouched = tree(root / second)
    before = signal.getsignal(signal.SIGTERM)
    _signal_inside_end_run(monkeypatch, signum=signal.SIGTERM)
    got = _settle("--report-dir", str(root), "--json")
    assert (got.code, json_doc(got.out), got.err) == (143, _local_settle_document(root, [
        {"run_id": first, "outcome": "settled", "reason": "advancer_exited", "report_written": True}], listed=True),
        "已停止：上面列出的已处理完，其余的没有处理；可以再执行同一条命令。\n")
    assert tree(root / second) == untouched
    assert signal.getsignal(signal.SIGINT) is signal.SIG_IGN and signal.getsignal(signal.SIGTERM) is before


def test_status_wait_keeps_an_ignored_sigint_ignored(tmp_path, holders, monkeypatch, sigint_ignored, clock):
    """SIGINT 进入命令时已被忽略：等待的间隔里收到的 SIGINT 不使它停止等待；持有者放开之后的那次轮询照常处置并显示，退出码按 run 的
    状态（1）；命令结束之后 SIGINT 仍是忽略。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    holder = _create(root, run_id, holders)

    def on_poll(n):
        signal.raise_signal(signal.SIGINT)
        if n == 2:
            holder.release()

    polls = _polls(monkeypatch, on_poll)
    got = _status(run_id, "--report-dir", str(root), "--wait")
    assert polls == [1.0, 1.0]
    assert (got.code, parse_output(got.out), got.err) == (
        1, _settled_lines(run_id, EXITED[0]), _settled_notice(run_id) + _pointers(root, run_id))
    assert signal.getsignal(signal.SIGINT) is signal.SIG_IGN


def _sigint_right_after_restoring_it(monkeypatch) -> list:
    """命令恢复 SIGINT 的那一次设置处置刚完成，就给本进程发一次真实的 SIGINT（信号恰在此刻到达）：原处置是缺省的处理器，它随即抛出
    KeyboardInterrupt。只认装上只记标志的处理器之后、把 SIGINT 换回别的处理器的第一次（之后用例收尾时恢复处置的那一次不算）；返回
    记下各次注入的列表。"""
    real_signal = signal.signal
    injected: list = []
    armed: list = []

    def set_disposition(signum, handler):
        old = real_signal(signum, handler)
        if signum == signal.SIGINT:
            if isinstance(getattr(handler, "__self__", None), m._InterruptState):
                armed.append(True)
            elif armed and not injected:
                injected.append(handler)
                signal.raise_signal(signal.SIGINT)
        return old

    monkeypatch.setattr(signal, "signal", set_disposition)
    return injected


def test_status_wait_interrupted_right_after_restoring_says_what_it_did(tmp_path, holders, monkeypatch, clock):
    """本命令已把 run 记为已结束并显示之后，恢复处理器时恰在恢复 SIGINT 之后收到 SIGINT：两个信号的处置都已复原（先恢复 SIGTERM，
    它不会留在只记标志的处理器上）；接住这个中断时的说明与刚显示的状态一致，说已把它记为已结束，不说没有改动记录；130。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()
    before = signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)
    injected = _sigint_right_after_restoring_it(monkeypatch)
    got = _status(run_id, "--report-dir", str(root), "--wait")
    assert injected == [before[0]]
    assert (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)) == before
    assert (got.code, parse_output(got.out), got.err) == (130, _settled_lines(run_id, EXITED[0]), (
        _settled_notice(run_id) + _pointers(root, run_id)
        + f"已停止：本命令已把 run {run_id} 记为已结束，可用 gherkai status {run_id} --backend local --report-dir {root} 查看。\n"))
    assert _record(root, run_id) == _settled_record(run_id, *EXITED)


def test_settle_runs_interrupted_right_after_restoring_leaves_no_handler_behind(tmp_path, capsys, holders, monkeypatch):
    """`settle-runs` 处理完、恢复处理器时恰在恢复 SIGINT 之后收到 SIGINT：这个中断落在命令的处理之外，以 KeyboardInterrupt 冒出 main；
    两个信号的处置都已复原，SIGTERM 不留在只记标志的处理器上；输出在恢复之前已经写完。共用的执行入口把从入口冒出的 KeyboardInterrupt
    当作用例失败，这里要核的正是它冒出，所以直接调用 main、从 capsys 读两条流。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()
    before = signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)
    _sigint_right_after_restoring_it(monkeypatch)
    with pytest.raises(KeyboardInterrupt):
        m.main(["settle-runs", "--report-dir", str(root), "--json"])
    assert (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)) == before
    written = capsys.readouterr()
    assert (json_doc(written.out), written.err) == (_local_settle_document(root, [
        {"run_id": run_id, "outcome": "settled", "reason": "advancer_exited", "report_written": True}], listed=True), "")


def test_status_wait_on_a_finished_run_neither_checks_the_filesystem_nor_tries_the_lock(tmp_path, holders, monkeypatch):
    """已结束的 run：直接渲染、按终态给退出码，不做边界检查、不碰锁（取文件系统类型一调用即失败，照样渲染）。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders, statuses=(Status.FAILED,))

    def no_check(fd):
        raise AssertionError("已结束的 run 不做边界检查")

    monkeypatch.setattr(run_dir, "filesystem_type", no_check)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("已结束的 run 不等待"))
    got = _status(run_id, "--report-dir", str(root), "--wait")
    assert (got.code, parse_output(got.out), got.err) == (
        1, [f"run {run_id}: failed", Table(JOB_TABLE, [["f.feature:0", "failed", "-"]])], _pointers(root, run_id))


@pytest.mark.parametrize("machine", [False, True], ids=["text", "json"])
@pytest.mark.parametrize("damage", list(_REST_DAMAGE))
def test_status_wait_on_a_finished_run_whose_rest_cannot_be_parsed_shows_it_like_status(damage, machine, tmp_path,
                                                                                       holders, monkeypatch):
    """run 级状态已是终态（failed）、其余部分解析不了：等待中的 status --wait（人读与 --json）不等待、不取文件系统类型（不做边界检查、
    不碰锁），处置读一次运行态、给出已结束，随后照不带 --wait 的 status 的规则显示（ADR 0054 决策八「等待中的 status --wait」）。显示要
    完整的运行态、读不出，所以以退出码 2 结束、标准输出为空，标准错误只有运行态读不出的那一句，括号里是完整解析说读不出的那一项（不带
    解释器或枚举的报错原文）；不带 --wait 的 status 与 explain 对同一记录给出同样的三项。记录字节不变。"""
    root = tmp_path / "reports"
    run_id = _finished_with_a_damaged_rest(root, holders, damage)
    before = tree(root / run_id)
    checked: list = []
    allowed = run_dir.ALLOWED_FILESYSTEMS[sys.platform][0]
    monkeypatch.setattr(run_dir, "filesystem_type", lambda fd: checked.append(fd) or allowed)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("已结束的 run 不等待"))
    json_flag = ["--json"] if machine else []
    expected = Exit(2, "", _cannot_show(root, run_id, _REST_DAMAGE_WHY[damage]))
    with file_ops(root) as opens:
        assert cli_exit(["status", run_id, "--report-dir", str(root), "--wait", *json_flag]) == expected
    # 报告目录本身一次；处置与显示各读一次提交记录与运行态；run 目录本身没有打开
    reads = [FileOp("open", f"{run_id}/run_meta.json", "O_RDONLY"), FileOp("open", f"{run_id}/run_state.json", "O_RDONLY")]
    assert (opens, checked) == ([FileOp("opendir", ".", "O_RDONLY"), *reads, *reads], [])
    assert cli_exit(["status", run_id, "--report-dir", str(root), *json_flag]) == expected
    assert cli_exit(["explain", run_id, "--report-dir", str(root)]) == expected
    assert tree(root / run_id) == before


_DISPLAY_COMMANDS = (["status"], ["status", "--json"], ["status", "--wait"], ["status", "--wait", "--json"], ["explain"])
_DISPLAY_IDS = ["status", "status-json", "status-wait", "status-wait-json", "explain"]


def _cannot_show(root: Path, run_id: str, why: str) -> str:
    """本机的查看命令对运行态读不出的 run 写到标准错误的整份内容（一行，括号里是 why）。"""
    return (f"run {run_id} 的运行状态记录读不出（{why}），本命令不能显示它：settle-runs 与 status --wait 不改动这个 run 的记录，"
            f"确认不需要之后可以手工移走 run 目录 {root.resolve() / run_id}。\n")


@pytest.mark.parametrize("command", _DISPLAY_COMMANDS, ids=_DISPLAY_IDS)
@pytest.mark.parametrize("jobs", [{}, ""], ids=["an-empty-map", "an-empty-string"])
def test_jobs_that_are_an_empty_map_or_an_empty_string_are_unreadable_for_every_display_command(jobs, command, tmp_path,
                                                                                                holders, monkeypatch):
    """已结束（failed）的 run 的 jobs 是空映射或空串（不是列表，迭代起来却是空的）：不读成没有 job。不带 --wait 的 status（人读与
    --json）、等待中的 status --wait（人读与 --json）与 explain 都以退出码 2 结束，标准输出为空，标准错误是运行态读不出的那一句，括号里
    是 job 清单的那一句；记录字节不变。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders, statuses=(Status.FAILED, Status.PASSED)).release()
    path = root / run_id / "run_state.json"
    path.write_text(json.dumps({**json_doc(path.read_bytes().decode("utf-8"), end="").value, "jobs": jobs}), encoding="utf-8")
    before = tree(root / run_id)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("已结束的 run 不等待"))
    expected_err = (f"run {run_id} 的运行状态记录读不出（job 清单缺失或形态不对），本命令不能显示它：settle-runs 与 status --wait "
                    f"不改动这个 run 的记录，确认不需要之后可以手工移走 run 目录 {root.resolve() / run_id}。\n")
    argv = [command[0], run_id, *command[1:], "--report-dir", str(root)]
    assert cli_exit(argv) == Exit(2, "", expected_err)
    assert tree(root / run_id) == before


@pytest.mark.parametrize("command", _DISPLAY_COMMANDS, ids=_DISPLAY_IDS)
def test_jobs_that_are_an_empty_list_are_shown_as_no_jobs_by_every_display_command(command, tmp_path, holders,
                                                                                   monkeypatch):
    """已结束（failed）的 run 的 jobs 是空列表：合乎约定，五种显示调用照常显示这个 run，没有 job：status 按终态以 1 结束，人读形态的
    标准错误是空行之后的三行指针，--json 的标准输出读成的值与整份文档相等，每个值连同类型（认领计数是整数 0，不是 0.0 或 false）；explain 以 0
    结束；记录字节不变。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders, statuses=(Status.FAILED, Status.PASSED)).release()
    path = root / run_id / "run_state.json"
    path.write_text(json.dumps({**json_doc(path.read_bytes().decode("utf-8"), end="").value, "jobs": []}), encoding="utf-8")
    before = tree(root / run_id)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("已结束的 run 不等待"))
    uri = (root.resolve() / run_id).as_uri()
    human_err = f"\n报告: {uri}/index.html\n运行元信息: {uri}/run_meta.json、{uri}/run_state.json\n判定明细: {uri}/jobs\n"
    document = {"run_id": run_id, "status": "failed", "started_at": "2030-01-01T00:00:00+00:00", "claim_count": 0, "jobs": [],
                "deadline_at": "2100-01-01T00:00:00+00:00",
                "artifacts": {"run_meta": f"{uri}/run_meta.json", "run_state": f"{uri}/run_state.json", "jobs_dir": f"{uri}/jobs",
                              "report_index": f"{uri}/index.html"}}
    if command == ["explain"]:
        expected = (0, f"run {run_id}  status=failed\n", "")
    elif "--json" in command:
        expected = (1, document, "")
    else:
        expected = (1, f"run {run_id}: failed\n", human_err)
    argv = [command[0], run_id, *command[1:], "--report-dir", str(root)]
    got = cli_exit(argv)
    assert (got.code, json_doc(got.out) if "--json" in command else got.out, got.err) == expected
    assert tree(root / run_id) == before


def _damaged_just_before_the_end_write(monkeypatch, root: Path, run_id: str) -> list:
    """钩在结束写入口上（处置读运行态之后、结束写之前）：第一次结束写之前把运行态改成 run 级状态已是终态（aborted）、其余部分解析不了
    （没有 jobs）的记录，再交给真实的结束写；返回改后的运行态字节（改过之后才有一项）。改后的字节在装上钩子时按当时的运行态算好，钩子
    只写一次运行态文件。结束写第一次用到时建出短锁的锁文件，它不是记录，所以比的是运行态文件本身。"""
    path = root / run_id / "run_state.json"
    d = json_doc(path.read_bytes().decode("utf-8"), end="").value
    d["status"] = "aborted"
    d.pop("jobs")
    damaged_bytes = json.dumps(d).encode("utf-8")
    real_end_run = LocalRunStore.end_run
    damaged: list = []

    def end_run(self, rid, ending, *, ended_at):
        if not damaged:
            path.write_bytes(damaged_bytes)
            damaged.append(damaged_bytes)
        return real_end_run(self, rid, ending, ended_at=ended_at)

    monkeypatch.setattr(LocalRunStore, "end_run", end_run)
    return damaged


def test_settle_runs_finds_a_run_ended_with_a_damaged_rest_before_its_end_write_already_finished(tmp_path, holders,
                                                                                               monkeypatch):
    """处置读运行态之后、结束写之前，别处把这个 run 记为已结束、记录随后被改坏（run 级状态为 aborted，没有 jobs）：结束写按已结束写不成、
    不改记录，重读按 run 级状态读出已结束（ADR 0054 决策六末条）。settle-runs <id> --json 以退出码 0 结束、标准错误为空，它的原因是
    already_finished；运行态是改后的那份，提交记录不变，没有生成报告。交错用钩子固定在结束写入口上。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()  # 管它的进程已退出：处置走到结束写
    before = tree(root / run_id)
    damaged = _damaged_just_before_the_end_write(monkeypatch, root, run_id)
    got = cli_exit(["settle-runs", run_id, "--report-dir", str(root), "--json"])
    runs = [{"run_id": run_id, "outcome": "skipped", "reason": "already_finished"}]
    assert (got.code, json_doc(got.out), got.err) == (0, _local_settle_document(root, runs), "")
    # 结束写第一次用到时建出的短锁的锁文件是空文件，不是记录
    assert len(damaged) == 1 and tree(root / run_id) == {**before, "run_state.json": File(damaged[0]), ".runstate.lock": File(b"")}


@pytest.mark.parametrize("machine", [False, True], ids=["text", "json"])
def test_status_wait_finds_a_run_ended_with_a_damaged_rest_before_its_end_write_already_finished(machine, tmp_path,
                                                                                               holders, monkeypatch):
    """等待中的 status --wait（人读与 --json）在同一交错下：这次处置给出已结束（结束写写不成之后重读一次运行态），随后照不带 --wait 的
    status 的规则显示，即再读一次提交记录与运行态。完整的运行态读不出，所以以退出码 2 结束、标准输出为空，标准错误只有运行态读不出的
    那一句（括号里是 job 清单的那一句），不说本命令把它记为已结束；运行态是改后的那份，没有生成报告；随后不带 --wait 的 status 给出
    同样的三项。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()
    before = tree(root / run_id)
    damaged = _damaged_just_before_the_end_write(monkeypatch, root, run_id)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("已结束的 run 不等待"))
    json_flag = ["--json"] if machine else []
    expected = Exit(2, "", _cannot_show(root, run_id, "job 清单缺失或形态不对"))
    with file_ops(root) as opens:
        assert cli_exit(["status", run_id, "--report-dir", str(root), "--wait", *json_flag]) == expected
    meta, state = FileOp("open", f"{run_id}/run_meta.json", "O_RDONLY"), FileOp("open", f"{run_id}/run_state.json", "O_RDONLY")
    assert opens == [
        FileOp("opendir", ".", "O_RDONLY"), meta, state,  # 报告目录本身；处置读提交记录与运行态（未结束）
        FileOp("opendir", run_id, "O_RDONLY"),  # 未结束：打开 run 目录做边界检查与试拿
        FileOp("open", f"{run_id}/run_state.json", "O_WRONLY|O_CREAT|O_TRUNC"),  # 钩子写下改后的运行态
        FileOp("open", f"{run_id}/.runstate.lock", "O_WRONLY|O_CREAT|O_TRUNC"), state,  # 结束写取短锁、读到已结束，不写
        state,  # 结束写写不成之后的重读，按 run 级状态得已结束
        meta, state]  # 照不带 --wait 的 status 显示：提交记录与运行态各读一次
    assert len(damaged) == 1 and tree(root / run_id) == {**before, "run_state.json": File(damaged[0]), ".runstate.lock": File(b"")}
    assert cli_exit(["status", run_id, "--report-dir", str(root), *json_flag]) == expected


def test_settle_runs_whose_end_write_found_no_state_and_then_an_unreadable_one_says_unreadable(tmp_path, holders,
                                                                                             monkeypatch):
    """结束写没有写成（结束写之前运行态被删去），重读之前这个名字下出现一条 run 未结束（running）、jobs 为字符串「坏了」的运行态：
    settle-runs <id> --json 以退出码 0 结束、标准错误为空，它的原因是 unreadable，不当作已结束，也不当作这个名字下已没有 run；记录保持
    那条读不出的。交错用钩子固定在结束写入口上。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()  # 管它的进程已退出：处置走到结束写
    before = tree(root / run_id)
    path = root / run_id / "run_state.json"
    unreadable = json.dumps({"run_id": run_id, "status": "running", "jobs": "坏了"}).encode("utf-8")
    real_end_run = LocalRunStore.end_run

    def end_run(self, rid, ending, *, ended_at):
        path.unlink()
        written = real_end_run(self, rid, ending, ended_at=ended_at)
        path.write_bytes(unreadable)
        return written

    monkeypatch.setattr(LocalRunStore, "end_run", end_run)
    got = cli_exit(["settle-runs", run_id, "--report-dir", str(root), "--json"])
    runs = [{"run_id": run_id, "outcome": "skipped", "reason": "unreadable"}]
    assert (got.code, json_doc(got.out), got.err) == (0, _local_settle_document(root, runs), "")
    assert tree(root / run_id) == {**before, "run_state.json": File(unreadable), ".runstate.lock": File(b"")}


# 结束写之前把未结束的 run 的运行态改成公共部分读不出的几种改法（作用于解析出的原始记录，run 级状态照旧未结束）
_UNREADABLE_BEFORE_THE_END_WRITE = {
    "scope-id-not-a-string": lambda d: d["jobs"][0].update(scope_id=3),
    "jobs-not-a-container": lambda d: d.update(jobs="坏了"),
}


def _made_unreadable_just_before_the_end_write(monkeypatch, root: Path, damage: str) -> list:
    """钩在结束写入口上（处置读运行态之后、结束写之前）：每个 run 第一次结束写之前按 damage 把它的运行态改成 run 未结束而公共部分读不出，
    再交给真实的结束写；返回各 run 改后的运行态字节（按 run 标识）。"""
    real_end_run = LocalRunStore.end_run
    damaged: dict[str, bytes] = {}

    def end_run(self, rid, ending, *, ended_at):
        if rid not in damaged:
            path = root / rid / "run_state.json"
            d = json_doc(path.read_bytes().decode("utf-8"), end="").value
            _UNREADABLE_BEFORE_THE_END_WRITE[damage](d)
            path.write_text(json.dumps(d), encoding="utf-8")
            damaged[rid] = path.read_bytes()
        return real_end_run(self, rid, ending, ended_at=ended_at)

    monkeypatch.setattr(LocalRunStore, "end_run", end_run)
    return damaged


@pytest.mark.parametrize("damage", list(_UNREADABLE_BEFORE_THE_END_WRITE))
def test_a_run_made_unreadable_just_before_its_end_write_is_said_alike_by_status_wait_and_status(damage, tmp_path,
                                                                                                 holders, monkeypatch):
    """处置读运行态之后、结束写之前，记录被改成 run 未结束而公共部分读不出：结束写按读不出不写。等待中的 status --wait 以退出码 2 结束、
    标准输出为空，标准错误是运行态读不出的那一句（括号里是 job 清单的那一句），与随后不带 --wait 的 status 逐字相同（ADR 0054 决策八
    「等待中的 status --wait」）；settle-runs 给出 unreadable；记录字节不变。交错用钩子固定在结束写入口上。"""
    root = tmp_path / "reports"
    waiting, settling = "20300101T000000Z-aaaaaa", "20300101T000000Z-bbbbbb"
    for run_id in (waiting, settling):
        _create(root, run_id, holders).release()  # 管它的进程已退出：处置走到结束写
    damaged = _made_unreadable_just_before_the_end_write(monkeypatch, root, damage)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("运行态读不出的 run 不等待"))

    expected = Exit(2, "", _cannot_show(root, waiting, "job 清单缺失或形态不对"))
    assert cli_exit(["status", waiting, "--report-dir", str(root), "--wait"]) == expected
    assert cli_exit(["status", waiting, "--report-dir", str(root)]) == expected
    got = cli_exit(["settle-runs", settling, "--report-dir", str(root), "--json"])
    runs = [{"run_id": settling, "outcome": "skipped", "reason": "unreadable"}]
    assert (got.code, json_doc(got.out), got.err) == (0, _local_settle_document(root, runs), "")
    assert {rid: (root / rid / "run_state.json").read_bytes() for rid in damaged} == damaged
    assert set(damaged) == {waiting, settling}


# 未结束的 run 的几种不合约定的运行态：job 条目的 scope_id 不是字符串（公共部分读不出；按本格式完整解析同样读不出，说明是公共部分先给出
# 的那一句），或文件在而内容不是对象（JSON 的 null，只有文件不在才算不存在）
_UNREADABLE_UNFINISHED = {
    "scope-id-not-a-string": lambda path: path.write_text(json.dumps(
        {**json_doc(path.read_bytes().decode("utf-8"), end="").value,
         "jobs": [{"scope_id": 3, "status": "running"}, {"scope_id": "f.feature:1", "status": "pending"}]}), encoding="utf-8"),
    "json-null": lambda path: path.write_text("null", encoding="utf-8"),
}
# 上面几种改法下括号里的那一句：scope_id 不是字符串由公共部分挡下，说的是 job 清单的形态；null 不是对象（不说成没有这个 run）
_UNREADABLE_UNFINISHED_WHY = {"scope-id-not-a-string": "job 清单缺失或形态不对", "json-null": "运行态不是对象"}


@pytest.mark.parametrize("damage", list(_UNREADABLE_UNFINISHED))
def test_every_command_says_the_same_about_an_unfinished_run_whose_common_part_cannot_be_read(damage, tmp_path,
                                                                                            holders, monkeypatch):
    """未结束的 run 的运行态公共部分读不出（job 条目的 scope_id 不是字符串，按本格式完整解析同样读不出，说明是公共部分先给出的那一句；
    或内容是 JSON 的 null）：不带 --wait 的 status、等待中的 --wait 与 explain 都以退出码 2 结束、标准输出为空，标准错误是运行态读不出
    的那一句，括号里说读不出的是什么（ADR 0054 决策八「等待中的 status --wait」：说明与不带 --wait 的 status 相同）；settle-runs <id>
    --json 以退出码 0 结束、标准错误为空，给出 unreadable，不打开 run 目录（不进入锁与期限的判断）；都不改动记录。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders, deadline=PAST).release()
    _UNREADABLE_UNFINISHED[damage](root / run_id / "run_state.json")
    before = tree(root / run_id)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("运行态读不出的 run 不等待"))
    expected = Exit(2, "", _cannot_show(root, run_id, _UNREADABLE_UNFINISHED_WHY[damage]))
    for argv in (["status", run_id], ["status", run_id, "--wait"], ["explain", run_id]):
        assert cli_exit([*argv, "--report-dir", str(root)]) == expected, argv
    with file_ops(root) as opens:
        got = cli_exit(["settle-runs", run_id, "--report-dir", str(root), "--json"])
    runs = [{"run_id": run_id, "outcome": "skipped", "reason": "unreadable"}]
    assert (got.code, json_doc(got.out), got.err, opens) == (0, _local_settle_document(root, runs), "", _given_run_opens(run_id))
    assert tree(root / run_id) == before


def test_status_on_a_run_whose_state_file_is_absent_says_the_run_is_not_found(tmp_path, holders):
    """未结束的 run 目录与提交记录都在、run_state.json 不在：status 以退出码 2 结束、标准输出为空，标准错误是找不到这个 run 的那一句。
    只有文件不在读作不存在；文件在而内容是 JSON 的 null 读作运行态读不出（`json-null` 一种，见
    test_every_command_says_the_same_about_an_unfinished_run_whose_common_part_cannot_be_read）。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders, deadline=PAST).release()
    (root / run_id / "run_state.json").unlink()
    assert cli_exit(["status", run_id, "--report-dir", str(root)]) == Exit(
        2, "", f"未找到 run：{run_id}（--report-dir 是否与产生这个 run 的 run 或 submit 一致？）\n")


def test_well_formed_runs_read_alike_on_every_command(tmp_path, holders):
    """合乎约定的记录照常读出：未结束的 run，status 与 explain 照常显示；已结束的 run，status 与 status --wait 显示相同、按终态给退出码，
    settle-runs 给出 already_finished。"""
    root = tmp_path / "reports"
    running, failed = "20300101T000000Z-aaaaaa", "20300101T000000Z-bbbbbb"
    _create(root, running, holders)
    _create(root, failed, holders, statuses=(Status.FAILED, Status.PASSED))
    got = _status(running, "--report-dir", str(root))
    assert (got.code, parse_output(got.out), got.err) == (0, [
        f"run {running}: running", Table(JOB_TABLE, [["f.feature:0", "running", "-"], ["f.feature:1", "pending", "-"]])], "")
    assert cli_exit(["explain", running, "--report-dir", str(root)]) == Exit(0, "", (
        f"判定明细尚未落地，可先用 gherkai status {running} --backend local --report-dir {root.resolve()} --wait 等到终态\n"))
    for flags in ((), ("--wait",)):
        got = _status(failed, "--report-dir", str(root), *flags)
        assert (got.code, parse_output(got.out), got.err) == (1, [
            f"run {failed}: failed", Table(JOB_TABLE, [["f.feature:0", "failed", "-"], ["f.feature:1", "passed", "-"]])],
            _pointers(root, failed)), flags
    got = cli_exit(["settle-runs", failed, "--report-dir", str(root), "--json"])
    runs = [{"run_id": failed, "outcome": "skipped", "reason": "already_finished"}]
    assert (got.code, json_doc(got.out), got.err) == (0, _local_settle_document(root, runs), "")


def test_status_wait_refuses_a_run_dir_outside_the_supported_filesystems(tmp_path, holders, monkeypatch):
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()
    before = tree(root / run_id)
    monkeypatch.setattr(run_dir, "filesystem_type", lambda fd: "nfs")
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("run 目录不过边界检查时不等待"))
    assert _status(run_id, "--report-dir", str(root), "--wait") == Exit(2, "", (
        f"run 目录 {root.resolve() / run_id} 所在的文件系统是 nfs，本机后端不支持：在这样的目录上无法确认执行 run 的 gherkai 进程是否还在，"
        f"本命令不等待它，也没有改动它的记录。请把报告目录（--report-dir 选项，或配置文件里的 report-dir）换到本机磁盘上的目录"
        f"（{SUPPORTED_FILESYSTEMS}）；多台机器共用运行记录请用云端后端。\n"))
    assert tree(root / run_id) == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root 不受目录权限限制")
def test_status_wait_exits_2_when_the_record_cannot_be_read_or_written(tmp_path, holders, monkeypatch):
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()
    before = tree(root / run_id)
    (root / run_id).chmod(0o300)
    try:
        got = _status(run_id, "--report-dir", str(root), "--wait")
    finally:
        (root / run_id).chmod(0o755)
    assert got == Exit(2, "", (
        f"读写 run {run_id} 的记录失败：[Errno {errno.EACCES}] {os.strerror(errno.EACCES)}: '{root.resolve() / run_id}'。"
        f"本命令没有把它记为已结束；请检查报告目录 {root.resolve()} 的读写权限后重新执行。\n"))
    assert tree(root / run_id) == before


def test_status_wait_exits_2_when_the_run_is_deleted_while_waiting(tmp_path, holders, monkeypatch):
    import shutil

    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders)
    _polls(monkeypatch, lambda n: shutil.rmtree(root / run_id) if n == 2 else None)
    assert _status(run_id, "--report-dir", str(root), "--wait") == Exit(
        2, "", f"未找到 run：{run_id}（--report-dir 是否与产生这个 run 的 run 或 submit 一致？）\n")


# ---- 不带 --wait 的 status（本机） ----

def test_status_without_wait_on_an_unreadable_state_exits_2_with_what_to_do(tmp_path, holders):
    """本机不带 --wait 的 status 遇到不是合法 JSON 的运行态：以退出码 2 结束、标准输出为空，标准错误只有运行态读不出的那一句，括号里是
    产品语言的一句；记录字节不变。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()
    (root / run_id / "run_state.json").write_text("{broken", encoding="utf-8")
    before = tree(root / run_id)
    why = "运行态不是合法的 JSON"  # 解析器的报错原文不进说明
    assert cli_exit(["status", run_id, "--report-dir", str(root)]) == Exit(2, "", _cannot_show(root, run_id, why))
    assert tree(root / run_id) == before


def test_explain_on_an_unreadable_state_exits_2_with_the_same_sentence_as_status(tmp_path, holders):
    """本机 `explain` 遇到解析不了的运行态：以退出码 2 结束、标准输出为空，标准错误只有与本机 `status` 相同的那一句（没有回溯）；记录
    字节不变。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()
    (root / run_id / "run_state.json").write_text("{broken", encoding="utf-8")
    before = tree(root / run_id)
    why = "运行态不是合法的 JSON"  # 解析器的报错原文不进说明
    assert cli_exit(["explain", run_id, "--report-dir", str(root)]) == Exit(2, "", _cannot_show(root, run_id, why))
    assert tree(root / run_id) == before


@pytest.mark.parametrize("case", list(NON_STANDARD_STATE))
def test_explain_on_a_state_that_is_not_standard_json_exits_2_with_the_same_sentence_as_status(case, tmp_path, holders):
    """本机 explain 与 explain --json 遇到按标准 JSON 读不成的运行态（run 已结束、job 是 passed）：与本机 status 同一句、退出码 2、
    标准输出为空，记录字节不变。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders, statuses=(Status.PASSED,)).release()
    extra, why = NON_STANDARD_STATE[case]
    _append_to_state(root, run_id, extra)
    before = tree(root / run_id)
    told = (f"run {run_id} 的运行状态记录读不出（{why}），本命令不能显示它：settle-runs 与 status --wait 不改动这个 run 的记录，"
            f"确认不需要之后可以手工移走 run 目录 {root.resolve() / run_id}。\n")
    for flags in ((), ("--json",)):
        assert cli_exit(["explain", run_id, "--report-dir", str(root), *flags]) == Exit(2, "", told), flags
    assert tree(root / run_id) == before


# 运行态里字符串字段类型不对的几种改法（作用于解析出的原始记录，run 级状态照旧）
_WRONGLY_TYPED = {
    "mixed-scope-id-types": lambda d: d["jobs"][0].update(scope_id=1),
    "session-id-a-number": lambda d: d["jobs"][0].update(session_id=7),
    "run-message-a-number": lambda d: d.update(message=5),
}

# 上面几种改法下括号里的那一句，按（已结束，未结束）：点名出错的 job（job 条目里的字段）、字段与规则。未结束的 run 里 scope_id 混着
# 整数时由公共部分先挡下，说的是 job 清单的形态
_WRONGLY_TYPED_WHY = {
    "mixed-scope-id-types": ("运行态里 job 条目的 scope_id 须为字符串", "job 清单缺失或形态不对"),
    "session-id-a-number": ("运行态里 job f.feature:0 的 session_id 须为字符串",) * 2,
    "run-message-a-number": ("运行态的 message 须为字符串",) * 2,
}


@pytest.mark.parametrize("finished", [True, False], ids=["finished", "unfinished"])
@pytest.mark.parametrize("damage", list(_WRONGLY_TYPED))
def test_a_wrongly_typed_state_field_is_unreadable_alike_for_status_and_explain(damage, finished, tmp_path, holders,
                                                                                monkeypatch):
    """运行态里的字符串字段类型不对（本机 jobs 里 scope_id 混着整数与字符串、会话标识或 run 级说明是数字）：不带 --wait 的 status
    （人读与 --json）、等待中的 status --wait（人读与 --json）与 explain 都以退出码 2 结束、标准输出为空，标准错误是运行态读不出的那一句，
    括号里说哪一项不合（已结束的 run 公共部分不核 jobs，同样如此）。settle-runs <id> --json 对已结束的给 already_finished（只看 run 级
    状态），对未结束的给 unreadable，都不打开 run 目录（不进入锁与期限的判断）；不给 run 标识的 settle-runs --json 不列出已结束的、
    以 unreadable 列出未结束的；两者都以退出码 0 结束、标准错误为空。记录字节不变。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    statuses = (Status.PASSED, Status.FAILED) if finished else (Status.RUNNING, Status.PENDING)
    _create(root, run_id, holders, statuses=statuses).release()
    path = root / run_id / "run_state.json"
    d = json_doc(path.read_bytes().decode("utf-8"), end="").value
    _WRONGLY_TYPED[damage](d)
    path.write_text(json.dumps(d), encoding="utf-8")
    before = tree(root / run_id)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("运行态读不出与已结束的 run 都不等待"))
    expected = Exit(2, "", _cannot_show(root, run_id, _WRONGLY_TYPED_WHY[damage][0 if finished else 1]))
    for command in _DISPLAY_COMMANDS:
        argv = [command[0], run_id, *command[1:], "--report-dir", str(root)]
        assert cli_exit(argv) == expected, argv
    given = [{"run_id": run_id, "outcome": "skipped", "reason": "already_finished" if finished else "unreadable"}]
    with file_ops(root) as opens:
        got = cli_exit(["settle-runs", run_id, "--report-dir", str(root), "--json"])
    assert (got.code, json_doc(got.out), got.err, opens) == (0, _local_settle_document(root, given), "", _given_run_opens(run_id))
    listed = [] if finished else [{"run_id": run_id, "outcome": "skipped", "reason": "unreadable"}]
    got = cli_exit(["settle-runs", "--report-dir", str(root), "--json"])
    assert (got.code, json_doc(got.out), got.err) == (0, _local_settle_document(root, listed, listed=True), "")
    assert tree(root / run_id) == before


# 已结束的 run 的运行态缺一个必填字段的两种改法（作用于解析出的原始记录），与括号里的那一句：缺的是哪一项，job 条目里的字段说是 job 条目
_MISSING_REQUIRED = {
    "scope-id-missing": (lambda d: d["jobs"][0].pop("scope_id"), "运行态里 job 条目的 scope_id 缺失"),
    "run-id-missing": (lambda d: d.pop("run_id"), "运行态的 run_id 缺失"),
}


@pytest.mark.parametrize("command", _DISPLAY_COMMANDS, ids=_DISPLAY_IDS)
@pytest.mark.parametrize("damage", list(_MISSING_REQUIRED))
def test_a_finished_run_whose_state_lacks_a_required_field_is_unreadable_for_every_display_command(damage, command, tmp_path,
                                                                                                    holders, monkeypatch):
    """已结束（failed）的 run 的运行态缺一个必填字段（jobs 第一个条目没有 scope_id，或顶层没有 run_id）：不带 --wait 的 status（人读与
    --json）、等待中的 status --wait（人读与 --json）与 explain 都以退出码 2 结束、标准输出为空，标准错误是运行态读不出的那一句，括号里
    说缺的是哪一项、不是解释器的报错原文；记录字节不变。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders, statuses=(Status.FAILED, Status.PASSED)).release()
    path = root / run_id / "run_state.json"
    damage_record, why = _MISSING_REQUIRED[damage]
    d = json_doc(path.read_bytes().decode("utf-8"), end="").value
    damage_record(d)
    path.write_text(json.dumps(d), encoding="utf-8")
    before = tree(root / run_id)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("已结束的 run 不等待"))
    argv = [command[0], run_id, *command[1:], "--report-dir", str(root)]
    assert cli_exit(argv) == Exit(2, "", _cannot_show(root, run_id, why))
    assert tree(root / run_id) == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root 不受文件权限限制")
def test_status_without_wait_exits_2_when_the_record_cannot_be_read(tmp_path, holders):
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()
    state_file = root / run_id / "run_state.json"
    state_file.chmod(0o000)
    try:
        got = _status(run_id, "--report-dir", str(root))
    finally:
        state_file.chmod(0o644)
    assert got == Exit(2, "", (
        f"读取 run {run_id} 的记录失败：[Errno {errno.EACCES}] {os.strerror(errno.EACCES)}: '{root.resolve() / run_id / 'run_state.json'}'。"
        f"请检查报告目录 {root.resolve()} 的读权限后重新执行。\n"))


@pytest.mark.parametrize("detached", [False, True])
def test_status_without_wait_on_a_pending_run_gives_no_hint(detached, tmp_path, holders):
    """本机不带 --wait 的 status 对全部 job 仍 pending 的 run 不给提示（不论是不是 submit 提交的）：它只读记录、不碰锁。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders, statuses=(Status.PENDING,))
    if detached:
        path = root / run_id / "run_state.json"
        path.write_text(json.dumps({**json_doc(path.read_bytes().decode("utf-8"), end="").value, "detached": True}), encoding="utf-8")
    got = _status(run_id, "--report-dir", str(root))
    assert (got.code, parse_output(got.out), got.err) == (
        0, [f"run {run_id}: pending", Table(JOB_TABLE, [["f.feature:0", "pending", "-"]])], "")


# 终端宽度为 200 时 `gherkai --help` 与两个子命令帮助的整份标准输出（各项说明各占一行）
_TOP_USAGE = ("usage: gherkai [-h] [--version] {run,plan,submit,status,explain,list-runs,settle-runs,list-engines,doctor,"
              "list-deterministic,skill,deploy,destroy} ...\n")
_TOP_HELP = (
    _TOP_USAGE
    + "\n"
    "解析 .feature → 分组 scope → 调度两个 AI 引擎 → 汇总运行结果（会产生真实 AWS 费用）。\n"
    "\n"
    "positional arguments:\n"
    "  {run,plan,submit,status,explain,list-runs,settle-runs,list-engines,doctor,list-deterministic,skill,deploy,destroy}\n"
    "    run                 运行一个或多个 .feature\n"
    "    plan                对 .feature 做用例预检：看 scope/job 分组 + 校验配置，不实际运行（零费用）\n"
    "    submit              [后台运行] 提交 .feature 到后台运行、立即返回 run_id（提交完就走）\n"
    "    status              [后台运行] 查一个 run 的进度/结果（--wait 轮询到完成）\n"
    "    explain             看一个 run 的每步证据：问了 AI 什么、AI 看见了什么、为什么这么判（只读；不表判定，退出码只有 0/2）\n"
    "    list-runs           列出一个后端里的 run（全部未结束的，加最近几条已结束的），用来找回 run_id；只读\n"
    "    settle-runs         把执行它的 gherkai 进程已不在（本机后端）、或到了允许运行的时间之后再过 5 分钟仍未结束的 run 记为已结束；"
    "不给 run_id 时处理这个后端里全部未结束的 run，本机后端另清理建立 run 时中断留下的暂存目录（--dry-run 只判断、不改动）\n"
    "    list-engines        列出两个引擎在本机能否使用：可用、不可用（附原因）或未定位到 worker（附处置指引），以及 worker 的拉起命令与"
    "来源；要拉起每个找到的 worker 问一次能力自述\n"
    "    doctor              自检环境（只读），按参数只查一边：查本机列引擎 worker、steps 目录与 region，查云端列 region、凭证、后端资源"
    "与数据版本、部署工具链；必修项全过则退出码为 0，任一必修项失败则退出码为 2（可选能力缺失只标 -）\n"
    "    list-deterministic  列出指定引擎支持的确定性 step（供 feature 作者复用；零费用）\n"
    "    skill               装给 AI agent 用的 gherkai agent skill（教它怎么驾驭本工具）\n"
    "    deploy              [部署方] 部署/更新云端后端\n"
    "    destroy             [部署方] 拆掉云端后端（数据类资源保留、不随之删）\n"
    "\n"
    "options:\n"
    "  -h, --help            show this help message and exit\n"
    "  --version             show program's version number and exit\n"
)
_CONFIG_HELP = ("  --config FILE         项目配置文件 gherkai.toml 的路径（不给时依次找环境变量 GHERKAI_CONFIG、当前目录的 gherkai.toml；"
                "都没有就不用配置文件）。取值顺序：命令行选项 > 环境变量 > 配置文件 > 内建默认\n")
_SETTLE_RUNS_HELP = (
    "usage: gherkai settle-runs [-h] [--config FILE] [--backend {local,cloud}] [--report-dir DIR] [--dry-run] [--json] [--prefix P] "
    "[--region R] [--profile P] [run_id]\n"
    "\n"
    "positional arguments:\n"
    "  run_id                只处理这一个 run（run 或 submit 打印的 run_id）；不给时处理全部未结束的 run\n"
    "\n"
    "options:\n"
    "  -h, --help            show this help message and exit\n"
    + _CONFIG_HELP
    + "  --backend {local,cloud}\n"
    "                        处理哪个后端里的 run；须与产生这些 run 的 run 或 submit 一致\n"
    "  --report-dir DIR      run 落点（local）/ 后端报告前缀（cloud，记为已结束之后的报告写在这里）——须与产生这些 run 的 run 或 submit 一致\n"
    "  --dry-run             只判断、不改动：列出会记为已结束的 run 与会删除的暂存目录，不写任何记录、不删任何目录\n"
    "  --json                输出机器可读 JSON（所查的落点 + 每个 run 与暂存目录的处理结果）\n"
    "  --prefix P            [cloud] 资源名前缀（据此定位要处理的云端后端）\n"
    "  --region R\n"
    "  --profile P\n"
)
_STATUS_HELP = (
    "usage: gherkai status [-h] [--config FILE] [--backend {local,cloud}] [--report-dir DIR] [--wait] [--json] [--prefix P] "
    "[--region R] [--profile P] run_id\n"
    "\n"
    "positional arguments:\n"
    "  run_id                run 或 submit 打印的 run_id\n"
    "\n"
    "options:\n"
    "  -h, --help            show this help message and exit\n"
    + _CONFIG_HELP
    + "  --backend {local,cloud}\n"
    "                        须与产生这个 run 的 run 或 submit 一致\n"
    "  --report-dir DIR      run 落点（local）/ 后端报告前缀（cloud）——须与产生这个 run 的 run 或 submit 一致；终态时据此打印报告与判定明细"
    "位置\n"
    "  --wait                轮询到 run 结束再返回，并按判定给退出码。run 还没结束而执行它的 gherkai 进程已不在（本机后端），或到了允许运行"
    "的时间之后再过 5 分钟仍未结束时，本命令把它记为已结束；它不推进 run\n"
    "  --json                输出机器可读 JSON（这个 run 的运行态、允许运行到的时刻与产物落点）\n"
    "  --prefix P            [cloud] 资源名前缀（据此定位这个 run 所在的云端后端）\n"
    "  --region R\n"
    "  --profile P\n"
)


def test_status_no_longer_accepts_max_concurrency(monkeypatch):
    monkeypatch.setenv("COLUMNS", "200")  # 终端宽度固定：用法行的折行不随运行测试的终端变
    assert cli_exit(["status", "20300101T000000Z-aaaaaa", "--max-concurrency", "2"]) == Exit(
        2, "", _TOP_USAGE + "gherkai: error: unrecognized arguments: --max-concurrency 2\n")


@pytest.mark.parametrize("wait", [False, True])
def test_local_status_does_not_resolve_the_aws_identity(wait, tmp_path, holders, monkeypatch, clock):
    """本机 status（含 --wait）不解析 AWS 身份：AWS_PROFILE 指向不存在的 profile 时照常工作，不说 AWS 身份不可用。"""
    monkeypatch.setenv("AWS_PROFILE", "gherkai-test-no-such-profile")
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders).release()
    got = _status(run_id, "--report-dir", str(root), *(["--wait"] if wait else []))
    if wait:
        assert (got.code, parse_output(got.out), got.err) == (
            1, _settled_lines(run_id, EXITED[0]), _settled_notice(run_id) + _pointers(root, run_id))
    else:
        assert (got.code, parse_output(got.out), got.err) == (0, [
            f"run {run_id}: running", Table(JOB_TABLE, [["f.feature:0", "running", "-"], ["f.feature:1", "pending", "-"]])], "")


# ---- 说法：可以按期限记为已结束的时刻 ----

def test_the_time_a_run_can_be_settled_is_said_the_same_way_in_both_helps_and_in_the_reasons(tmp_path, holders, monkeypatch):
    """期限之后、期限加 300 秒之前的 run 已超过允许运行的时间、还不能按期限处置：锁被持有时的原因说「还没有到可以记为已结束的时刻（允许运行
    的时间之后再过 5 分钟）」，不说「还没有超过」；`gherkai --help` 里 settle-runs 那一项与 `gherkai status --help` 里 --wait 那一项用同一种
    说法。5 分钟由那 300 秒换算。终端宽度固定，帮助的各项说明各占一行。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    deadline = datetime(2030, 1, 1, 1, 0, 0, tzinfo=timezone.utc)
    _create(root, run_id, holders, deadline=deadline)
    monkeypatch.setattr(compose, "now", lambda: deadline + timedelta(seconds=299))
    got = _settle(run_id, "--report-dir", str(root))
    assert (got.code, parse_output(got.out), got.err) == (0, [Table(RUN_TABLE, [[run_id, "跳过", f"{HELD_BY_SOMEONE}；{NOT_YET}"]])], "")
    monkeypatch.setenv("COLUMNS", "200")
    assert cli_exit(["--help"]) == Exit(0, _TOP_HELP, "")
    assert cli_exit(["status", "--help"]) == Exit(0, _STATUS_HELP, "")


def test_settle_runs_is_a_public_command_in_the_help(monkeypatch):
    """settle-runs 是公开的命令：`gherkai --help` 的命令清单里有它，它自己的帮助列出 --dry-run 与 --report-dir。终端宽度固定，帮助的各项
    说明各占一行。"""
    monkeypatch.setenv("COLUMNS", "200")
    assert cli_exit(["--help"]) == Exit(0, _TOP_HELP, "")
    assert cli_exit(["settle-runs", "--help"]) == Exit(0, _SETTLE_RUNS_HELP, "")


# ---- 真实进程：两种推进器被强杀、等待中的 status --wait 处置；settle-runs 处置期间的真实 SIGINT ----

# 假 worker：能力自述与匹配查询照 `_fake_worker` 的值作答；被当作 job 执行时在 GHERKAI_TEST_WORKER_DIR 里留一个名为自己进程号的
# 文件，然后等到它的所属进程不在（所属进程号查不到、或自己的父进程变了），至多 60 秒。只用 ASCII
_WAITING_WORKER = """\
import json, os, sys, time
caps = sys.argv[1]
flag = sys.argv[2] if len(sys.argv) > 2 else None
if flag == "--capabilities":
    print(open(caps, encoding="utf-8").read())
    sys.exit(0)
if flag == "--match-steps":
    print(json.dumps([None for _ in json.load(sys.stdin)]))
    sys.exit(0)
if flag is not None:
    sys.exit(3)
open(os.path.join(os.environ["GHERKAI_TEST_WORKER_DIR"], "worker-%d" % os.getpid()), "w").close()
owner = int(os.environ.get("GHERKAI_PARENT_PID", "0"))
parent = os.getppid()
deadline = time.monotonic() + 60
while time.monotonic() < deadline and os.getppid() == parent:
    try:
        os.kill(owner, 0)
    except OSError:
        break
    time.sleep(0.05)
"""


def _child_env(tmp_path: Path) -> dict[str, str]:
    """真实子进程的环境：`worker_env()` 那几项（宿主的 Python 警告开关一类设置不带进子进程，标准错误由此可以整份比），加上各包共用的
    测试环境给 AWS 配置文件、凭证文件与 BOTO_CONFIG 指定的空文件；两个引擎的 worker 换成 `_WAITING_WORKER`；AWS 用假凭证、端点指向本机
    一个不监听的端口。"""
    from _fake_worker import FAKE_DETERMINISTIC_STEPS, FAKE_MIN_GRACE_S, FAKE_MODEL_ID
    from gherkai_core.wire import WORKER_PROTOCOL_VERSION

    worker = tmp_path / "waiting_worker.py"
    worker.write_text(_WAITING_WORKER, encoding="utf-8")
    workers = tmp_path / "workers"
    workers.mkdir(exist_ok=True)
    env = worker_env(**{k: os.environ[k] for k in ("AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE", "BOTO_CONFIG")})
    for engine, grace in FAKE_MIN_GRACE_S.items():
        caps = tmp_path / f"caps-{engine}.json"
        caps.write_text(json.dumps({
            "schema_version": WORKER_PROTOCOL_VERSION, "engine": engine, "min_grace_s": grace,
            "targets": [{"device": "desktop", "ui_kinds": ["web"]}], "deterministic_steps": FAKE_DETERMINISTIC_STEPS,
            "model_id": FAKE_MODEL_ID[engine], compose.SESSION_WARMUP_KEY: True}), encoding="utf-8")
        env[f"GHERKAI_WORKER_{engine.upper()}_CMD"] = shlex.join([sys.executable, str(worker), str(caps)])
    env.update(AWS_ENDPOINT_URL="http://127.0.0.1:9", AWS_ACCESS_KEY_ID="testing", AWS_SECRET_ACCESS_KEY="testing",
               AWS_EC2_METADATA_DISABLED="true", AWS_REGION="us-east-1", GHERKAI_TEST_WORKER_DIR=str(workers))
    return env


def _wait_until(predicate, proc: "subprocess.Popen | None", what: str, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if proc is not None:
            assert proc.poll() is None, proc.communicate()
        assert time.monotonic() < deadline, f"没有在时限内{what}"
        time.sleep(0.02)


def _run_dirs(root: Path) -> list[str]:
    return [n for n in os.listdir(root) if run_dir.is_run_name(n)] if root.exists() else []


def _cli(*argv) -> list[str]:
    return [sys.executable, "-P", "-m", "gherkai_cli", *argv]


def _kill_and_reap(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.kill()
    proc.communicate(timeout=60)


def _start_foreground_run(tmp_path: Path, env: dict, root: Path) -> subprocess.Popen:
    feature = tmp_path / "t.feature"
    feature.write_text('Feature: t\n  Scenario: s\n    When "打开首页"\n', encoding="utf-8")
    return subprocess.Popen(_cli("run", str(feature), "--report-dir", str(root)), cwd=tmp_path, env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _start_background_advancer(tmp_path: Path, env: dict, root: Path) -> tuple[subprocess.Popen, int, int]:
    """以 `_reconcile` 入口启动本机后台推进进程（以新会话、`-P`），测试一侧充当 submit：经标准输入交出输入、读回报管道（标准输入的写端
    一直开着）。返回 (进程, 标准输入的写端, 回报管道的读端)。"""
    job = Job(scope_id="s", scope_name="s", engine="novaact", timeout_s=300.0,
              scenarios=(Scenario(id="t.feature:2", name="s", steps=(Step(0, "When", "打开首页"),)),))
    line = handoff.encode_advancer_input(handoff.AdvancerInput(
        jobs=(job,), steps_dir=None, max_concurrency=1, per_job_tail_s=310.0, expose_local=None,
        tunnel_provider="ngrok", region="us-east-1", profile=None, report_dir=str(root)))
    report_r, report_w = os.pipe()
    stdin_r, stdin_w = os.pipe()
    try:
        proc = subprocess.Popen(_cli("_reconcile", "--report-fd", str(report_w)), stdin=stdin_r, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, pass_fds=(report_w,), start_new_session=True, cwd=tmp_path, env=env)
    finally:
        os.close(report_w)
        os.close(stdin_r)
    assert handoff.write_all(stdin_w, line)
    return proc, stdin_w, report_r


@pytest.mark.real_filesystem
@pytest.mark.parametrize("advancer", ["foreground", "background"])
def test_status_wait_settles_a_run_whose_advancer_was_killed_on_its_next_poll(advancer, tmp_path):
    """真实进程、真实锁：两种推进器各执行一个 job（假 worker 一直在等），推进器还在时等待中的 `status --wait` 在 2 秒内不返回、收到真实的
    SIGINT 以 130 结束并说明没有改动；推进器被 SIGKILL 之后，再执行一次即在下一次轮询处置：退出码 1，标准错误有本命令已把它记为已结束
    的那一句，运行态按说明表「锁拿到了」一行结束（执行中的 job 记 aborted），报告生成。worker 在推进器不在之后自行退出。结束时刻与认领、
    开始的时刻是子进程里真实的墙钟，固定不了，按要素比：开始与认领的时刻落在起推进器与 worker 起来之间，结束时刻落在处置的那一次
    `status --wait` 的执行期间；其余整份比。"""
    root = tmp_path / "reports"
    env = _child_env(tmp_path)
    workers = Path(env["GHERKAI_TEST_WORKER_DIR"])
    extra: list[int] = []
    # 前台 run 的 scope 标识取 .feature 的绝对路径与行号；后台推进进程建的 run 带后台执行的标记，它为运行态做投影写、记下处理到的位置
    scope, mode_keys = {"foreground": (f"{tmp_path / 't.feature'}:2", {}),
                        "background": ("s", {"detached": True, "high_water_mark": 0})}[advancer]
    launched = datetime.now(timezone.utc)
    if advancer == "foreground":
        proc = _start_foreground_run(tmp_path, env, root)
    else:
        proc, stdin_w, report_r = _start_background_advancer(tmp_path, env, root)
        extra += [stdin_w, report_r]
    try:
        _wait_until(lambda: os.listdir(workers), proc, "起 worker")
        running = datetime.now(timezone.utc)
        [run_id] = _run_dirs(root)
        started = _between(launched, running)
        assert _record(root, run_id) == {
            "run_id": run_id, "status": "running", "started_at": started, "claim_count": 1, **mode_keys,
            "jobs": [{"scope_id": scope, "status": "running", "session_id": None, "claimed_at": started}]}
        before = tree(root / run_id)

        waiting = subprocess.Popen(_cli("status", run_id, "--report-dir", str(root), "--wait"), cwd=tmp_path, env=env,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            time.sleep(2.0)
            assert waiting.poll() is None, waiting.communicate()
            waiting.send_signal(signal.SIGINT)
            out, err = waiting.communicate(timeout=30)
        finally:
            _kill_and_reap(waiting) if waiting.poll() is None else None
        assert (waiting.returncode, out.decode("utf-8"), err.decode("utf-8")) == (
            130, "", f"已停止等待，本命令没有改动 run {run_id} 的记录；可以再执行同一条命令接着等待。\n")
        assert tree(root / run_id) == before

        proc.kill()
        proc.communicate(timeout=60)
        settling = datetime.now(timezone.utc)
        done = process_exit(_cli("status", run_id, "--report-dir", str(root), "--wait"), env=env, cwd=tmp_path, timeout=60)
        settled = datetime.now(timezone.utc)
        assert typed((done.code, parse_output(done.out), done.err)) == (1, [
            f"run {run_id}: aborted", f"message={EXITED[0]}", Table(JOB_TABLE, [[scope, "aborted", "-"]]),
            _between(settling, settled, "ended_at=")], _settled_notice(run_id) + _pointers(root, run_id))
        assert _record(root, run_id) == {
            "run_id": run_id, "status": "aborted", "started_at": started, "ended_at": _between(settling, settled),
            "message": EXITED[0], "claim_count": 1, **mode_keys,
            "jobs": [{"scope_id": scope, "status": "aborted", "session_id": None, "claimed_at": started,
                      "message": f"{EXITED[1]}，job 没有结果（已记为已结束）"}]}
        assert (root / run_id / "index.html").is_file()
    finally:
        if proc.poll() is None:
            _kill_and_reap(proc)
        for fd in extra:
            os.close(fd)
    _wait_until(lambda: all(not _alive(int(n.split("-")[1])) for n in os.listdir(workers)), None, "等 worker 自行退出", 30)


@pytest.mark.real_filesystem
def test_status_wait_started_with_sigint_ignored_keeps_waiting_through_sigint(tmp_path, holders):
    """真实进程、真实信号：像非交互 shell 起的后台作业那样，启动时 SIGINT 已被设为忽略（由启动它的一方设下、经 exec 继承）。等待中的
    `status --wait` 收到 SIGINT 不停止、接着等待；收到没有被忽略的 SIGTERM 才停止，说明没有改动，以 143 结束。"""
    root = tmp_path / "reports"
    run_id = "20300101T000000Z-aaaaaa"
    _create(root, run_id, holders)  # 测试进程持着锁：有进程在管这个 run，命令一直等待
    before = tree(root / run_id)
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        waiting = subprocess.Popen(_cli("status", run_id, "--report-dir", str(root), "--wait"), cwd=tmp_path,
                                   env=_child_env(tmp_path), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE)
    finally:
        signal.signal(signal.SIGINT, previous)
    try:
        time.sleep(2.0)
        assert waiting.poll() is None, waiting.communicate()
        waiting.send_signal(signal.SIGINT)
        time.sleep(1.0)
        assert waiting.poll() is None, "被忽略的 SIGINT 停止了等待"
        waiting.send_signal(signal.SIGTERM)
        out, err = waiting.communicate(timeout=30)
    finally:
        if waiting.poll() is None:
            _kill_and_reap(waiting)
    assert (waiting.returncode, out.decode("utf-8"), err.decode("utf-8")) == (
        143, "", f"已停止等待，本命令没有改动 run {run_id} 的记录；可以再执行同一条命令接着等待。\n")
    assert tree(root / run_id) == before


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:  # 已退出、还没有被回收的进程 kill(0) 也成功：读它的状态排除僵尸
        out = process_exit(["ps", "-o", "stat=", "-p", str(pid)]).out
    except OSError:
        return True
    return bool(out.strip()) and not out.strip().startswith("Z")


# 在 settle-runs 的子进程里打补丁的 sitecustomize：GHERKAI_TEST_PAUSE_AT 为 end_run 时停在真实的结束写之前，为 output 时停在开始输出的
# 那一步（人读表格与 --json 对象的生成）之前；停下时在 PAUSE 目录里放一个 paused 文件，等到 release 文件出现再接着执行。只用 ASCII
_PAUSE_IN_SETTLE_RUNS = r"""
import os, time
_dir = os.environ.get("GHERKAI_TEST_PAUSE_DIR")
_at = os.environ.get("GHERKAI_TEST_PAUSE_AT")

def _pause():
    open(os.path.join(_dir, "paused"), "w").close()
    deadline = time.monotonic() + 60
    while not os.path.exists(os.path.join(_dir, "release")) and time.monotonic() < deadline:
        time.sleep(0.01)

if _dir and _at == "end_run":
    from gherkai_core.adapters.run_store.local import LocalRunStore
    _real = LocalRunStore.end_run

    def _end_run(self, run_id, ending, *, ended_at):
        _pause()
        return _real(self, run_id, ending, ended_at=ended_at)

    LocalRunStore.end_run = _end_run
if _dir and _at == "output":
    from gherkai_cli import render
    _real_dict, _real_text = render.settle_runs_to_dict, render.render_settle_runs

    def _to_dict(*a, **k):
        _pause()
        return _real_dict(*a, **k)

    def _to_text(*a, **k):
        _pause()
        return _real_text(*a, **k)

    render.settle_runs_to_dict, render.render_settle_runs = _to_dict, _to_text
"""


def _start_paused_settle_runs(tmp_path: Path, root: Path, at: str, *flags: str) -> tuple[subprocess.Popen, Path]:
    hook, pause = tmp_path / "hook", tmp_path / "pause"
    hook.mkdir()
    pause.mkdir()
    (hook / "sitecustomize.py").write_text(_PAUSE_IN_SETTLE_RUNS, encoding="utf-8")
    env = _child_env(tmp_path)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(hook), env.get("PYTHONPATH")) if p)
    env.update(GHERKAI_TEST_PAUSE_DIR=str(pause), GHERKAI_TEST_PAUSE_AT=at)
    proc = subprocess.Popen(_cli("settle-runs", "--report-dir", str(root), *flags), cwd=tmp_path, env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return proc, pause


def _signal_the_paused(proc: subprocess.Popen, pause: Path, what: str) -> tuple[str, str]:
    """等子进程停下，对它发 SIGINT，核对它没有因此退出（处理器只记下、不打断这一步），再放行、收下输出。"""
    try:
        _wait_until(lambda: (pause / "paused").exists(), proc, what)
        proc.send_signal(signal.SIGINT)
        time.sleep(0.5)
        assert proc.poll() is None, "收到的 SIGINT 打断了正在做的一步"
        (pause / "release").touch()
        return proc.communicate(timeout=60)
    finally:
        if proc.poll() is None:
            _kill_and_reap(proc)


@pytest.mark.real_filesystem
def test_a_real_sigint_during_a_settle_waits_for_that_settle(tmp_path, holders):
    """真实进程、真实信号：`settle-runs --json` 停在第一个 run 的结束写之前时收到 SIGINT。处理器只记下：它不在这时退出；放行之后这次处置
    做完（结束写写成、报告生成），随后以 130 结束，标准输出是只含它的单个 JSON 对象，另一个 run 没有处理，说明是已处理完的那一句。"""
    root = tmp_path / "reports"
    first, second = "20300102T000000Z-aaaaaa", "20300101T000000Z-aaaaaa"
    _create(root, first, holders).release()
    _create(root, second, holders).release()
    before = tree(root / second)
    launched = datetime.now(timezone.utc)
    proc, pause = _start_paused_settle_runs(tmp_path, root, "end_run", "--json")
    out, err = _signal_the_paused(proc, pause, "停到结束写之前")
    finished = datetime.now(timezone.utc)
    assert (proc.returncode, json_doc(out), err) == (
        130, _local_settle_document(root, [{"run_id": first, "outcome": "settled", "reason": "advancer_exited", "report_written": True}],
                                    listed=True),
        "已停止：上面列出的已处理完，其余的没有处理；可以再执行同一条命令。\n")
    # 结束时刻是子进程里真实的墙钟，固定不了：按要素比，落在这条 settle-runs 的执行期间
    assert _record(root, first) == _settled_record(first, *EXITED, ended_at=_between(launched, finished))
    assert (root / first / "index.html").is_file()
    assert tree(root / second) == before


@pytest.mark.real_filesystem
@pytest.mark.parametrize("machine", [False, True], ids=["text", "json"])
def test_a_real_sigint_just_before_the_output_still_prints_what_was_done(machine, tmp_path, holders):
    """真实进程、真实信号：`settle-runs` 处理完两个 run 与一个暂存目录、停在开始输出之前时收到 SIGINT。它不在这时退出；放行之后输出照常
    做一次（人读表格里有两个 run 与那个暂存目录；--json 下是含它们的单个对象）；这个中断没有让命令少做事，没有停止的说明，以 0 结束、
    不打回溯。"""
    root = tmp_path / "reports"
    first, second = "20300102T000000Z-aaaaaa", "20300101T000000Z-aaaaaa"
    _create(root, first, holders).release()
    _create(root, second, holders).release()
    leftover = _staging(root, "0123456789abcdef")
    launched = datetime.now(timezone.utc)
    proc, pause = _start_paused_settle_runs(tmp_path, root, "output", *(["--json"] if machine else []))
    out, err = _signal_the_paused(proc, pause, "停到开始输出之前")
    finished = datetime.now(timezone.utc)
    if machine:
        settled = {"outcome": "settled", "reason": "advancer_exited", "report_written": True}
        assert (proc.returncode, json_doc(out), err) == (0, {
            **_local_settle_document(root, [{"run_id": first, **settled}, {"run_id": second, **settled}]),
            "staging_dirs": [{"name": leftover.name, "outcome": "removed", "reason": None}]}, "")
    else:
        settled = ["已记为已结束", "执行它的 gherkai 进程已退出"]
        assert (proc.returncode, parse_output(out), err) == (0, [
            Table(RUN_TABLE, [[first, *settled], [second, *settled]]), Table(STAGING_TABLE, [[leftover.name, "已删除", "-"]])], "")
    # 结束时刻是子进程里真实的墙钟，固定不了：按要素比，落在这条 settle-runs 的执行期间
    ended_at = _between(launched, finished)
    assert (_record(root, first), _record(root, second)) == (_settled_record(first, *EXITED, ended_at=ended_at),
                                                             _settled_record(second, *EXITED, ended_at=ended_at))
    assert not leftover.exists()
