"""`tools/codex_usage.py` 的单测：用合成的小型会话记录核对线程归属、片段先后、统计范围、读数说明与缺字段报错。

夹具里的 id、时刻与数值都是合成的，只保留脚本依赖的字段与记录形态（首行 session_meta、每次模型调用一条 token_usage_record、
轮次事件、压缩记录），记录形态按 Codex CLI 的本机记录核过，见脚本头注释「记录格式」段。
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import sys
from pathlib import Path

import pytest
from _doc_rules import REPO
from _exits import Exit, json_doc, main_exit

TOOL = REPO / "tools" / "codex_usage.py"
WINDOW = 1000
ROOT = "00000000-0000-7000-8000-00000000a001"
SUB = "00000000-0000-7000-8000-00000000b001"
TURN1 = "00000000-0000-7000-8000-00000000c001"
TURN2 = "00000000-0000-7000-8000-00000000c002"


def _load():
    spec = importlib.util.spec_from_file_location("codex_usage", TOOL)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclass 解析注解时要在 sys.modules 里找到模块
    spec.loader.exec_module(module)
    return module


codex_usage = _load()


# ── 合成记录的构造 ─────────────────────────────────────────────────────────


def meta(thread: str, session: str, ts: str | None = "2026-01-01T00:00:00.000Z", **extra) -> dict:
    payload = {"id": thread, "session_id": session, **extra}
    if ts is not None:
        payload["timestamp"] = ts
    return {"type": "session_meta", "payload": payload}


def started(turn: str, window: int | None = WINDOW, root_turn: bool = True) -> dict:
    payload = {"type": "task_started", "turn_id": turn}
    if root_turn:
        payload["root_turn_id"] = turn
    if window is not None:
        payload["model_context_window"] = window
    return {"type": "event_msg", "payload": payload}


def call(turn: str, inp: int, cached: int, out: int, write: int = 0) -> list[dict]:
    """一次模型调用：输出项写在用量记录之前，之后是 token_count 事件。"""
    usage = {"input_tokens": inp, "cached_input_tokens": cached, "cache_write_input_tokens": write,
             "output_tokens": out, "reasoning_output_tokens": 0, "total_tokens": inp + out}
    return [{"type": "response_item", "payload": {"type": "function_call"}},
            {"type": "token_usage_record", "payload": {"root_turn_id": turn, "usage": usage}},
            {"type": "event_msg", "payload": {"type": "token_count", "info": {"model_context_window": WINDOW}}}]


def tool_output() -> dict:
    return {"type": "response_item", "payload": {"type": "function_call_output"}}


def complete(turn: str) -> dict:
    return {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": turn}}


def aborted(turn: str) -> dict:
    return {"type": "event_msg", "payload": {"type": "turn_aborted", "turn_id": turn, "reason": "interrupted"}}


COMPACTED = {"type": "compacted", "payload": {"message": "", "replacement_history": []}}
COMPACTION_ITEM = {"type": "response_item", "payload": {"type": "compaction"}}


def write(directory: Path, name: str, *records) -> Path:
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for rec in records:
        lines += [json.dumps(r) for r in (rec if isinstance(rec, list) else [rec])]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def two_round_root(directory: Path, name: str = f"2026/01/01/rollout-2026-01-01T00-00-00-{ROOT}.jsonl") -> Path:
    """根线程两轮三次调用，正常结束；第一轮的窗口只出现在 task_started 里。"""
    return write(directory, name, meta(ROOT, ROOT),
                 started(TURN1), call(TURN1, 100, 60, 10)[:2], complete(TURN1),
                 started(TURN2, window=None), call(TURN2, 200, 150, 20), call(TURN2, 300, 250, 30), complete(TURN2))


# ── 期望的构造 ─────────────────────────────────────────────────────────────


def _fig(calls: int, inp: int, cached: int, uncached: int, out: int) -> dict:
    """一组分项：调用次数、输入、命中缓存、未命中缓存、输出；夹具里没有缓存写入，恒为 0。"""
    return {"calls": calls, "input_tokens": inp, "cached_input_tokens": cached, "uncached_input_tokens": uncached,
            "cache_write_input_tokens": 0, "output_tokens": out}


def _row(fig: dict, thread: str, label: str, context: int | None, ratio: float | None, compactions: int = 0) -> dict:
    """一轮里一个线程的一行：分项、线程、轮末上下文与它占窗口的比例、本轮的压缩次数。"""
    return {**fig, "thread_id": thread, "label": label, "context_tokens": context, "context_window": WINDOW,
            "context_ratio": ratio, "compactions": compactions}


def _round(n: int, turn: str, total: dict, *rows: dict) -> dict:
    return {"round": n, "root_turn_id": turn, "total": total, "threads": list(rows)}


def _thread(thread: str, label: str, *files: Path, known: bool = True, compactions: int = 0) -> dict:
    return {"thread_id": thread, "label": label, "files": [str(f) for f in files], "segment_order_known": known,
            "compactions": compactions}


def _report(scope: list[Path], threads: list[dict], rounds: list[dict], total: dict, root_context: dict | None,
            unavailable: str | None = None) -> dict:
    return {"session_id": ROOT, "scope": [str(d) for d in scope], "threads": threads, "rounds": rounds, "total": total,
            "root_context": root_context, "root_context_unavailable": unavailable}


def _two_rounds(*, known: bool = True) -> list[dict]:
    """`two_round_root` 的两轮，只有根线程；片段先后无法确定时（known 为假）各轮不给轮末上下文。"""
    return [_round(1, TURN1, _fig(1, 100, 60, 40, 10),
                   _row(_fig(1, 100, 60, 40, 10), ROOT, "根线程", 110 if known else None, 0.11 if known else None)),
            _round(2, TURN2, _fig(2, 500, 400, 100, 50),
                   _row(_fig(2, 500, 400, 100, 50), ROOT, "根线程", 330 if known else None, 0.33 if known else None))]


_ROOT_FILE = f"rollout-2026-01-01T00-00-00-{ROOT}.jsonl"
_SUB_FILE = f"rollout-2026-01-01T00-00-05-{SUB}.jsonl"
_SUB_LABEL = f"子代理 {SUB}"
_UNORDERED = "根线程的记录分成 2 个片段，其中有片段的首行没有可解析、带时区的 timestamp，片段先后无法确定，不给出当前的上下文占比"


# ── 用例 ───────────────────────────────────────────────────────────────────


def test_single_thread_rounds_totals_and_root_context(tmp_path):
    """单线程两轮：每轮分项与共计按用量记录累加，表尾读数取最后一次调用的 total_tokens；正常结束的会话没有读数说明。"""
    two_round_root(tmp_path)
    got = main_exit(codex_usage.main, [ROOT[:30], "--sessions-dir", str(tmp_path), "--json"])
    assert (got.code, json_doc(got.out), got.err) == (0, [_report(
        [tmp_path], [_thread(ROOT, "根线程", tmp_path / "2026/01/01" / _ROOT_FILE)], _two_rounds(),
        _fig(3, 600, 460, 140, 60), {"tokens": 330, "window": WINDOW, "ratio": 0.33, "caveats": []})], "")


def test_subagent_is_counted_in_the_round_of_its_usage_records(tmp_path):
    """子代理按首行的所属会话计入；它的 task_started 只带自己的 turn_id，轮次仍按用量记录的 root_turn_id 归入，不多出一轮。
    子代理的调用不影响根线程的读数。"""
    two_round_root(tmp_path)
    write(tmp_path, f"2026/01/01/{_SUB_FILE}",
          meta(SUB, ROOT, "2026-01-01T00:00:05.000Z", parent_thread_id=ROOT, agent_path="/root/checker"),
          started("00000000-0000-7000-8000-00000000d001", root_turn=False), call(TURN2, 40, 0, 4),
          complete("00000000-0000-7000-8000-00000000d001"))
    got = main_exit(codex_usage.main, [ROOT, "--sessions-dir", str(tmp_path), "--json"])
    first, _ = _two_rounds()
    assert (got.code, json_doc(got.out), got.err) == (0, [_report(
        [tmp_path], [_thread(ROOT, "根线程", tmp_path / "2026/01/01" / _ROOT_FILE),
                     _thread(SUB, "/root/checker", tmp_path / "2026/01/01" / _SUB_FILE)],
        [first, _round(2, TURN2, _fig(3, 540, 400, 140, 54),
                       _row(_fig(2, 500, 400, 100, 50), ROOT, "根线程", 330, 0.33),
                       _row(_fig(1, 40, 0, 40, 4), SUB, "/root/checker", 44, 0.044))],
        _fig(4, 640, 460, 180, 64), {"tokens": 330, "window": WINDOW, "ratio": 0.33, "caveats": []})], "")


def test_continuation_segment_is_part_of_the_root_thread(tmp_path):
    """延续片段（文件名另带后缀 id）按首行元数据归入根线程，不当作子代理；片段先后按首行时刻排，读数取最后一个片段里的
    最后一次调用。延续片段放在路径排序靠前的目录里，按路径排先后就会取错读数。"""
    first = two_round_root(tmp_path, f"2026/01/02/rollout-2026-01-02T00-00-00-{ROOT}.jsonl")
    turn3 = "00000000-0000-7000-8000-00000000c003"
    later = write(tmp_path, f"2026/01/01/rollout-2026-01-03T00-00-00-{ROOT}_00000000-0000-7000-8000-00000000e001.jsonl",
                  meta(ROOT, ROOT, "2026-01-03T00:00:00.000Z", history_base={"thread_id": ROOT, "end_ordinal_exclusive": 12}),
                  started(turn3), call(turn3, 800, 700, 50), complete(turn3))
    got = main_exit(codex_usage.main, [ROOT, "--sessions-dir", str(tmp_path), "--json"])
    assert (got.code, json_doc(got.out), got.err) == (0, [_report(
        [tmp_path], [_thread(ROOT, "根线程", first, later)],
        [*_two_rounds(), _round(3, turn3, _fig(1, 800, 700, 100, 50),
                                _row(_fig(1, 800, 700, 100, 50), ROOT, "根线程", 850, 0.85))],
        _fig(4, 1400, 1160, 240, 110), {"tokens": 850, "window": WINDOW, "ratio": 0.85, "caveats": []})], "")


def test_segment_order_unknown_refuses_root_context(tmp_path):
    """同一线程的片段里有一份首行没有 timestamp：合计照常给出，上下文读数不给出并说明原因。"""
    first = two_round_root(tmp_path)
    turn3 = "00000000-0000-7000-8000-00000000c003"
    later = write(tmp_path, f"2026/01/03/rollout-2026-01-03T00-00-00-{ROOT}_00000000-0000-7000-8000-00000000e001.jsonl",
                  meta(ROOT, ROOT, ts=None), started(turn3), call(turn3, 800, 700, 50), complete(turn3))
    got = main_exit(codex_usage.main, [ROOT, "--sessions-dir", str(tmp_path), "--json"])
    assert (got.code, json_doc(got.out), got.err) == (0, [_report(
        [tmp_path], [_thread(ROOT, "根线程", first, later, known=False)],
        [*_two_rounds(known=False), _round(3, turn3, _fig(1, 800, 700, 100, 50),
                                           _row(_fig(1, 800, 700, 100, 50), ROOT, "根线程", None, None))],
        _fig(4, 1400, 1160, 240, 110), None, _UNORDERED)], "")


def test_timestamp_without_timezone_counts_as_unknown_order(tmp_path):
    """不带时区的首行时刻与带时区的无法比较先后，按先后无法确定处理，不让排序出错退出。"""
    first = two_round_root(tmp_path)
    turn3 = "00000000-0000-7000-8000-00000000c003"
    later = write(tmp_path, f"2026/01/03/rollout-2026-01-03T00-00-00-{ROOT}_00000000-0000-7000-8000-00000000e001.jsonl",
                  meta(ROOT, ROOT, ts="2026-01-03T00:00:00"), started(turn3), call(turn3, 800, 700, 50), complete(turn3))
    got = main_exit(codex_usage.main, [ROOT, "--sessions-dir", str(tmp_path), "--json"])
    assert (got.code, json_doc(got.out), got.err) == (0, [_report(
        [tmp_path], [_thread(ROOT, "根线程", first, later, known=False)],
        [*_two_rounds(known=False), _round(3, turn3, _fig(1, 800, 700, 100, 50),
                                           _row(_fig(1, 800, 700, 100, 50), ROOT, "根线程", None, None))],
        _fig(4, 1400, 1160, 240, 110), None, _UNORDERED)], "")


def test_subagents_without_root_thread_are_an_error(tmp_path):
    """统计范围里只有某会话的子代理记录、没有根线程记录时报错，并且不因子代理 id 与会话 id 前缀相同而误报「给的是子代理 id」。"""
    sub = ROOT[:-4] + "b001"
    write(tmp_path, f"rollout-2026-01-01T00-00-05-{sub}.jsonl",
          meta(sub, ROOT, "2026-01-01T00:00:05.000Z", parent_thread_id=ROOT), started(TURN1), call(TURN1, 40, 0, 4))
    assert main_exit(codex_usage.main, [ROOT[:30], "--sessions-dir", str(tmp_path), "--json"]) == Exit(
        2, "", f"codex_usage: {tmp_path} 下只找到会话 {ROOT} 的子代理记录、没有根线程的记录（根线程的记录可能在统计范围之外的目录里），"
               "无法汇总\n")


def test_default_scope_covers_active_and_archived_sessions(tmp_path, monkeypatch):
    """默认同时在活动目录与归档目录里查找，输出写明统计范围；给出 --sessions-dir 时只查给出的目录。"""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    active, archived = tmp_path / "sessions", tmp_path / "archived_sessions"
    root_file = two_round_root(active)
    write(archived, _SUB_FILE,
          meta(SUB, ROOT, "2026-01-01T00:00:05.000Z", parent_thread_id=ROOT), started(TURN2), call(TURN2, 40, 0, 4))
    got = main_exit(codex_usage.main, [ROOT, "--json"])
    first, _ = _two_rounds()
    assert (got.code, json_doc(got.out), got.err) == (0, [_report(
        [active, archived], [_thread(ROOT, "根线程", root_file), _thread(SUB, _SUB_LABEL, archived / _SUB_FILE)],
        [first, _round(2, TURN2, _fig(3, 540, 400, 140, 54),
                       _row(_fig(2, 500, 400, 100, 50), ROOT, "根线程", 330, 0.33),
                       _row(_fig(1, 40, 0, 40, 4), SUB, _SUB_LABEL, 44, 0.044))],
        _fig(4, 640, 460, 180, 64), {"tokens": 330, "window": WINDOW, "ratio": 0.33, "caveats": []})], "")

    got = main_exit(codex_usage.main, [ROOT, "--sessions-dir", str(active), "--json"])
    assert (got.code, json_doc(got.out), got.err) == (0, [_report(
        [active], [_thread(ROOT, "根线程", root_file)], _two_rounds(),
        _fig(3, 600, 460, 140, 60), {"tokens": 330, "window": WINDOW, "ratio": 0.33, "caveats": []})], "")


def test_same_segment_in_both_directories_is_an_error(tmp_path):
    """同一份记录同时出现在两个目录里时报错，不重复计入。"""
    active, archived = tmp_path / "sessions", tmp_path / "archived_sessions"
    path = two_round_root(active)
    archived.mkdir()
    shutil.copy(path, archived / path.name)
    assert main_exit(codex_usage.main, [ROOT, "--sessions-dir", str(active), "--sessions-dir", str(archived), "--json"]) == Exit(
        2, "", (f"codex_usage: 线程 {ROOT} 的两份记录首行时刻相同，可能是同一份记录同时存在于两个目录，合计会重复计入：\n"
                f"  {archived / path.name}\n"
                f"  {path}\n"))


def test_compaction_is_marked_on_the_round_and_the_root_reading(tmp_path):
    """压缩记录计入所在轮次与线程，表尾注明；发生在最近一次调用之后时另注明读数是压缩之前的。子代理开头的 compaction
    历史项计入它的第一轮。"""
    root_file = write(tmp_path, _ROOT_FILE, meta(ROOT, ROOT),
                      started(TURN1), call(TURN1, 900, 0, 10), COMPACTED, call(TURN1, 150, 0, 10), complete(TURN1),
                      started(TURN2), call(TURN2, 300, 0, 10), COMPACTED, complete(TURN2))
    sub_file = write(tmp_path, _SUB_FILE,
                     meta(SUB, ROOT, "2026-01-01T00:00:05.000Z", parent_thread_id=ROOT), COMPACTION_ITEM,
                     started(TURN1, root_turn=False), call(TURN1, 40, 0, 4))
    caveats = ["最近一次调用之后发生了压缩，读数是压缩之前的，没有反映这次压缩",
               "根线程的记录里出现过 2 次压缩，被压掉的细节已不在上下文里"]
    got = main_exit(codex_usage.main, [ROOT, "--sessions-dir", str(tmp_path), "--json"])
    assert (got.code, json_doc(got.out), got.err) == (0, [_report(
        [tmp_path], [_thread(ROOT, "根线程", root_file, compactions=2), _thread(SUB, _SUB_LABEL, sub_file, compactions=1)],
        [_round(1, TURN1, _fig(3, 1090, 0, 1090, 24),
                _row(_fig(2, 1050, 0, 1050, 20), ROOT, "根线程", 160, 0.16, compactions=1),
                _row(_fig(1, 40, 0, 40, 4), SUB, _SUB_LABEL, 44, 0.044, compactions=1)),
         _round(2, TURN2, _fig(1, 300, 0, 300, 10),
                _row(_fig(1, 300, 0, 300, 10), ROOT, "根线程", 310, 0.31, compactions=1))],
        _fig(4, 1390, 0, 1390, 34), {"tokens": 310, "window": WINDOW, "ratio": 0.31, "caveats": caveats})], "")

    assert main_exit(codex_usage.main, [ROOT, "--sessions-dir", str(tmp_path)]) == Exit(0, (
        f"会话 {ROOT}：2 轮，根线程与 1 个子代理线程\n"
        f"统计范围：{tmp_path}\n"
        "轮次  线程                                         调用   输入  命中缓存  未命中缓存  缓存写入  输出  轮末上下文\n"
        "1     合计                                            3  1,090         0       1,090         0    24\n"
        "      根线程                                          2  1,050         0       1,050         0    20  160 / 1,000（16.0%），本轮压缩 1 次\n"
        f"      子代理 {SUB}     1     40         0          40         0     4  44 / 1,000（4.4%），本轮压缩 1 次\n"
        "2     合计                                            1    300         0         300         0    10\n"
        "      根线程                                          1    300         0         300         0    10  310 / 1,000（31.0%），本轮压缩 1 次\n"
        "共计  合计                                            4  1,390         0       1,390         0    34\n"
        "根线程最近一次调用之后的上下文：310 / 1,000，占模型窗口 31.0%\n"
        "这个读数与下一次调用的实际上下文可能不符：\n"
        "  - 最近一次调用之后发生了压缩，读数是压缩之前的，没有反映这次压缩\n"
        "  - 根线程的记录里出现过 2 次压缩，被压掉的细节已不在上下文里\n"), "")


_HISTORY_AFTER = "最近一次调用之后记录里又写入了 1 条历史（工具结果、消息等），读数不含这些历史"


@pytest.mark.parametrize(("tail", "caveats"), [
    ([tool_output(), complete(TURN1)], [_HISTORY_AFTER]),
    ([tool_output(), aborted(TURN1)], [_HISTORY_AFTER, "最后一轮被中断，没有正常结束"]),
    ([tool_output()], [_HISTORY_AFTER, "最后一轮没有结束记录：仍在执行，或进程异常退出"]),
])
def test_stale_reading_is_marked(tmp_path, tail, caveats):
    """最近一次调用之后又写入历史、最后一轮被中断、最后一轮没有结束记录，三种情况都在读数说明里注明；只陈述读数缺了什么，不断言
    方向。"""
    root_file = write(tmp_path, _ROOT_FILE, meta(ROOT, ROOT), started(TURN1), call(TURN1, 100, 0, 10), *tail)
    got = main_exit(codex_usage.main, [ROOT, "--sessions-dir", str(tmp_path), "--json"])
    assert (got.code, json_doc(got.out), got.err) == (0, [_report(
        [tmp_path], [_thread(ROOT, "根线程", root_file)],
        [_round(1, TURN1, _fig(1, 100, 0, 100, 10), _row(_fig(1, 100, 0, 100, 10), ROOT, "根线程", 110, 0.11))],
        _fig(1, 100, 0, 100, 10), {"tokens": 110, "window": WINDOW, "ratio": 0.11, "caveats": caveats})], "")


def test_history_and_compaction_after_last_call_make_one_consistent_note(tmp_path):
    """最近一次调用之后既写入了历史、又发生了压缩：读数说明合成一条，只说读数是压缩之前的、也不含这些历史，不断言下一次
    调用的上下文更大或更小，也不把压缩之前的读数说成压缩之后的。"""
    root_file = write(tmp_path, _ROOT_FILE, meta(ROOT, ROOT),
                      started(TURN1), call(TURN1, 900, 0, 10), tool_output(), COMPACTED, complete(TURN1))
    got = main_exit(codex_usage.main, [ROOT, "--sessions-dir", str(tmp_path), "--json"])
    assert (got.code, json_doc(got.out), got.err) == (0, [_report(
        [tmp_path], [_thread(ROOT, "根线程", root_file, compactions=1)],
        [_round(1, TURN1, _fig(1, 900, 0, 900, 10),
                _row(_fig(1, 900, 0, 900, 10), ROOT, "根线程", 910, 0.91, compactions=1))],
        _fig(1, 900, 0, 900, 10), {"tokens": 910, "window": WINDOW, "ratio": 0.91, "caveats": [
            "最近一次调用之后记录里又写入了 1 条历史（工具结果、消息等）并发生了压缩：读数是压缩之前的，也不含这些历史，"
            "无法据此确定下一次调用的实际上下文",
            "根线程的记录里出现过 1 次压缩，被压掉的细节已不在上下文里"]})], "")


@pytest.mark.parametrize(("records", "where"), [
    ([{"type": "session_meta", "payload": {"id": SUB}}, started(TURN1), call(TURN1, 40, 0, 4)],
     "第 1 行：session_meta 缺少字段 payload.session_id，读不出这份记录属于哪个线程与会话"),
    ([{"type": "event_msg", "payload": {"type": "task_started"}}],
     "第 1 行：不是 session_meta 记录，读不出这份记录属于哪个线程与会话"),
    ([meta(SUB, ROOT, parent_thread_id=ROOT), started(TURN1),
      {"type": "token_usage_record", "payload": {"usage": {}}}],
     "第 3 行：模型调用的用量记录缺少 payload.root_turn_id 或 payload.usage"),
    ([meta(SUB, ROOT, parent_thread_id=ROOT), started(TURN1),
      {"type": "token_usage_record", "payload": {"root_turn_id": TURN1, "usage": {
          "input_tokens": 1, "cached_input_tokens": 0, "cache_write_input_tokens": 0, "total_tokens": 1}}}],
     "第 3 行：模型调用的用量缺少字段 output_tokens"),
])
def test_missing_fields_are_errors_with_file_and_line(tmp_path, records, where):
    """依赖的字段缺失时以退出码 2 结束并报出文件、行号与字段，不改用别的字段代替：首行读不出归属的记录可能属于要查的会话。"""
    two_round_root(tmp_path)
    bad = write(tmp_path, _SUB_FILE, *records)
    assert main_exit(codex_usage.main, [ROOT, "--sessions-dir", str(tmp_path), "--json"]) == Exit(
        2, "", f"codex_usage: {bad} {where}（Codex 的记录格式可能变了）\n")
