"""`list-runs` 的成员、名额与按头里的记录格式选读法，在命令行入口上的输出（ADR 0041 决策七「本机与云端的不对称」「本机实现」
「写出版本的标记」「机读形态」「不合约定的记录」）；以及同一条后台执行标记不是布尔的记录上，`status` 照常显示终态。

记录经真实的运行存储写下（本机的 `LocalRunStore`，云端取 `test_settle_cloud` 的 `cloud` 夹具：moto 上带状态分组索引的 runs 表与写着
本方三个数据版本的参数），再按用例改写运行态或提交记录头里的个别键。每条用例从 `main` 进入，比对退出码、整个标准输出与整个标准错误；
--json 的标准输出与测试里写出的整份文档按两格缩进写出的原文相等（连同每个取值的类型），人读形态比解析出的各行与表格各格。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import gherkai_cli.__main__ as m
from gherkai_core.adapters.run_store.local import LocalRunStore
from gherkai_core.model import Job, JobState, RunMeta, RunState, Scenario, Status, Step
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from gherkai_runtime import compose

from _exits import Exit, FileOpen, Table, cli_exit, opened_files, parse_output
from test_settle_cloud import CLOUD, cloud  # noqa: F401 —— cloud 是夹具

_RELEASE = "1.5.0"  # 本机的发行版本，也是各提交记录头里的写出版本
_DEADLINE = "2026-01-01T01:00:00+00:00"  # 各提交记录里的运行期限
_STARTED, _ENDED = "2026-11-10T08:00:00+00:00", "2026-11-10T08:05:00+00:00"
_SCOPE = "f.feature:0"  # 每个 run 唯一的 job


@pytest.fixture(autouse=True)
def _release(monkeypatch):
    monkeypatch.setattr(m, "_installed_version", lambda: _RELEASE)


def _create(store, run_id: str, status: Status) -> None:
    """经真实的运行存储建一个本格式的 run：唯一的 job 与 run 同状态，提交记录写出版本 1.5.0、带运行期限；passed 与 failed 的 run 带
    结束时刻。所给的运行存储都不带后台执行标记，运行态里没有 detached 键。"""
    job = Job(scope_id=_SCOPE, scope_name=_SCOPE, engine="novaact", timeout_s=300.0,
              scenarios=(Scenario(id=_SCOPE, name="s", steps=(Step(index=0, keyword="Given", text="x"),)),))
    store.create_run(
        RunMeta(run_id=run_id, created_at=_STARTED, jobs=(job,), cli_version=_RELEASE, deadline_at=_DEADLINE,
                worker_protocol_version=WORKER_PROTOCOL_VERSION),
        RunState(run_id=run_id, status=status, jobs={_SCOPE: JobState(_SCOPE, status)}, started_at=_STARTED,
                 ended_at=_ENDED if status in (Status.PASSED, Status.FAILED) else None))


def _local_store(root: Path) -> LocalRunStore:
    return LocalRunStore(root, lock_holder=compose.process_lock_holder())


def _rewrite_json(path: Path, change) -> None:
    """读出 path 里的 JSON 对象，交 change 就地改动，再写回。"""
    doc = json.loads(path.read_text(encoding="utf-8"))
    change(doc)
    path.write_text(json.dumps(doc), encoding="utf-8")


def _local_job(raw: dict) -> dict:
    [entry] = raw["jobs"]  # 本机的 jobs 是数组
    return entry


def _cloud_job(raw: dict) -> dict:
    return raw["jobs"][_SCOPE]  # 云端的 jobs 是以 scope_id 为键的 Map


def _readable(run_id: str, status: str = "passed") -> dict:
    """本格式、可读的一项：运行态里没有 detached 键，读作 false。"""
    item = {"run_id": run_id, "status": status, "started_at": _STARTED, "ended_at": _ENDED, "job_counts": {status: 1},
            "deadline_at": _DEADLINE, "detached": False, "cli_version": _RELEASE, "run_record_format_version": 2}
    if status not in ("passed", "failed"):
        del item["ended_at"]
    return item


def _unreadable(run_id: str, cli_version: str | None = _RELEASE, record_format: int | None = 2) -> dict:
    return {"run_id": run_id, "unreadable": True, "cli_version": cli_version, "run_record_format_version": record_format}


def _local_doc(root: Path, runs: list[dict]) -> dict:
    return {"backend": "local", "report_dir": str(root.resolve()), "cli_version": _RELEASE, "run_record_format_version": 2,
            "runs": runs}


_CLOUD_TOP = {"backend": "cloud", "prefix": "gherkai-", "region": "us-east-1", "ddb_table": "gherkai-runs",
              "cli_version": _RELEASE, "run_record_format_version": 2}


def _json_stdout(doc: dict) -> str:
    """--json 的整个标准输出：doc 按两格缩进写出、非 ASCII 字符原样，末尾一个换行。原文相等连同取值的类型一起比（读回之后再比时，
    false 与 0、true 与 1 相等，照不出差别）。"""
    return json.dumps(doc, ensure_ascii=False, indent=2) + "\n"


# ---- 名额只给可读的 run：凑满之前遇到的无法读取的行照常列出，凑满之后的不读头 ----

A1, A2, A3 = "20261110T080000Z-a00001", "20261110T090000Z-a00002", "20261110T100000Z-a00003"


def test_list_runs_lists_an_unreadable_row_met_before_the_limit_is_filled_and_opens_no_definition_past_it(tmp_path, capsys):
    """三个本格式的 passed run，最新的 a00003 唯一的 job 条目会话标识是数字 7、显示不了，其后两条可读。`--status passed --limit 1`
    列出 a00003（无法读取，不占名额）与 a00002；a00001 排在第 1 条可读的 run 之后，它的 run_meta.json 没有打开。"""
    root = tmp_path / "reports"
    store = _local_store(root)
    for run_id in (A1, A2, A3):
        _create(store, run_id, Status.PASSED)
    _rewrite_json(root / A3 / "run_state.json", lambda raw: _local_job(raw).update(session_id=7))

    with opened_files(root) as opens:
        got = cli_exit(capsys, ["list-runs", "--report-dir", str(root), "--status", "passed", "--limit", "1", "--json"])

    assert got == Exit(0, _json_stdout(_local_doc(root, [_unreadable(A3), _readable(A2)])), "")
    # 各 run 目录的列举先后由文件系统定，所以按打开的集合（含次数）比：报告目录一次、三份运行态各一次、两份提交记录各一次
    assert sorted(opens) == sorted([
        FileOpen(".", "r"),
        FileOpen(f"{A1}/run_state.json", "r"), FileOpen(f"{A2}/run_state.json", "r"), FileOpen(f"{A3}/run_state.json", "r"),
        FileOpen(f"{A3}/run_meta.json", "r"), FileOpen(f"{A2}/run_meta.json", "r")])


# ---- 成员按 run 级状态定；run 级状态读不出的行不论请求什么都列出 ----

R1, P1, C1, Q1 = ("20261110T090000Z-r00001", "20261110T080000Z-p00001", "20261110T070000Z-c00001",
                  "20261110T050000Z-q00001")
_MEMBERSHIP_ITEMS = {
    "r": _unreadable(R1),                         # running 而起始时刻是数字：显示不了
    "p": _readable(P1, "pending"),
    "c": _unreadable(C1, None, None),            # run 级状态 "cancelled" 不在七个取值之内，没有提交记录
    "q": _readable(Q1),
}


@pytest.mark.parametrize("argv, listed", [
    (["--status", "pending"], ["p", "c"]),
    (["--status", "pending", "--limit", "1"], ["p", "c"]),
    (["--status", "passed", "--limit", "1"], ["c", "q"]),
    ([], ["r", "p", "c", "q"]),
], ids=["pending", "pending-limit-1", "passed-limit-1", "default"])
def test_list_runs_decides_membership_by_the_run_status_and_lists_a_row_without_one_whatever_is_requested(
        tmp_path, capsys, argv, listed):
    """自新到旧：r00001 是 running 而起始时刻为数字（显示不了），p00001 可读的 pending，c00001 的 run 级状态为 "cancelled"、没有提交
    记录，q00001 可读的 passed。显示不了的 r00001 按它的状态 running 归类，只请求 pending 时不列出；c00001 没有状态可归，不论 --status
    与 --limit 都列出、不占名额。"""
    root = tmp_path / "reports"
    store = _local_store(root)
    _create(store, R1, Status.RUNNING)
    _rewrite_json(root / R1 / "run_state.json", lambda raw: raw.update(started_at=1731225600))
    _create(store, P1, Status.PENDING)
    (root / C1).mkdir()
    (root / C1 / "run_state.json").write_text(json.dumps({"run_id": C1, "status": "cancelled", "jobs": []}), encoding="utf-8")
    _create(store, Q1, Status.PASSED)

    got = cli_exit(capsys, ["list-runs", "--report-dir", str(root), *argv, "--json"])

    assert got == Exit(0, _json_stdout(_local_doc(root, [_MEMBERSHIP_ITEMS[k] for k in listed])), "")


# ---- 本格式的行按本格式完整解析、另核 detached ----

K1, K2 = "20261110T080000Z-k00001", "20261110T090000Z-k00002"
_DAMAGES = {  # 改坏的名字：（本机运行态的改法, 云端 STATE item 的改法）；运行态的 run_id 在云端是表的分区键，改不成数字
    "session-id-number": (lambda raw: _local_job(raw).update(session_id=7), lambda raw: _cloud_job(raw).update(session_id=7)),
    "run-id-number": (lambda raw: raw.update(run_id=7), None),
    "detached-yes": (lambda raw: raw.update(detached="yes"), lambda raw: raw.update(detached="yes")),
}


def _seed_two_passed(backend: str, damage: str, root: Path, cloud) -> list[str]:  # noqa: F811 —— cloud 是夹具
    """在所选的后端上建 k00001（可读）与 k00002 两个本格式的 passed run，把 k00002 的运行态按 damage 改坏；返回定位参数。"""
    local_change, cloud_change = _DAMAGES[damage]
    if backend == "local":
        store = _local_store(root)
        for run_id in (K1, K2):
            _create(store, run_id, Status.PASSED)
        _rewrite_json(root / K2 / "run_state.json", local_change)
        return ["--report-dir", str(root)]
    for run_id in (K1, K2):
        _create(cloud.writer, run_id, Status.PASSED)
    item = cloud.item(K2)
    cloud_change(item)
    cloud.table.put_item(Item=item)
    return CLOUD


@pytest.mark.parametrize("backend, damage", [
    ("local", "session-id-number"), ("cloud", "session-id-number"), ("local", "run-id-number"),
    ("local", "detached-yes"), ("cloud", "detached-yes"),
])
def test_list_runs_json_lists_a_wrongly_typed_row_of_this_format_as_unreadable_and_reads_a_missing_detached_mark_as_false(
        backend, damage, tmp_path, capsys, cloud):  # noqa: F811 —— cloud 是夹具
    """本格式的两条 passed 行：k00002 的 job 条目会话标识是数字、运行态的 run_id 是数字，或 detached 为 "yes"，按无法读取列出；可读的
    k00001 运行态里没有 detached 键，那一项的 detached 为 false。"""
    root = tmp_path / "reports"
    where = _seed_two_passed(backend, damage, root, cloud)

    got = cli_exit(capsys, ["list-runs", *where, "--status", "passed", "--json"])

    runs = [_unreadable(K2), _readable(K1)]
    expected = _local_doc(root, runs) if backend == "local" else {**_CLOUD_TOP, "runs": runs}
    assert got == Exit(0, _json_stdout(expected), "")


def _status_artifacts(backend: str, root: Path) -> tuple[str, str, str, str]:
    """status 给出的四个产物位置：报告首页、提交记录、运行态与判定明细目录。"""
    if backend == "local":
        uri = (root.resolve() / K2).as_uri()
        return f"{uri}/index.html", f"{uri}/run_meta.json", f"{uri}/run_state.json", f"{uri}/jobs"
    record, reports = f"ddb://gherkai-runs/{K2}", f"s3://gherkai-artifacts/reports/{K2}"
    return f"{reports}/index.html", f"{record}#META", f"{record}#STATE", f"{reports}/jobs/"


@pytest.mark.parametrize("backend", ["local", "cloud"])
@pytest.mark.parametrize("form", ["human", "json"])
def test_status_shows_the_terminal_state_of_a_passed_run_whose_detached_mark_is_not_a_boolean(
        backend, form, tmp_path, capsys, cloud):  # noqa: F811 —— cloud 是夹具
    """清单按无法读取列出的同一条记录（k00002，passed，detached 为 "yes"）：不带 --wait 的 status 照常显示它的终态，退出码按终态取 0；
    --json 的对象不带 detached。"""
    root = tmp_path / "reports"
    where = _seed_two_passed(backend, "detached-yes", root, cloud)
    index, run_meta, run_state, jobs_dir = _status_artifacts(backend, root)

    if form == "human":
        got = cli_exit(capsys, ["status", K2, *where])
        assert (got.code, parse_output(got.out), got.err) == (
            0,
            [f"run {K2}: passed", Table(["scope_id", "状态", "session"], [[_SCOPE, "passed", "-"]]), f"ended_at={_ENDED}"],
            f"\n报告: {index}\n运行元信息: {run_meta}、{run_state}\n判定明细: {jobs_dir}\n")
    else:
        got = cli_exit(capsys, ["status", K2, *where, "--json"])
        assert got == Exit(0, _json_stdout({
            "run_id": K2, "status": "passed", "started_at": _STARTED, "ended_at": _ENDED, "claim_count": 0,
            "jobs": [{"scope_id": _SCOPE, "status": "passed", "session_id": None}], "deadline_at": _DEADLINE,
            "artifacts": {"run_meta": run_meta, "run_state": run_state, "jobs_dir": jobs_dir, "report_index": index}}), "")


# ---- 标出记录格式的行只经公共部分读 ----

F1, F2 = "20261110T100000Z-f00001", "20261110T090000Z-f00002"


def test_list_runs_json_reads_a_row_of_another_record_format_through_the_common_part_only(tmp_path, capsys):
    """两条记录格式 1 的 passed 行：f00001 唯一的 job 条目会话标识是数字 7、运行态带 detached true，提交记录里有运行期限，照常给出
    状态、时刻与 job 计数，不带 detached 与 deadline_at；f00002 的结束时刻是数字，按无法读取列出。"""
    root = tmp_path / "reports"
    store = _local_store(root)
    for run_id in (F1, F2):
        _create(store, run_id, Status.PASSED)
        _rewrite_json(root / run_id / "run_meta.json", lambda meta: meta.update(schema_version=1))

    def f1_change(raw: dict) -> None:
        _local_job(raw).update(session_id=7)
        raw.update(detached=True)

    _rewrite_json(root / F1 / "run_state.json", f1_change)
    _rewrite_json(root / F2 / "run_state.json", lambda raw: raw.update(ended_at=1731225600))

    got = cli_exit(capsys, ["list-runs", "--report-dir", str(root), "--status", "passed", "--json"])

    assert got == Exit(0, _json_stdout(_local_doc(root, [
        {"run_id": F1, "status": "passed", "started_at": _STARTED, "ended_at": _ENDED, "job_counts": {"passed": 1},
         "cli_version": _RELEASE, "run_record_format_version": 1},
        _unreadable(F2, _RELEASE, 1)])), "")
