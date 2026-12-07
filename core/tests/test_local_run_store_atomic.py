"""LocalRunStore 写面的原子性：推进器写 run_state.json 的同时，
`gherkai status`、`list-runs` 与处置方无锁读它——写必须 tmp+rename，读者绝不能看到半截/空 JSON，也不会读不到这个文件。

真起子进程读、不 mock（绿≠对：进程间文件可见性是 mock 之外的真实行为）。对照实验（同一读者 + `write_text`
写法）在本机能稳定观测到 torn read，故本用例对「回退成 write_text」有判别力。
"""
from __future__ import annotations

import sys
from pathlib import Path

from gherkai_core.adapters.run_store.local import LocalRunStore
from gherkai_core.model import JobState, RunState, Status

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import json_lines, matching, running_process  # noqa: E402

_READER = r"""
import json, sys, pathlib
p = pathlib.Path(sys.argv[1]); stop = pathlib.Path(sys.argv[2])
reads = missing = torn = 0
while not stop.exists():
    try:
        raw = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        missing += 1
        continue
    reads += 1
    try:
        json.loads(raw)
    except ValueError:
        torn += 1
print(json.dumps({"reads": reads, "missing": missing, "torn": torn}))
"""


def _big_state(run_id: str, n_jobs: int, tick: int) -> RunState:
    jobs = {f"features/f{i}.feature:{tick}": JobState(scope_id=f"features/f{i}.feature:{tick}", status=Status.RUNNING,
                                                       session_id=f"s-{tick}-{i}", claimed_at="2026-01-01T00:00:00Z")
            for i in range(n_jobs)}
    return RunState(run_id=run_id, status=Status.RUNNING, jobs=jobs,
                    started_at="2026-01-01T00:00:00Z", ended_at=None, high_water_mark=None)


def test_concurrent_reader_never_sees_torn_run_state(tmp_path):
    store = LocalRunStore(tmp_path)
    run_id = "run-atomic"
    state_path = tmp_path / run_id / "run_state.json"
    state_path.parent.mkdir()
    store._write_state(state_path, _big_state(run_id, 2000, 0), {})  # 先落一份，让读者从第一拍就有文件可读
    stop = tmp_path / "stop"
    with running_process([sys.executable, "-c", _READER, str(state_path), str(stop)]) as reader:
        for tick in range(1, 200):
            store._write_state(state_path, _big_state(run_id, 2000, tick), {})  # ~200KB/次，给读者足够多的撞窗机会
        stop.touch()
        got = reader.wait()
    # 读到的次数随两个进程的调度而变，用例固定不了：只核读者确实在写的期间反复读到了（否则本用例空转）。读者起动之前文件已经写下，
    # 读不到文件（missing）是先删去再写的窗口
    assert (got.code, json_lines(got.out), got.err) == (
        0, [{"reads": matching("不少于 10 的整数", lambda n: type(n) is int and n >= 10), "missing": 0, "torn": 0}], "")
    # 读回是最后一次写的完整态、且目录里无 tmp 残留
    assert store.load_run_state(run_id).jobs["features/f0.feature:199"].session_id == "s-199-0"
    assert not list((tmp_path / run_id).glob("*.tmp"))
    # 控制面文件权限保持 0600（只被本机同 uid 的进程消费）——共享助手的默认 0644 不该顶掉这个声明
    assert state_path.stat().st_mode & 0o777 == 0o600, oct(state_path.stat().st_mode & 0o777)
