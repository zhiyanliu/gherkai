"""run 状态的取法与结束写的说明表（ADR 0031 决定三「取法」与「结束写」小节）：纯函数与常量，不经存储。另有按 run 判数据版本的几句说明
（后端写进运行态的四句原因与命令行的两句，ADR 0031 决定三说明表下、ADR 0037 决策 7「说明的要点」），没有记录的执行在内存里算出的运行态
（`state_without_record`，ADR 0031 决定五「数据源」）与执行中的写的参数校验（`check_running_write`）。

两个写入口对运行态的作用（`ending_applied`、`commit_applied`）经两个 RunStore adapter 核对，见 test_ending_and_commit_writes.py。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from gherkai_core.data_versions import DATA_VERSIONS_MUST_MATCH
from gherkai_core.model import Job, JobResult, JobState, RunMeta, Scenario, Status, Step
from gherkai_core.run_status import (
    DEFINITION_CONTRACT_REASON,
    NO_WORKER_IMAGES_REASON,
    RUN_ENDINGS,
    RunEnding,
    check_running_write,
    format_mismatch_reason,
    format_mismatch_settle_reason,
    format_mismatch_view_message,
    protocol_mismatch_explain_reason,
    protocol_mismatch_reason,
    run_status_of,
    state_without_record,
)
from gherkai_core.serialize import RUN_RECORD_FORMAT_VERSION
from gherkai_core.wire import WORKER_PROTOCOL_VERSION

# 整份出口的共用辅助在 cli/tests（与 _doc_rules.py 同样经 sys.path 复用）
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import Raised, outcome, typed  # noqa: E402

P, R = Status.PENDING, Status.RUNNING
OK, FAIL, ERR, SKIP, ABT = Status.PASSED, Status.FAILED, Status.ERROR, Status.SKIPPED, Status.ABORTED


@pytest.mark.parametrize("jobs, expected", [
    # 有 job 未结束：全部是 pending 为 pending，否则为 running（已有 job 离开 pending，含已有终态的）
    ([P], P),
    ([P, P, P], P),
    ([R], R),
    ([P, R], R),
    ([OK, P], R),
    ([ERR, P], R),
    ([ABT, R, P], R),
    # 全部结束：error 先于 failed，failed 先于 aborted 与 skipped，其余为 passed
    ([OK, FAIL, ERR, ABT, SKIP], ERR),
    ([ABT, ERR], ERR),
    ([SKIP, ERR], ERR),
    ([OK, FAIL], FAIL),
    ([ABT, FAIL], FAIL),
    ([SKIP, FAIL], FAIL),
    ([OK, ABT], ABT),
    ([OK, SKIP], ABT),
    ([SKIP, SKIP], ABT),
    ([ABT], ABT),
    ([OK, OK], OK),
    ([OK], OK),
    # 零个 job 为 passed
    ([], OK),
])
def test_run_status_of_follows_the_rule(jobs, expected):
    """取法：有 job 未结束时 run 是前置态（全 pending 为 pending，否则 running）；全部结束时按 error、failed、aborted 或 skipped、
    passed 的次序取第一条成立的；没有执行完（有 skipped 或 aborted）而没有 error 与 failed 的 run 不是 passed。"""
    assert run_status_of(jobs) == expected


@pytest.mark.parametrize("statuses, expected", [([P], P), ([R, OK], R), ([OK, ERR], ERR), ([], OK), ([SKIP], ABT), ([ABT, OK, FAIL], FAIL)])
def test_run_status_is_terminal_iff_every_job_is(statuses, expected):
    """run 是终态，当且仅当全部 job 是终态。终态是 pending 与 running 之外的五种。"""
    from gherkai_core.model import TERMINAL_STATUSES
    assert TERMINAL_STATUSES == frozenset({OK, FAIL, ERR, SKIP, ABT})
    assert typed(run_status_of(statuses)) == expected


def test_run_status_of_accepts_a_one_pass_iterable():
    """取法只读一遍输入：生成器与列表得出同一结果（调用方常传 `js.status for js in jobs.values()`）。"""
    assert run_status_of(s for s in [OK, P]) == R
    assert run_status_of(s for s in [OK, SKIP]) == ABT


def test_only_the_settle_rows_end_running_jobs():
    """不结束执行中 job 的来路恰是执行方自己到期、fail-fast、使用方中断，它们在说明表里 aborted 一格「不出现」；处置的两行结束执行中的
    job，带 aborted 的说明。说明表里没有结束写的 error 变体：它是 DDB adapter 上另一个入口，只收一句原因。整张说明表逐行逐句写出：
    别的用例以 `RUN_ENDINGS` 里的句子作期望，句子以这里为准。"""
    assert typed(dict(RUN_ENDINGS)) == typed({
        "deadline": RunEnding(run_message="已超过允许运行的时间", skipped_message="这个 run 已超过允许运行的时间，job 没有启动",
                              aborted_message=None, ends_running_jobs=False),
        "fail-fast": RunEnding(run_message="有 job 出错，余下的 job 不再启动（fail-fast）",
                               skipped_message="fail-fast：其他 job 出错，本 job 没有启动", aborted_message=None, ends_running_jobs=False),
        "interrupt": RunEnding(run_message="收到中断信号，余下的 job 不再启动", skipped_message="收到中断信号，本 job 没有启动",
                               aborted_message=None, ends_running_jobs=False),
        "settle-advancer-exited": RunEnding(
            run_message="执行这个 run 的 gherkai 进程已退出（已记为已结束）",
            skipped_message="执行这个 run 的 gherkai 进程已退出，job 没有启动（已记为已结束）",
            aborted_message="执行这个 run 的 gherkai 进程已退出，job 没有结果（已记为已结束）", ends_running_jobs=True),
        "settle-past-deadline": RunEnding(
            run_message="已超过允许运行的时间（已记为已结束）", skipped_message="这个 run 已超过允许运行的时间，job 没有启动（已记为已结束）",
            aborted_message="这个 run 已超过允许运行的时间，job 没有结果（已记为已结束）", ends_running_jobs=True),
    })


@pytest.mark.parametrize("route", ["settle-advancer-exited", "settle-past-deadline"])
def test_settle_rows_end_every_sentence_with_the_marker(route):
    """处置的两行，各句末尾另加「（已记为已结束）」；去掉它之后与另一条来路共用的句子相同（处置已过期限与执行方自己到期）。守的是
    说明表各行之间的这条构造规则：各句的字面量在 `test_only_the_settle_rows_end_running_jobs` 里整表逐句写出，这里不另写一份。"""
    ending = RUN_ENDINGS[route]
    for sentence in (ending.run_message, ending.skipped_message, ending.aborted_message):
        assert sentence.endswith("（已记为已结束）")
    if route == "settle-past-deadline":
        deadline = RUN_ENDINGS["deadline"]
        assert ending.run_message.removesuffix("（已记为已结束）") == deadline.run_message
        assert ending.skipped_message.removesuffix("（已记为已结束）") == deadline.skipped_message


_R, _W = RUN_RECORD_FORMAT_VERSION, WORKER_PROTOCOL_VERSION


def test_the_four_backend_reasons_state_the_facts_and_end_alike():
    """后端写进运行态的四句原因（ADR 0031 决定三说明表下一段），本格式是 2、本协议版本是 2：记录格式版本不合的一句带这个 run 的号、写出
    版本与后端的号；协议版本不合的一句只带两边的协议版本，不带写出版本（ADR 0037 决策 7 总则 4）；四句都以「后端不再执行它。」收尾，
    不分哪一边更新、不给出路、不加固定话。号比后端大、比后端小（明确记下的 1）与缺号读作 0 是同一句式，比后端小的也不给升级或重新
    提交的建议。期望是整句。"""
    assert [format_mismatch_reason(3, "1.5.3"), format_mismatch_reason(1, "1.5.3"), format_mismatch_reason(0, "1.5.3"),
            protocol_mismatch_reason(3), protocol_mismatch_reason(1), DEFINITION_CONTRACT_REASON, NO_WORKER_IMAGES_REASON] == [
        "这个 run 的记录格式版本是 3（由 gherkai 1.5.3 写出），后端执行的是 2，后端不再执行它。",
        "这个 run 的记录格式版本是 1（由 gherkai 1.5.3 写出），后端执行的是 2，后端不再执行它。",
        "这个 run 的记录格式版本是 0（由 gherkai 1.5.3 写出），后端执行的是 2，后端不再执行它。",
        "这个 run 记下的 worker 协议版本是 3，后端是 2，后端不再执行它。",
        "这个 run 记下的 worker 协议版本是 1，后端是 2，后端不再执行它。",
        "提交记录不完整或形态不对，后端不再执行它。",
        "提交记录没有记下 worker 镜像，后端不再执行它。",
    ]


@pytest.mark.parametrize("found", [_R + 1, 1, 0], ids=["higher", "lower-recorded", "missing-read-as-0"])
def test_the_command_line_sentences_for_a_run_in_another_format(found):
    """命令行按 run 比记录格式版本的两句（ADR 0037 决策 7「说明的要点」表）：查看与等待时以退出码 2 结束的那一句带两边的号、写出版本与
    本机的发行版本，末尾加一次固定话；settle-runs 的原因列不加固定话。不分方向：号比本机大、比本机小（明确记下的 1）或缺号读作 0 是同一
    句式，比本机小的不给升级或重新提交的建议。期望是整句。"""
    assert format_mismatch_view_message("r1", found, "1.5.3", cli_release="1.6.0") == (
        f"run r1 的记录格式版本是 {found}（由 gherkai 1.5.3 写出），本机 gherkai 1.6.0 读写的是 {_R}，没有读取它的其余记录。"
        f"{DATA_VERSIONS_MUST_MATCH}")
    assert format_mismatch_view_message("r1", found, "1.5.3", cli_release=None) == (
        f"run r1 的记录格式版本是 {found}（由 gherkai 1.5.3 写出），本机 gherkai 未知读写的是 {_R}，没有读取它的其余记录。"
        f"{DATA_VERSIONS_MUST_MATCH}")
    assert format_mismatch_settle_reason(found, "1.5.3") == f"记录格式版本 {found}（由 gherkai 1.5.3 写出），本机是 {_R}；没有改动它"


def test_the_explain_reason_for_another_worker_protocol_states_both_values_only():
    """`explain` 不从事件流补取时的原因（ADR 0037 决策 7「说明的要点」表「`explain` 不补取事件时的原因」一行）：只陈述这个 run 记下的与
    本机的 worker 协议版本，不说状态、不带写出版本、不加固定话；它接在补取提示的前半句之后，句末不带句号。不分方向。"""
    assert protocol_mismatch_explain_reason(_W + 1) == f"这个 run 记下的 worker 协议版本是 {_W + 1}，本机是 {_W}"
    assert protocol_mismatch_explain_reason(_W - 1) == f"这个 run 记下的 worker 协议版本是 {_W - 1}，本机是 {_W}"


@pytest.mark.parametrize("writer", [None, "", 17, 1.5, ["1.5.3"], {"v": "1.5.3"}, True],
                         ids=["absent-or-null", "empty", "int", "float", "list", "object", "bool"])
def test_a_writer_version_that_is_not_a_string_is_written_as_unknown(writer):
    """写出版本取自记录、不受信：不是字符串（含缺席与 null）或为空串时算取不到，三句记录格式的说明在原位写「未知」，句式不变
    （ADR 0037 决策 7「提交记录里另记的两项」、总则 4）；本机的发行版本取不到同样写「未知」。"""
    assert format_mismatch_reason(0, writer) == "这个 run 的记录格式版本是 0（由 gherkai 未知写出），后端执行的是 2，后端不再执行它。"
    assert format_mismatch_settle_reason(0, writer) == "记录格式版本 0（由 gherkai 未知写出），本机是 2；没有改动它"
    assert format_mismatch_view_message("r1", 0, writer, cli_release=None) == (
        "run r1 的记录格式版本是 0（由 gherkai 未知写出），本机 gherkai 未知读写的是 2，没有读取它的其余记录。"
        "数据版本相同的两方才能一起使用。")


@pytest.mark.parametrize("lead", range(4), ids=lambda n: f"lead-{n}")
def test_a_long_writer_version_is_clipped_by_bytes_at_a_character_boundary(lead):
    """写出版本按 UTF-8 字节截断（ADR 0031 决定三说明表下一段）：至多 64 字节（连同末尾的「…」），截在字符边界上。lead 个单字节字符
    之后接四字节字符，让截断点分别落在一个四字节字符的四个位置；留下的是原值里不超过 61 字节的最长前缀。不超过 64 字节的原样放进去。"""
    writer = "a" * lead + "\U0001d7d7" * 40
    keep = lead + (61 - lead) // 4
    clipped = writer[:keep] + "…"
    # 期望的截法：留下的前缀不超过 61 字节、再多一个字符即超过，连同「…」至多 64 字节
    assert len(clipped.encode()) <= 64 and len(writer[:keep + 1].encode()) > 61
    assert [format_mismatch_reason(0, writer), format_mismatch_settle_reason(0, writer),
            format_mismatch_view_message("r1", 0, writer, cli_release=None)] == [
        f"这个 run 的记录格式版本是 0（由 gherkai {clipped}写出），后端执行的是 2，后端不再执行它。",
        f"记录格式版本 0（由 gherkai {clipped}写出），本机是 2；没有改动它",
        f"run r1 的记录格式版本是 0（由 gherkai {clipped}写出），本机 gherkai 未知读写的是 2，没有读取它的其余记录。"
        "数据版本相同的两方才能一起使用。"]
    exact = "v" * 64
    assert format_mismatch_reason(0, exact) == (
        f"这个 run 的记录格式版本是 0（由 gherkai {exact} 写出），后端执行的是 2，后端不再执行它。")


@pytest.mark.parametrize("value, shown", [
    (10 ** 24 - 1, "9" * 24),                           # 恰 24 字节，不截
    (10 ** 24, "1" + "0" * 20 + "…"),                   # 25 个数字超过上限：留 21 个、接「…」
    (-(10 ** 125), "-" + "1" + "0" * 19 + "…"),          # DynamoDB 数值的量级、带符号
    (10 ** 4000, "1" + "0" * 20 + "…"),                  # JSON 整数没有上界
])
def test_a_long_version_number_is_clipped_by_bytes(value, shown):
    """记录格式版本数与协议版本数同样按字节截断：十进制写出之后至多 24 字节（连同「…」）。四句里带数的几句都用这一种截法。"""
    assert [format_mismatch_reason(value, "1.5.3"), protocol_mismatch_reason(value), protocol_mismatch_explain_reason(value),
            format_mismatch_settle_reason(value, "1.5.3"), format_mismatch_view_message("r1", value, "1.5.3", cli_release=None)] == [
        f"这个 run 的记录格式版本是 {shown}（由 gherkai 1.5.3 写出），后端执行的是 2，后端不再执行它。",
        f"这个 run 记下的 worker 协议版本是 {shown}，后端是 2，后端不再执行它。",
        f"这个 run 记下的 worker 协议版本是 {shown}，本机是 2",
        f"记录格式版本 {shown}（由 gherkai 1.5.3 写出），本机是 2；没有改动它",
        f"run r1 的记录格式版本是 {shown}（由 gherkai 1.5.3 写出），本机 gherkai 未知读写的是 2，没有读取它的其余记录。"
        "数据版本相同的两方才能一起使用。"]


@pytest.mark.parametrize("reason, args, expected", [
    (format_mismatch_reason, (0, "a" * 100),
     "这个 run 的记录格式版本是 0（由 gherkai " + "a" * 61 + "…写出），后端执行的是 2，后端不再执行它。"),
    (format_mismatch_reason, (10 ** 30, "1.5.3"),
     "这个 run 的记录格式版本是 100000000000000000000…（由 gherkai 1.5.3 写出），后端执行的是 2，后端不再执行它。"),
    (protocol_mismatch_reason, (10 ** 30,), "这个 run 记下的 worker 协议版本是 100000000000000000000…，后端是 2，后端不再执行它。"),
    (format_mismatch_reason, (0, "1.5\ud800"), "这个 run 的记录格式版本是 0（由 gherkai 1.5?写出），后端执行的是 2，后端不再执行它。"),
    (format_mismatch_reason, (10 ** 200, "a" * 64),
     "这个 run 的记录格式版本是 100000000000000000000…（由 gherkai " + "a" * 64 + " 写出），后端执行的是 2，后端不再执行它。"),
], ids=["writer-of-100-letters", "format-version-of-31-digits", "protocol-version-of-31-digits", "writer-with-a-lone-surrogate",
        "the-widest-sentence"])
def test_a_recorded_value_beyond_its_bound_is_clipped_in_the_backend_reason(reason, args, expected):
    """后端原因句里取自记录的值按 UTF-8 字节截断（ADR 0031 决定三说明表下一段）：100 个字母的写出版本截成 61 个字母加「…」（这一段恰
    64 字节，「…」与「写出」之间不留空格），10**30 这个版本数截成 21 位数字加「…」（恰 24 字节）；JSON 里转义出来的孤立代理项编码不了，
    换成「?」，整句能按 UTF-8 编码、写进记录与终端都不出错。恰为 64 字节的写出版本不截断，末字符是字母，与「写出」之间留一个空格；
    版本数 10**200 截成 21 位数字加「…」：这一句是四句原因里最长的一种，199 字节（`_WIDEST_REASON_BYTES`）。期望是整句。"""
    assert reason(*args) == expected


# 后端写进运行态的原因句的字节上界（ADR 0034 机制三②「条目大小」）：取自记录的各值取满截断上限时最长的一句的 UTF-8 字节数。真实的表上
# 写最宽一格的那条用例（core/tests/test_cloud_integration.py 的 test_ddb_endings_of_the_widest_run_land_real）用的就是这一句；这个数变了，
# 要在真实的表上重做那条用例。
_WIDEST_REASON_BYTES = 199

# 写出版本取满 64 字节的两类值。截断过的：前面垫 0 到 3 个单字节字符、后接远超上限的四字节字符，截断点落在一个四字节字符的每一个位置上，
# 截下的值以「…」收尾。恰为 64 字节、不截断的：末字符是拉丁字母或数字时，与后接的「写出」之间留一个空格（空格规则在
# `data_versions.gherkai_release`），比截断过的多一个字节，末字符取单字节、两字节、四字节各一种。
_WIDEST_WRITERS = ["a" * lead + "\U0001d7d7" * 40 for lead in range(4)] + ["a" * 64, "é" * 32, "a" * 60 + "\U0001d7d7"]
# 它们在说明里的写法：截断过的留下不超过 61 字节的最长前缀、以「…」收尾，紧接「写出」；不截断的原样，后接一个空格
_WIDEST_WRITERS_SHOWN = (["a" * lead + "\U0001d7d7" * ((61 - lead) // 4) + "…" for lead in range(4)]
                         + ["a" * 64 + " ", "é" * 32 + " ", "a" * 60 + "\U0001d7d7" + " "])


def test_the_backend_reasons_have_a_byte_bound():
    """四句原因的最终 UTF-8 字节数有上界：写出版本取满 64 字节的两类值（`_WIDEST_WRITERS`），版本数取远超截断上限的值（±10**125 与 ±10**200），
    最长的一句恰为 `_WIDEST_REASON_BYTES`。命令行的 settle-runs 原因列用同一截断，同样有上界；查看那一句另含使用者给的 run 标识，
    上界随它而定。"""
    writers = _WIDEST_WRITERS
    assert all(len(w.encode()) == 64 for w in writers[4:])  # 构造的前提：不截断的几个恰为上限
    numbers = [10 ** 125, -(10 ** 125), 10 ** 200, -(10 ** 200)]
    # 版本数在说明里的写法：十进制截成 24 字节以内、以「…」收尾
    numbers_shown = ["1" + "0" * 20 + "…", "-1" + "0" * 19 + "…", "1" + "0" * 20 + "…", "-1" + "0" * 19 + "…"]
    shown = [(n, w) for n in numbers_shown for w in _WIDEST_WRITERS_SHOWN]
    reasons = ["提交记录不完整或形态不对，后端不再执行它。", "提交记录没有记下 worker 镜像，后端不再执行它。",
               *(f"这个 run 的记录格式版本是 {n}（由 gherkai {w}写出），后端执行的是 2，后端不再执行它。" for n, w in shown),
               *(f"这个 run 记下的 worker 协议版本是 {n}，后端是 2，后端不再执行它。" for n in numbers_shown)]
    settle = [f"记录格式版本 {n}（由 gherkai {w}写出），本机是 2；没有改动它" for n, w in shown]
    view = [f"run r1 的记录格式版本是 {n}（由 gherkai {w}写出），本机 gherkai 1.6.0 读写的是 2，没有读取它的其余记录。"
            "数据版本相同的两方才能一起使用。" for n, w in shown]
    assert ([DEFINITION_CONTRACT_REASON, NO_WORKER_IMAGES_REASON, *(format_mismatch_reason(n, w) for n in numbers for w in writers),
             *(protocol_mismatch_reason(n) for n in numbers)],
            [format_mismatch_settle_reason(n, w) for n in numbers for w in writers],
            [format_mismatch_view_message("r1", n, w, cli_release="1.6.0") for n in numbers for w in writers]) == (reasons, settle, view)
    # 写出的各句与上面的期望逐句相同，字节数的上界在期望上核对
    assert max(len(r.encode()) for r in reasons) == _WIDEST_REASON_BYTES
    assert max(len(r.encode()) for r in settle) < _WIDEST_REASON_BYTES
    assert max(len(r.encode()) for r in view) < 2 * _WIDEST_REASON_BYTES


@pytest.mark.parametrize("kwargs, expected", [
    # 不结束执行中 job 的来路
    ({"run_message": "r", "skipped_message": "s"},
     RunEnding(run_message="r", skipped_message="s", aborted_message=None, ends_running_jobs=False)),
    # 结束它们的来路
    ({"run_message": "r", "skipped_message": "s", "aborted_message": "a", "ends_running_jobs": True},
     RunEnding(run_message="r", skipped_message="s", aborted_message="a", ends_running_jobs=True)),
])
def test_run_ending_accepts_the_two_shapes(kwargs, expected):
    """两种形态都能构造。"""
    assert typed(outcome(RunEnding, **kwargs)) == expected


_NO_SKIPPED = "结束写要带 pending 的 job 记 skipped 时的说明"
_ABORTED_MISMATCH = "结束执行中 job 的来路要带 running 的 job 记 aborted 时的说明，不结束它们的来路不带"


@pytest.mark.parametrize("kwargs, rejected", [
    ({"run_message": "r"}, _NO_SKIPPED),  # 缺 pending 的说明
    ({"run_message": "r", "aborted_message": "a", "ends_running_jobs": True}, _NO_SKIPPED),  # 结束执行中 job 也缺 pending 的说明
    # 带了 aborted 的说明却不结束执行中的 job：这句永远用不上，结束写成立与否也不随它变
    ({"run_message": "r", "skipped_message": "s", "aborted_message": "a"}, _ABORTED_MISMATCH),
    # 结束执行中的 job 却没有给它们的说明
    ({"run_message": "r", "skipped_message": "s", "ends_running_jobs": True}, _ABORTED_MISMATCH),
    ({"run_message": "r", "ends_running_jobs": True}, _NO_SKIPPED),  # 只带 run 级说明：说明表里没有这样的一行
])
def test_run_ending_rejects_other_shapes(kwargs, rejected):
    """形态不符即抛 ValueError：每一行都带 pending 的 job 记 skipped 时的说明，aborted 的说明给出与否必须与 ends_running_jobs 一致。
    只带一句 run 级说明的结束写是 error 变体，它不经说明表（DDB adapter 上的另一个入口）。"""
    assert outcome(RunEnding, **kwargs) == Raised(ValueError, rejected)


# ---------- 执行中的写的参数校验 ----------

def test_check_running_write_accepts_only_running():
    """执行中的写只记 running：pending 只由建 run 写下，终态由终态写与结束写写下，其余都是参数错误。"""
    assert outcome(check_running_write, JobState("a", R, session_id="s")) is None
    for status in (P, OK, FAIL, ERR, SKIP, ABT):
        assert outcome(check_running_write, JobState("a", status)) == Raised(
            ValueError, f"执行中的写只记 running，job a 的状态是 {status.value}")


def test_check_running_write_rejects_a_result_id():
    """执行中的写不点名：带标识的 running 是参数错误（点名只由带结果的终态写写下，ADR 0030 决定三「点名」条）。"""
    assert outcome(check_running_write, JobState("a", R, session_id="s", result_id="00000000000000a1")) == Raised(
        ValueError, "执行中的写不点名判定明细，job a 带了标识 00000000000000a1")


# ---------- 没有记录的执行在内存里算出的运行态 ----------

def _meta(*scope_ids: str) -> RunMeta:
    jobs = tuple(Job(scope_id=s, scope_name=s, engine="novaact", timeout_s=300.0,
                     scenarios=(Scenario(id=f"{s}:1", name="s", steps=(Step(index=0, keyword="Given", text="x"),)),))
                 for s in scope_ids)
    return RunMeta(run_id="r", created_at="t0", jobs=jobs, deadline_at="2026-01-01T01:00:00+00:00",
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)


def _result(meta: RunMeta, sid: str, status: Status, session_id: str | None = None) -> JobResult:
    return JobResult(job=next(j for j in meta.jobs if j.scope_id == sid), status=status, session_id=session_id)


_FAIL_FAST = ("有 job 出错，余下的 job 不再启动（fail-fast）", "fail-fast：其他 job 出错，本 job 没有启动")  # (run 级说明, skipped 的说明)
_INTERRUPT = ("收到中断信号，余下的 job 不再启动", "收到中断信号，本 job 没有启动")
_DEADLINE = ("已超过允许运行的时间", "这个 run 已超过允许运行的时间，job 没有启动")


@pytest.mark.parametrize("route, first, run_status, sentences", [
    ("fail-fast", ERR, ERR, _FAIL_FAST),
    ("interrupt", ABT, ABT, _INTERRUPT),
    ("interrupt", ERR, ERR, _INTERRUPT),  # 被中断而有 error 的 run 按取法为 error
    ("deadline", OK, ABT, _DEADLINE),
])
def test_state_without_record_ends_the_remaining_jobs_by_the_stop_source(route, first, run_status, sentences):
    """判出结果的 job 先记为终态（会话取明细里的），余下没有启动的 job 由来路的结束写记 skipped 并带那一行的说明，run 按取法成为
    终态，带 run 级说明与结束时刻；没有认领写，认领时刻为空。"""
    from gherkai_core.model import RunState

    meta = _meta("a", "b", "c")
    state = state_without_record(meta, [_result(meta, "a", first, session_id="s-a")], route, ended_at="t1")
    run_message, skipped_message = sentences
    skipped = {sid: JobState(scope_id=sid, status=SKIP, session_id=None, claimed_at=None, result_id=None, message=skipped_message)
               for sid in ("b", "c")}
    assert state == RunState(
        run_id="r", status=run_status,
        jobs={"a": JobState(scope_id="a", status=first, session_id="s-a", claimed_at=None, result_id=None, message=None), **skipped},
        started_at=None, ended_at="t1", high_water_mark=None, message=run_message, claim_count=0)


@pytest.mark.parametrize("route", [None, "deadline", "fail-fast", "interrupt"])
def test_state_without_record_with_every_job_decided_is_the_commit_alone(route):
    """全部 job 都有结果时 run 随终态写成为终态，来路不再起作用：没有 run 级说明，状态按取法给出。"""
    from gherkai_core.model import RunState

    meta = _meta("a", "b")
    state = state_without_record(meta, [_result(meta, "a", OK), _result(meta, "b", FAIL)], route, ended_at="t1")
    assert typed(state) == RunState(
        run_id="r", status=FAIL,
        jobs={"a": JobState(scope_id="a", status=OK, session_id=None, claimed_at=None, result_id=None, message=None),
              "b": JobState(scope_id="b", status=FAIL, session_id=None, claimed_at=None, result_id=None, message=None)},
        started_at=None, ended_at="t1", high_water_mark=None, message=None, claim_count=0)
    assert list(state.jobs) == ["a", "b"]  # 按运行定义的次序


def test_state_without_record_with_no_result_is_the_ending_alone():
    """一个 job 都没有启动（如已过停止启动的时刻）：结束写把全部 job 记 skipped，run 为 aborted。"""
    from gherkai_core.model import RunState

    meta = _meta("a", "b")
    state = state_without_record(meta, [], "deadline", ended_at="t1")
    run_message, skipped_message = _DEADLINE
    skipped = {sid: JobState(scope_id=sid, status=SKIP, session_id=None, claimed_at=None, result_id=None, message=skipped_message)
               for sid in ("a", "b")}
    assert typed(state) == RunState(run_id="r", status=ABT, jobs=skipped, started_at=None, ended_at="t1", high_water_mark=None,
                                    message=run_message, claim_count=0)


def test_state_without_record_gives_the_whole_run_state_after_a_fail_fast_stop():
    """一个 job 出错、一个 job 通过之后 fail-fast 停止启动余下的 job：整份运行态逐项与给定的值相同。判出结果的 job 取明细里的状态与
    会话（没有会话的为空），不带 job 级说明；没有启动的 job 记 skipped，带 fail-fast 那一行的说明；run 为 error，带 run 级说明与结束
    时刻。开始时刻、HWM 与认领时刻为空，认领计数为 0。"""
    from gherkai_core.model import RunState

    meta = _meta("a", "b", "c")
    results = [_result(meta, "a", ERR, session_id="s-a"), _result(meta, "b", OK)]
    state = state_without_record(meta, results, "fail-fast", ended_at="t1")
    assert state == RunState(
        run_id="r", status=ERR,
        jobs={
            "a": JobState(scope_id="a", status=ERR, session_id="s-a", claimed_at=None, result_id=None, message=None),
            "b": JobState(scope_id="b", status=OK, session_id=None, claimed_at=None, result_id=None, message=None),
            "c": JobState(scope_id="c", status=SKIP, session_id=None, claimed_at=None, result_id=None,
                          message="fail-fast：其他 job 出错，本 job 没有启动"),
        },
        started_at=None, ended_at="t1", high_water_mark=None, message="有 job 出错，余下的 job 不再启动（fail-fast）", claim_count=0)
    assert list(state.jobs) == ["a", "b", "c"]  # 按运行定义的次序


def test_state_without_record_rejects_inconsistent_execution_facts():
    """参数错误抛 ValueError：仍有 job 没有结果，而执行事实给不出结束它们的来路（为空，或为「已发现 run 被别处结束」；零个 job 的
    run 同样没有任何一次写能使它结束），与有记录时的收尾同一处检查；结果不是终态或不在运行定义里。"""
    meta = _meta("a", "b")
    assert outcome(state_without_record, meta, [_result(meta, "a", OK)], "ended-elsewhere", ended_at="t1") == Raised(
        ValueError, "仍有没有结束的 job，而这次执行没有给出可用于结束它们的来路（'ended-elsewhere'）")
    assert outcome(state_without_record, meta, [_result(meta, "a", OK)], None, ended_at="t1") == Raised(
        ValueError, "仍有没有结束的 job，而这次执行没有给出可用于结束它们的来路（None）")
    with pytest.raises(ValueError, match="没有给出可用于结束它们的来路"):
        state_without_record(_meta(), [], None, ended_at="t1")
    assert outcome(state_without_record, meta, [_result(meta, "a", R)], "deadline", ended_at="t1") == Raised(
        ValueError, "终态写只记终态，job a 的状态是 running")
    other = _meta("x")
    assert outcome(state_without_record, meta, [_result(other, "x", OK)], "deadline", ended_at="t1") == Raised(
        ValueError, "job x 不在 run r 的运行态里")
