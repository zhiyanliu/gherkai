"""`tools/workers_real_aws/` 装置的自检：缺省的 moto 模式下，装置收集到的用例与直接执行 `deploy_aws/tests/test_workers.py`
收集到的相同（只多装置自己的补充用例），而且全部通过、补充用例跳过。

守的是测试文件与装置之间的脱节：测试文件新增或改名用例、改了夹具或模块全局的读法时，装置若跟不上，这里先失败，
而不是等到下一次对真实账户执行时才发现。装置在 moto 模式下也给每条用例换一个非缺省前缀，自检另取一个非缺省 region，
写死缺省前缀或缺省 region 的断言、由它们在导入时派生出的模块全局，在这里就会失败。另一条在 moto 上执行真实账户模式的
代码路径（惰性建表、注册适配、收尾与三条补充用例），守补充用例借用的原模块辅助函数改名或改签名，并核对不用 aws 夹具的
用例（`_Party` 自身的自测）不触发建表、适配与收尾。

失败不被装置吞掉：其余几条在测试文件的临时副本里注入用例（个别另变异被测代码的副本），在 moto 上以真实账户模式的代码
路径执行装置，分别核对：断言失败与执行异常照常让会话以非零退出码结束、完整的失败信息记进结果文件；收尾失败在用例通过时
也让会话以非零退出码结束并在终端摘要里列出；收尾被超时打断时记为「清理被中断」；参与方线程在用例结束之后仍存活（一直
等待的，与在清理期间恢复执行、写入并结束的）时清理被跳过、会话被终止且后续用例不再执行；预期失败只认这条用例 call 阶段、
PutImage 操作与 InvalidParameterException 的 ClientError（文字相同的其它异常、以它为起因的 AssertionError、setup 与 teardown
阶段的同一个错误、别的用例抛出的同一个错误都照常失败），给了 --runxfail 时不改判；被测代码的复制请求漏带模板的执行角色时
用例失败（装置不替它补）；用例开始前只有 ECR 仓库或只有 INACTIVE revision 的同前缀残留也被发现；建表请求已被服务端接受、客户端随后收到连接错误时
收尾仍删掉这张表，用例建了前缀之外的表时收尾不删它、记为收尾失败；thread 方式的超时直接终止
进程、装置来不及记下问题时，summarize.py 从结果文件推出收尾没有完成。这几条都另核对 summarize.py 在第一行计数之后列出装置
记下的问题与会话退出码。注入的手段见 `_injected_mirror`。

summarize.py 的推断另有几条纯逻辑的核对，直接构造结果文件：多次会话写进同一个文件时按会话各自判断（纯 moto 会话不被误报、
后来的会话不遮掉较早会话没有完成的收尾）、只有一次会话时输出不变、最后一行没有完整写入时报告并用之前的记录汇总、被终止的
会话留下的半行后面接着下一次会话的 session_start 时照常读入后者（同一行或下一行；装置追加之前补换行，得到的是后一种）、
缺换行而连在一起的完整对象都保留、其余坏行（包括接在 session_start 前面却不可能写成合法 JSON 的部分）报错并指出行号。
判断「是不是一个 JSON 对象没有写完的开头」的逻辑另对几条合法记录的每一个截断位置与随机改坏的开头逐一核对。

残留检查遇到删除中的 runs 表：moto 上构造不出 DELETING，另用替身 client 在子进程里直接调用装置的残留检查，核对先 DELETING
后消失的表不算残留、只记一行等待信息（同时有其它残留时 residue 照记、表的那一项为 false），ACTIVE、CREATING 等其它状态的表
算残留，DELETING 一直不消失时等满时限之后记为收尾失败，DescribeTable 报其它错误时同样记为收尾失败（见 `_RESIDUE_PROBE`）。

都在子进程里执行（装置要在全新的 pytest 会话里载入原模块、换掉夹具）；用例自带的超时留出慢机器上的余量。另有几条只核对
配置校验：真实账户模式缺执行角色、执行角色不合法或缺 region，与 GKP_SETTLE、GKP_OBS_N 取值不合法时，在收集之前以用法错误
结束，不发出任何 AWS 请求。
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path

import pytest
from _doc_rules import REPO
from _exits import json_doc, json_lines, matching, matching_text, process_exit, WorkerExit

HARNESS = "tools/workers_real_aws/harness.py"
SUMMARIZE = "tools/workers_real_aws/summarize.py"
ORIGINAL = "deploy_aws/tests/test_workers.py"
SUPPLEMENT_PREFIX = "test_realaws_"
REGION = "eu-west-1"   # 与原测试文件的缺省 region 不同


def _env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GKP_")}
    env.update(extra)
    return env


# 装置自己的三条补充用例，按装置里定义的先后排在原测试文件的用例之后
_SUPPLEMENTS = ("test_realaws_cleanup_skips_while_the_status_group_index_is_creating",
                "test_realaws_cleanup_skips_when_the_runs_table_is_missing",
                "test_realaws_visibility_and_ordering_observations")


def _cases_taking_aws(source: str) -> set[str]:
    """源码 source 在模块层定义的、参数里有 aws 夹具的 test_ 函数的名字，按语法树数出，不执行它：装置给这些用例的每一条（参数化的
    每一组）换一个前缀、记一行 prefix。原测试文件里没有别的夹具取用 aws；有了之后，经那个夹具间接用到 aws 的用例这里数不出，用到这份
    名单的整份比对随之失败。"""
    import ast
    return {node.name for node in ast.parse(source).body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_")
            and "aws" in [a.arg for a in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)]}


def _progress(letters: str) -> str:
    """pytest -q 在 80 列宽的管道上写出的进度行，letters 是各条用例依次的结果字母：每满 72 个字母接上至此的百分比再换行，最后一行
    补齐到第 73 列再写 [100%]。"""
    lines = [letters[i:i + 72] for i in range(0, len(letters), 72)]
    return ("".join(f"{line} [{(n + 1) * 72 * 100 // len(letters):3d}%]\n" for n, line in enumerate(lines[:-1]))
            + lines[-1].ljust(73) + "[100%]\n")


@pytest.mark.timeout(300)
def test_harness_in_moto_mode_collects_the_same_cases_and_all_pass(tmp_path):
    import re
    import time

    from _exits import typed, worker_env

    # 两次 pytest 会话的环境都只继承 worker_env 的几项，宿主上改变 pytest 行为与输出的变量（PYTEST_ADDOPTS、PY_COLORS 一类）不进
    # 子会话。原测试文件的用例清单随它增删用例而变，取自直接收集它的那次会话：那次会话的标准输出按形态比（每行一条用例，没有与补充
    # 用例同前缀的名字），装置那次会话的整份出口与结果文件按这份清单拼出，守的正是两边收集到的用例相同。用例固定不了、按要素比的几处：
    # 两次会话末行的用时、结果文件里的时刻与耗时取真实的墙钟（耗时不超过用例量到的装置会话的墙钟），令牌由装置随机生成
    pytest_cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    collected = process_exit([*pytest_cmd, "--collect-only", ORIGINAL], cwd=REPO, env=worker_env(), timeout=120)
    listing = (rf"(?:{re.escape(ORIGINAL)}::(?!{re.escape(SUPPLEMENT_PREFIX)})[^\n]+\n)+\n[1-9]\d* tests? collected"
               + _SESSION_SECONDS)
    assert typed(collected) == WorkerExit(0, matching(
        f"每行一条 {ORIGINAL} 的用例（名字都不以补充用例的前缀 {SUPPLEMENT_PREFIX} 开头），空一行之后是收集到的用例数与用时",
        lambda out: re.fullmatch(listing, out)), "")
    original = [nodeid.split("::", 1)[1] for nodeid in collected.out.split("\n\n")[0].split("\n")]

    results = tmp_path / "results.jsonl"
    started = time.monotonic()
    proc = process_exit([*pytest_cmd, HARNESS], cwd=REPO, env=worker_env(GKP_RESULTS=str(results), GKP_REGION=REGION),
                        timeout=240)
    elapsed = time.monotonic() - started
    rows = _recorded_rows(results)
    # 令牌由装置随机生成：取 harness 一行记下的那一个代入各处的前缀，它本身另按随机生成的写法核对
    token = _generated_token(rows)
    expected = [{"kind": "session_start", "ts": _RECORDED_AT, "rootdir": str(REPO), "inifile": str(REPO / "pyproject.toml"),
                 "env": {"GKP_RESULTS": str(results), "GKP_REGION": REGION, "GKP_TOKEN": token}},
                {"kind": "harness", "ts": _RECORDED_AT, "mode": "moto", "force_real_paths": False, "token": _RANDOM_TOKEN,
                 "region": REGION, "settle": 0.0, "adapt": True, "exec_role": "auto", "obs_n": 40,
                 "original_test_functions": _test_function_count((REPO / ORIGINAL).read_bytes().decode("utf-8")),
                 "original_loader": "AssertionRewritingHook", "original_file": str(REPO / ORIGINAL)}]
    # 原测试文件的用例按收集的先后各阶段都通过，用到 aws 夹具的依次换上第 n 个前缀
    taking_aws = _cases_taking_aws((REPO / ORIGINAL).read_bytes().decode("utf-8"))
    seq = iter(range(1, len(original) + 1))
    for name in original:
        case = f"{HARNESS}::{name}"
        if name.split("[", 1)[0] in taking_aws:
            expected.append({"kind": "prefix", "ts": _RECORDED_AT, "nodeid": case, "prefix": f"gkp{token}{next(seq):03d}-"})
        expected += [_injected_phase_row(elapsed, case, phase, "passed") for phase in ("setup", "call", "teardown")]
    # 补充用例在缺省的 moto 模式下都在 setup 阶段跳过；装置的会话级夹具在最后一条用例的收尾里结束、记下两行观察，这个模式下
    # 装置不经适配层注册 revision，注册一行没有计数
    for name in _SUPPLEMENTS:
        case = f"{HARNESS}::{name}"
        expected.append(_injected_phase_row(elapsed, case, "setup", "skipped",
                                            skip_reason="Skipped: 仅 real 模式（或 moto + GKP_FORCE_REAL_PATHS=1）执行"))
        if name == _SUPPLEMENTS[-1]:
            expected += [{"kind": "register_response_registeredAt", "ts": _RECORDED_AT},
                         {"kind": "describe_lineage_registeredAt", "ts": _RECORDED_AT, "with_registeredAt": 0,
                          "without_registeredAt": 0, "without": []}]
        expected.append(_injected_phase_row(elapsed, case, "teardown", "passed"))
    expected.append({"kind": "session_finish", "ts": _RECORDED_AT, "exitstatus": 0, "problems": {}})
    out = (_progress("." * len(original) + "s" * len(_SUPPLEMENTS)) + f"结果文件：{results}\n"
           f"{len(original)} passed, {len(_SUPPLEMENTS)} skipped")
    assert (typed(proc), rows) == (WorkerExit(0, matching_text(re.escape(out) + _SESSION_SECONDS), ""), expected)


# 真实账户模式代码路径的代表：推送、清理、经 boto3 默认 session 自建句柄读写表的那条，加三条补充用例；`party` 选中
# `_Party` 自身的自测（不用 aws 夹具）
_FORCE_SUBSET = ("test_realaws or test_push_worker_happy_path or test_cleanup_deletes_after_quiet_period_when_unreferenced"
                 " or test_snapshot_sees_what_the_real_run_store_writes_until_the_run_finishes or party")
# `party` 选中的原测试文件里 `_Party` 自身的四条自测，按原测试文件里的先后
_PARTY_CASES = ("test_aborted_party_held_under_a_broad_except_issues_no_further_call_and_has_ended",
                "test_hold_timeout_does_not_let_a_party_under_a_broad_except_go_on",
                "test_party_still_running_when_aborted_exits_at_its_next_hold_even_after_release",
                "test_parties_fails_the_test_when_a_party_is_still_alive_after_the_wait")


@pytest.mark.timeout(300)
def test_harness_real_account_code_paths_run_on_moto(tmp_path):
    import re
    import time

    from _exits import typed, worker_env

    # 环境只继承 worker_env 的几项，宿主上改变 pytest 行为与输出的变量（PYTEST_ADDOPTS、PY_COLORS 一类）不进子会话。用例固定不了、
    # 按要素比的几处：结果文件里的时刻、各项耗时与会话末行的用时取真实的墙钟（各项耗时不超过用例量到的这次会话的墙钟），令牌由装置
    # 随机生成，未选中的用例数随原测试文件增删用例而变，补充用例 a 的预期失败详情里带着装置的源码与对象地址（见下）
    results = tmp_path / "results.jsonl"
    started = time.monotonic()
    proc = process_exit([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", HARNESS, "-k", _FORCE_SUBSET],
                        cwd=REPO, env=worker_env(GKP_RESULTS=str(results), GKP_REGION=REGION, GKP_FORCE_REAL_PATHS="1"),
                        timeout=240)
    elapsed = time.monotonic() - started
    rows = _recorded_rows(results)
    # 令牌由装置随机生成：取 harness 一行记下的那一个代入各处的前缀，它本身另按随机生成的写法核对。用到 aws 夹具的六条用例依次
    # 换上第 1 到第 6 个前缀
    token = _generated_token(rows)
    push, cleanup, snapshot, index_creating, table_missing, observations = (f"gkp{token}{n:03d}-" for n in range(1, 7))
    push_case, cleanup_case, snapshot_case = (
        f"{HARNESS}::{name}" for name in ("test_push_worker_happy_path", "test_cleanup_deletes_after_quiet_period_when_unreferenced",
                                          "test_snapshot_sees_what_the_real_run_store_writes_until_the_run_finishes"))
    a_case, b_case, c_case = (f"{HARNESS}::{name}" for name in _SUPPLEMENTS)

    def arn(prefix: str, engine: str, revision: int) -> str:
        return f"arn:aws:ecs:{REGION}:123456789012:task-definition/{prefix}{engine}-worker:{revision}"

    def built(case: str, prefix: str) -> dict:
        """惰性建表真正建出这条用例的 runs 表时记下的一行：建表等了多久取真实的墙钟，按要素比。moto 上建表只用几毫秒，秒数按毫秒
        写下时多半仍在会话墙钟的上界之内，这一项比不出单位写错。"""
        return {"kind": "lazy_table_built", "ts": _RECORDED_AT, "nodeid": case, "table": f"{prefix}runs",
                "seconds": _mirror_seconds(elapsed, 2)}

    # 补充用例 a 在 moto 上构造不出「索引仍在建立」（索引一建即 ACTIVE）：观察作废，按设计以 xfail 结束。预期失败的详情是 pytest 的
    # 回溯：开头是用例的 aws 参数（对象地址按要素比）、一个空行与装置里这条用例的第一个装饰器，逐字比；之后到失败点之前是这条用例的
    # 源码，随装置的源码而变，每一行的内容都接受，但其中要有这条用例的定义行，不许有别的失败点（以 E 开头的行）与链接的异常；失败点
    # 与其后的文件位置写全，只有行号按要素比
    index = {"IndexStatus": "ACTIVE", "Backfilling": None, "ItemCount": None}
    void = f"观察作废：pass 前后的索引状态不都是 CREATING（前 {index}，后 {index}）"
    source_lines = r"(?:(?!E |During handling of the above exception|The above exception was the direct cause).*\n)*"
    xfail_detail = matching_text(_injected_pattern(_INJECTED_AWS_ARG + "\n    @_REAL_ONLY\n") + source_lines
                                 + re.escape(f"    def {_SUPPLEMENTS[0]}(aws):\n") + source_lines
                                 + re.escape(f"E           _pytest.outcomes.XFailed: {void}\n\n{HARNESS}:") + r"\d+: XFailed")
    # 补充用例 c 的几项观察：moto 上每一次写入之后立即读得到、删掉的立即读不到
    seen_at_once = {"rows": [{"i": i, "immediate": True, "delay_s": 0.0} for i in range(40)], "immediate": 40,
                    "summary": {"n": 40, "never": 0, "max_s": 0.0, "mean_s": 0.0}}
    expected = [
        {"kind": "session_start", "ts": _RECORDED_AT, "rootdir": str(REPO), "inifile": str(REPO / "pyproject.toml"),
         "env": {"GKP_RESULTS": str(results), "GKP_REGION": REGION, "GKP_FORCE_REAL_PATHS": "1", "GKP_TOKEN": token}},
        {"kind": "harness", "ts": _RECORDED_AT, "mode": "moto", "force_real_paths": True, "token": _RANDOM_TOKEN,
         "region": REGION, "settle": 0.0, "adapt": True, "exec_role": "auto", "obs_n": 40,
         "original_test_functions": _test_function_count((REPO / ORIGINAL).read_bytes().decode("utf-8")),
         "original_loader": "AssertionRewritingHook", "original_file": str(REPO / ORIGINAL)},
        # 用 aws 夹具的用例：一行 prefix，两个引擎的种子模板各补上执行角色的一行适配，收尾没有失败、各记一行 teardown
        *_injected_seeded_rows(elapsed, push_case, push), _injected_phase_row(elapsed, push_case, "call", "passed"),
        _injected_teardown_row(push_case, push, [f"{push}runs"]), _injected_phase_row(elapsed, push_case, "teardown", "passed"),
        *_injected_seeded_rows(elapsed, cleanup_case, cleanup), built(cleanup_case, cleanup),
        _injected_phase_row(elapsed, cleanup_case, "call", "passed"),
        _case_teardown_row(cleanup_case, cleanup, table_built=[f"{cleanup}runs"]),
        _injected_phase_row(elapsed, cleanup_case, "teardown", "passed"),
        # 经 boto3 默认 session 自建句柄读写表的那条：惰性建表同样建出了表，自建句柄的写入计进 ddb_writes
        *_injected_seeded_rows(elapsed, snapshot_case, snapshot), built(snapshot_case, snapshot),
        _injected_phase_row(elapsed, snapshot_case, "call", "passed"),
        {"kind": "teardown", "ts": _RECORDED_AT, "nodeid": snapshot_case, "prefix": snapshot, "failures": 0,
         "table_built": [f"{snapshot}runs"], "table_create_unconfirmed": [], "pending_never_built": [], "ddb_writes": 6},
        _injected_phase_row(elapsed, snapshot_case, "teardown", "passed"),
        # 不用 aws 夹具的 `_Party` 自身的自测：没有 prefix、适配、建表与 teardown 一行
        *(_injected_phase_row(elapsed, f"{HARNESS}::{name}", phase, "passed") for name in _PARTY_CASES
          for phase in ("setup", "call", "teardown")),
        *_injected_seeded_rows(elapsed, a_case, index_creating),
        {"kind": "step", "ts": _RECORDED_AT, "nodeid": "a:index-creating", "step": "table without GSI ready, 300 STATE items written"},
        {"kind": "index_creating_observation", "ts": _RECORDED_AT, "nodeid": "a:index-creating", "before": index, "after": index,
         "valid": False, "candidate_active": False, "deregistered": [arn(index_creating, "novaact", 2)],
         "out": f"清理：回收 1 个 revision（{index_creating}novaact-worker:2）", "err": "",
         "deleted": [arn(index_creating, "novaact", 2)],
         "kept": []},
        {"kind": "index_became_active", "ts": _RECORDED_AT, "nodeid": "a:index-creating",
         "seconds_after_update": _mirror_seconds(elapsed, 1),
         "state": index},
        {"kind": "index_active_pass", "ts": _RECORDED_AT, "nodeid": "a:index-creating", "reclaimed": True, "deleted": [], "kept": [],
         "out": "", "err": ""},
        _injected_phase_row(elapsed, a_case, "call", "skipped", xfail_reason=void, xfail_detail=xfail_detail),
        _case_teardown_row(a_case, index_creating, table_built=[f"{index_creating}runs"]),
        _injected_phase_row(elapsed, a_case, "teardown", "passed"),
        *_injected_seeded_rows(elapsed, b_case, table_missing),
        {"kind": "table_missing_observation", "ts": _RECORDED_AT, "nodeid": "b:table-missing", "candidate_active": True,
         "deregistered": [], "out": "",
         "err": (f"警告：读取运行记录表 {table_missing}runs 的状态失败（An error occurred (ResourceNotFoundException) when calling "
                    f"the DescribeTable operation: Requested resource not found: Table: {table_missing}runs not found），无法确认"
                    "哪些旧的 worker revision 仍在使用，这次没有回收旧的 revision；下次 push-worker 或 gherkai deploy 会再试。"),
         "kept": [[arn(table_missing, "novaact", 2), "已退休，本次无法确认是否仍有未到终态的 run 引用"]]},
        _injected_phase_row(elapsed, b_case, "call", "passed"),
        _case_teardown_row(b_case, table_missing), _injected_phase_row(elapsed, b_case, "teardown", "passed"),
        *_injected_seeded_rows(elapsed, c_case, observations),
        {"kind": "obs_ssm_put_then_by_path", "ts": _RECORDED_AT, **seen_at_once},
        {"kind": "obs_ecs_tag_then_describe_other_client", "ts": _RECORDED_AT, **seen_at_once},
        {"kind": "obs_ecs_tag_untag_then_read", "ts": _RECORDED_AT,
         "rows": [{"i": i, "absent_now_same": True, "absent_now_other": True, "absent_2s_same": True, "absent_2s_other": True}
                  for i in range(40)],
         "counts": {"absent_now_same": 40, "absent_now_other": 40, "absent_2s_same": 40, "absent_2s_other": 40}, "n": 40,
         "final_after_10s": {"absent_same": True, "absent_other": True}},
        {"kind": "obs_describe_registeredAt", "ts": _RECORDED_AT, "no_lineage_without_registeredAt": 2,
         "lineage_without_registeredAt": 1,
         "without": [arn(observations, "novaact", 1), arn(observations, "midscene", 1), arn(observations, "novaact", 2)],
         "register_response_counts": {"without_registeredAt": 17}},
        _injected_phase_row(elapsed, c_case, "call", "passed"),
        _injected_teardown_row(c_case, observations, [f"{observations}runs"]),
        # 装置的会话级夹具在最后一条用例的收尾里结束时记下的两行：moto 的注册应答都不带 registeredAt，带血缘的 revision 被 describe
        # 时同样不带
        {"kind": "register_response_registeredAt", "ts": _RECORDED_AT, "without_registeredAt": 17},
        {"kind": "describe_lineage_registeredAt", "ts": _RECORDED_AT, "with_registeredAt": 0, "without_registeredAt": 5,
         "without": [arn(prefix, "novaact", 2) for prefix in (push, cleanup, index_creating, table_missing, observations)]},
        _injected_phase_row(elapsed, c_case, "teardown", "passed"),
        {"kind": "session_finish", "ts": _RECORDED_AT, "exitstatus": 0, "problems": {}}]
    out = (re.escape(_progress("." * (3 + len(_PARTY_CASES)) + "x..") + f"结果文件：{results}\n9 passed, ")
           + r"[1-9]\d* deselected" + re.escape(", 1 xfailed") + _SESSION_SECONDS)
    assert (typed(proc), rows) == (WorkerExit(0, matching_text(out), ""), expected)


# ── 失败不被装置吞掉 ─────────────────────────────────────────────────────────────

# 追加在测试文件副本末尾的注入用例；它们在原模块的命名空间里执行，与原用例同样经原模块的全局读前缀
_INJECTED = '''

import os


def test_injected_assertion_failure(aws):
    seed_backend(aws)
    assert "a" == "b", "INJECTED-ASSERTION"


def _injected_deep(n):
    if n == 0:
        raise RuntimeError("INJECTED-DEEP-CAUSE")
    _injected_deep(n - 1)


def test_injected_long_traceback(aws):
    _injected_deep(60)   # 失败信息远超几十行，异常的原因在最后


def test_injected_exception(aws):
    seed_backend(aws)
    raise RuntimeError("INJECTED-EXCEPTION")


def test_injected_teardown_failure(aws):
    seed_backend(aws)
    aws.ddb.describe_table(TableName=names.default_name(PREFIX, names.BASE_RUNS_TABLE))  # 让惰性建表真正建出这张表

    def refuse(**_):
        raise RuntimeError("INJECTED-TEARDOWN")
    aws.ddb.raw.delete_table = refuse   # 收尾删表用的正是这个 client；用例本身通过


def test_injected_lingering_party(aws):
    seed_backend(aws)
    gate = threading.Event()   # 不设置：这一方一直不结束，中止对它不起作用
    stuck = _Party("INJECTED-STUCK", lambda: gate.wait(60.0), timeout=0.2)
    with pytest.raises(AssertionError, match="中止之后仍未结束的参与方"):
        with _parties(stuck):
            stuck.start_until_held()


def test_injected_after_lingering(aws):
    seed_backend(aws)


def test_injected_party_resumes_during_cleanup(aws):
    """一方在用例结束时仍存活，若清理照常执行，它在清理期间恢复执行、注册一个 revision 并结束：清理之后再查询残留时它已
    不在，资源却留在账户里。清理列举 SSM 参数（ECS 那一步之后）时放行它，并在 INJECTED_MARKS 文件里记下清理确实开始了。"""
    templates = seed_backend(aws)
    resumed = threading.Event()

    def late_write():
        if resumed.wait(5.0):
            _register_unmapped(aws, templates, digest="sha256:" + "f" * 64, variant="late")

    writer = _Party("INJECTED-LATE-WRITER", late_write, timeout=0.2)
    with pytest.raises(AssertionError, match="中止之后仍未结束的参与方"):
        with _parties(writer):
            writer.start_until_held()
    listing = aws.ssm.get_parameters_by_path

    def listing_during_cleanup(**kw):
        with open(os.environ["INJECTED_MARKS"], "a", encoding="utf-8") as fh:
            fh.write("cleanup started\\n")
        resumed.set()
        writer._thread.join(5.0)
        return listing(**kw)
    aws.ssm.get_parameters_by_path = listing_during_cleanup   # 收尾列举 SSM 参数用的正是这个 client


def test_injected_after_resuming(aws):
    seed_backend(aws)


@pytest.mark.timeout(3, method="signal")
def test_injected_teardown_interrupted(aws):
    seed_backend(aws)
    aws.ddb.describe_table(TableName=names.default_name(PREFIX, names.BASE_RUNS_TABLE))  # 让惰性建表真正建出这张表

    def slow(**_):
        time.sleep(30)
    aws.ddb.raw.delete_table = slow   # 收尾删表时被 signal 方式的超时打断


@pytest.mark.timeout(3, method="thread")
def test_injected_teardown_killed(aws):
    seed_backend(aws)
    aws.ddb.describe_table(TableName=names.default_name(PREFIX, names.BASE_RUNS_TABLE))  # 让惰性建表真正建出这张表

    def slow(**_):
        time.sleep(30)
    aws.ddb.raw.delete_table = slow   # 收尾删表时 thread 方式的超时直接终止进程，装置来不及记下任何一行


def _injected_client_error(operation, code):
    from botocore.exceptions import ClientError
    return ClientError({"Error": {"Code": code, "Message": "INJECTED-CLIENT-ERROR"}}, operation)


def _injected_error(form, operation, code):
    """form：client 即 ClientError 本身；same-text 是文字相同的 RuntimeError；as-cause 是以它为起因的 AssertionError。"""
    error = _injected_client_error(operation, code)
    if form == "same-text":
        return RuntimeError(str(error))
    if form == "as-cause":
        wrapped = AssertionError("INJECTED-WRAPPED")
        wrapped.__cause__ = error
        return wrapped
    return error


@pytest.fixture
def _injected_stage(request):
    """在 setup 或 teardown 阶段抛出与预期失败相同操作、相同错误码的 ClientError；取 call 时什么也不做。"""
    if request.param == "setup":
        raise _injected_client_error("PutImage", "InvalidParameterException")
    yield request.param
    if request.param == "teardown":
        raise _injected_client_error("PutImage", "InvalidParameterException")


# 与原用例同名、定义在后：替换它，按参数在 call 阶段（或 setup、teardown 阶段）抛出给定形态、操作与错误码的异常
@pytest.mark.parametrize("_injected_stage, form, operation, code", [
    ("call", "client", "PutImage", "InvalidParameterException"),
    ("call", "client", "CreateRepository", "AccessDeniedException"),
    ("call", "client", "PutImage", "AccessDeniedException"),
    ("setup", "client", "PutImage", "InvalidParameterException"),
    ("teardown", "client", "PutImage", "InvalidParameterException"),
    ("call", "same-text", "PutImage", "InvalidParameterException"),
    ("call", "as-cause", "PutImage", "InvalidParameterException"),
], indirect=["_injected_stage"],
   ids=["matching", "other-operation", "other-code", "in-setup", "in-teardown", "same-text", "as-cause"])
def test_repush_retires_the_replaced_revision_and_prints_digest_change(aws, _injected_stage, form, operation, code):
    seed_backend(aws)
    if _injected_stage == "call":
        raise _injected_error(form, operation, code)


def test_injected_same_error_in_another_case(aws):
    seed_backend(aws)
    raise _injected_client_error("PutImage", "InvalidParameterException")


@pytest.fixture
def _injected_residue(request):
    """在装置的 aws 夹具之前起一层外层模拟环境并预置同前缀的资源：moto 的模拟环境嵌套时内层不重置，aws 夹具开始时的
    残留检查因此能看到它们。前缀按装置的规则拼出（令牌取 GKP_TOKEN，序号即这条用例在本次会话里用到 aws 夹具的次序）。"""
    kind, seq = request.param
    prefix = f"gkp{os.environ['GKP_TOKEN']}{seq:03d}-"
    region = os.environ["AWS_REGION"]
    with mock_aws():
        if kind == "repo":
            boto3.client("ecr", region_name=region).create_repository(
                repositoryName=names.ecr_repo_name(prefix, "novaact"))
        else:
            ecs = boto3.client("ecs", region_name=region)
            arn = ecs.register_task_definition(
                family=names.task_def_name(prefix, "novaact"),
                containerDefinitions=[{"name": "c", "image": "busybox", "memory": 512}],
            )["taskDefinition"]["taskDefinitionArn"]
            ecs.deregister_task_definition(taskDefinition=arn)
        yield prefix


@pytest.mark.parametrize("_injected_residue", [("repo", 1), ("inactive", 2)], indirect=True, ids=["repo", "inactive"])
def test_injected_residue(_injected_residue, aws):
    assert PREFIX == _injected_residue
    seed_backend(aws)

@pytest.fixture
def _injected_tables_after_teardown():
    """外层模拟环境（同 `_injected_residue`）：装置的 aws 夹具收尾之后，把模拟账户里还在的表名写进 INJECTED_MARKS。"""
    import json

    region = os.environ["AWS_REGION"]
    with mock_aws():
        yield
        left = boto3.session.Session(region_name=region).client("dynamodb").list_tables()["TableNames"]
        with open(os.environ["INJECTED_MARKS"], "w", encoding="utf-8") as fh:
            fh.write(json.dumps(left))


@pytest.mark.parametrize("path", ["lazy", "direct"])
def test_injected_create_table_response_lost(_injected_tables_after_teardown, aws, path):
    """建表请求已被服务端接受（表已在建），客户端随后收到连接错误：lazy 经惰性建表发出请求，direct 像补充用例 a 那样先
    关掉惰性建表、直接用底下的 client 建表（不经装置登记）。收尾都要删掉这张表。"""
    from botocore.exceptions import ConnectionClosedError

    seed_backend(aws)
    table = names.default_name(PREFIX, names.BASE_RUNS_TABLE)
    create = aws.ddb.raw.create_table

    def accepted_then_lost(**kw):
        create(**kw)
        raise ConnectionClosedError(endpoint_url="https://dynamodb.injected")
    aws.ddb.raw.create_table = accepted_then_lost
    with pytest.raises(ConnectionClosedError):
        if path == "lazy":
            aws.ddb.describe_table(TableName=table)   # 惰性建表在这里真正发出建表请求
        else:
            aws.ddb.disable_lazy()
            aws.ddb.raw.create_table(
                TableName=table, BillingMode="PAY_PER_REQUEST",
                KeySchema=[{"AttributeName": "run_id", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "run_id", "AttributeType": "S"}])
    assert table in aws.ddb.raw.list_tables()["TableNames"]


def test_injected_table_outside_the_prefix(_injected_tables_after_teardown, aws):
    """经惰性建表建了一张名字不以本用例前缀开头的表：收尾不删它，记一条收尾失败。"""
    aws.ddb.create_table(TableName="gkpforeign-table", BillingMode="PAY_PER_REQUEST",
                         KeySchema=[{"AttributeName": "run_id", "KeyType": "HASH"}],
                         AttributeDefinitions=[{"AttributeName": "run_id", "AttributeType": "S"}])
    aws.ddb.describe_table(TableName="gkpforeign-table")   # 惰性建表在这里真正发出建表请求

'''


PRODUCTION_PACKAGE = "deploy_aws/gherkai_deploy_aws"
# 被测代码复制模板时漏掉 executionRoleArn 的变异：只在副本里做（见 `_injected_mirror`）
_COPY_PAYLOAD = "payload = {k: v for k, v in td.items() if k not in _READ_ONLY_TASK_DEF_KEYS}"
_COPY_PAYLOAD_DROPPING_ROLE = ("payload = {k: v for k, v in td.items() if k not in _READ_ONLY_TASK_DEF_KEYS"
                               " and k != \"executionRoleArn\"}")


def _injected_mirror(tmp_path, *, drop_role_in_copy: bool = False):
    """注入手段：把装置（harness.py、conftest.py）与测试文件按仓库里的相对路径复制进 tmp_path，在测试文件副本末尾追加
    `_INJECTED`，返回副本的根目录。测试文件与装置按相对路径导入的三个辅助（部署命令从命令行入口进入的装置、它用的出口辅助与各包共用的
    测试环境）一并复制。
    对副本执行装置，仓库里的装置与测试文件都不改动；装置本身没有任何故障注入开关，
    注入只存在于这份临时副本里，对真实账户执行仓库里的装置时不可能被触发。副本外没有 pyproject.toml，命令行另给超时。
    `drop_role_in_copy` 另把被测代码的包复制进副本，变异它从模板复制 revision 的那一行（漏掉 executionRoleArn），
    执行时经 PYTHONPATH 让副本里的包先于仓库里的包被导入（见 `_harness_exit_on_injected_mirror`）。"""
    root = tmp_path / "mirror"
    for rel in ("tools/workers_real_aws/harness.py", "tools/workers_real_aws/conftest.py", ORIGINAL,
                "deploy_aws/tests/_deploy_exits.py", "cli/tests/_exits.py", "cli/tests/_test_environment.py"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO / rel, root / rel)
    with (root / ORIGINAL).open("a", encoding="utf-8") as fh:
        fh.write(_INJECTED)
    if drop_role_in_copy:
        shutil.copytree(REPO / PRODUCTION_PACKAGE, root / PRODUCTION_PACKAGE,
                        ignore=shutil.ignore_patterns("__pycache__"))
        source = (REPO / PRODUCTION_PACKAGE / "workers.py").read_bytes().decode("utf-8")
        assert source.count(_COPY_PAYLOAD) == 1, "被测代码复制模板的那一行变了，变异需要同步"
        (root / PRODUCTION_PACKAGE / "workers.py").write_text(source.replace(_COPY_PAYLOAD, _COPY_PAYLOAD_DROPPING_ROLE),
                                                              encoding="utf-8")
    return root


def _mirror_session(tmp_path, select: str) -> tuple[WorkerExit, str, float]:
    """在 `_injected_mirror` 建的副本上以真实账户模式的代码路径执行装置，只执行 select 选中的用例：返回这个 pytest 会话的整份出口、它
    写下的结果文件的全文（没有写下时为空串）与会话用掉的墙钟秒数（结果文件里记下的每一项耗时都不超过它）。不给 GKP_TOKEN，令牌由
    装置随机生成：会话里第 n 条用到 aws 夹具的用例的前缀是 gkp<令牌><三位的 n>-。子会话的环境只继承 `worker_env` 的几项：宿主上
    改变 pytest 输出的变量（PY_COLORS、PYTEST_ADDOPTS 一类）与改变 moto 账号的 MOTO_ACCOUNT_ID 不进子会话，判定不随执行测试的
    shell 而变。"""
    import time
    from _exits import worker_env

    root = _injected_mirror(tmp_path)
    results = tmp_path / "results.jsonl"
    env = worker_env(GKP_RESULTS=str(results), GKP_REGION=REGION, GKP_FORCE_REAL_PATHS="1")
    started = time.monotonic()
    got = process_exit([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", HARNESS, "--timeout=60", "-k", select],
                       cwd=root, env=env, timeout=120)
    elapsed = time.monotonic() - started
    return got, results.read_bytes().decode("utf-8") if results.exists() else "", elapsed


# 在副本上执行装置时用例固定不了、按要素比的几项：键是 `_mirror_text` 里的记号，值是那一处匹配的正则。依次是对象的地址；未选中的
# 用例数（随 deploy_aws/tests/test_workers.py 的用例数而变）；pytest 末行的会话耗时（不满一分钟时只写秒数，否则另在括号里写时分秒）
_MIRROR_HOLES = {"<地址>": "0x[0-9a-f]+", "<未选中数>": "[1-9][0-9]*",
                 "<耗时>": r"[0-9]+\.[0-9]{2}s(?: \([0-9]+:[0-9]{2}:[0-9]{2}\))?"}
# 不给 GKP_TOKEN 时装置随机生成的令牌：4 位小写字母数字，以字母结尾
_RANDOM_TOKEN = matching_text(r"[a-z0-9]{3}[a-z]")


def _test_function_count(source: str) -> int:
    """源码 source 在模块层定义了几个名字以 test_ 开头的函数（同名的重新定义算一个），按语法树数出，不执行它。"""
    import ast
    return len({node.name for node in ast.parse(source).body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_")})


def _mirror_seconds(elapsed: float, digits: int):
    """结果文件里一项取真实墙钟的耗时：装置按 digits 位小数取整，值不小于 0、不超过子会话用掉的墙钟 elapsed。确切的值固定不了，
    只核取整与上下界。"""
    return matching(f"0 到 {elapsed:.3f} 之间、至多 {digits} 位小数的秒数",
                    lambda s: type(s) is float and 0 <= s <= elapsed and round(s, digits) == s)


def _mirror_token(results: str) -> str:
    """结果文件全文 results 里 harness 一行记下的令牌；没有这一行时为空串，之后的整份比对随之失败。"""
    return next((row.get("token", "") for row in json_lines(results).value if row.get("kind") == "harness"), "")


def _mirror_text(text: str):
    """整串匹配 text 的期望：`_MIRROR_HOLES` 的各个记号处匹配那一项的正则，其余按字面。"""
    import re
    pieces = re.split("(" + "|".join(map(re.escape, _MIRROR_HOLES)) + ")", text)
    return matching_text("".join(_MIRROR_HOLES[piece] if i % 2 else re.escape(piece) for i, piece in enumerate(pieces)))


def _mirror_line(text: str) -> int:
    """副本里的测试文件（原测试文件接上 `_INJECTED`）中 `_INJECTED` 里内容为 text 的那一行的行号。"""
    return (REPO / ORIGINAL).read_bytes().count(b"\n") + _INJECTED.split("\n").index(text) + 1


def _mirror_test_functions() -> int:
    """副本里的测试文件（原测试文件接上 `_INJECTED`）在模块层定义的用例函数数。"""
    return _test_function_count((REPO / ORIGINAL).read_bytes().decode("utf-8") + _INJECTED)


def _mirror_session_rows(tmp_path, token: str) -> list[dict]:
    """结果文件开头的 session_start 与 harness 两行。token 是从结果文件里取出的令牌：session_start 一行记下装置写回的 GKP_TOKEN，
    harness 一行的令牌另按随机生成的写法核对。副本外没有 pyproject.toml，pytest 的 rootdir 是副本的根。"""
    root = (tmp_path / "mirror").resolve()
    env = {"GKP_RESULTS": str(tmp_path / "results.jsonl"), "GKP_REGION": REGION, "GKP_FORCE_REAL_PATHS": "1", "GKP_TOKEN": token}
    return [{"kind": "session_start", "ts": _RECORDED_AT, "env": env, "rootdir": str(root), "inifile": ""},
            {"kind": "harness", "ts": _RECORDED_AT, "mode": "moto", "force_real_paths": True,
             "token": _RANDOM_TOKEN, "region": REGION, "settle": 0.0, "adapt": True, "exec_role": "auto",
             "obs_n": 40, "original_test_functions": _mirror_test_functions(), "original_loader": "AssertionRewritingHook",
             "original_file": str(root / ORIGINAL)}]


def _mirror_summary_harness(tmp_path, token: str) -> str:
    """summarize.py 的输出里 harness 那一行（各值转成字符串）。"""
    return (f"harness {{'mode': 'moto', 'force_real_paths': 'True', 'token': '{token}', 'region': '{REGION}', 'settle': '0.0', "
            f"'adapt': 'True', 'exec_role': 'auto', 'obs_n': '40', 'original_test_functions': '{_mirror_test_functions()}', "
            f"'original_loader': 'AssertionRewritingHook', 'original_file': '{(tmp_path / 'mirror').resolve() / ORIGINAL}'}}\n")


def _mirror_phase(elapsed: float, case: str, phase: str, outcome: str, **extra) -> dict:
    """结果文件里注入用例 case 一个阶段的 test 一行；elapsed 是子会话用掉的墙钟秒数。"""
    return {"kind": "test", "ts": _RECORDED_AT, "nodeid": f"{HARNESS}::{case}", "phase": phase, "outcome": outcome,
            "duration": _mirror_seconds(elapsed, 3), **extra}


def _mirror_case_start(elapsed: float, case: str, prefix: str) -> list[dict]:
    """用到 aws 夹具的注入用例开始时的 prefix 一行与 setup 阶段一行。"""
    return [{"kind": "prefix", "ts": _RECORDED_AT, "nodeid": f"{HARNESS}::{case}", "prefix": prefix},
            _mirror_phase(elapsed, case, "setup", "passed")]


def _mirror_adaptations(case: str, prefix: str) -> list[dict]:
    """seed_backend 为两个引擎注册 revision 时装置的适配（补上执行角色），各一行。"""
    return [{"kind": "adaptation", "ts": _RECORDED_AT, "nodeid": f"{HARNESS}::{case}", "family": f"{prefix}{engine}-worker",
             "arn": f"arn:aws:ecs:{REGION}:123456789012:task-definition/{prefix}{engine}-worker:1", "changes": ["executionRoleArn"]}
            for engine in ("novaact", "midscene")]


def _mirror_teardown(case: str, prefix: str, *, failures: int, built: list[str], pending: list[str]) -> dict:
    """aws 夹具收尾完成时的 teardown 一行：built 是惰性建表真正建出的表，pending 是记下了参数、从未发出建表请求的表。"""
    return {"kind": "teardown", "ts": _RECORDED_AT, "nodeid": f"{HARNESS}::{case}", "prefix": prefix, "failures": failures,
            "table_built": built, "table_create_unconfirmed": [], "pending_never_built": pending, "ddb_writes": 0}


def _mirror_registered_at(without: int) -> list[dict]:
    """装置的会话级夹具在最后一条用例的收尾里结束时记下的两行：注册 revision 的应答里不带 registeredAt 的有 without 个；注入的用例
    没有带 TAGS 查询带血缘的 revision，后一行的计数都是 0。"""
    return [{"kind": "register_response_registeredAt", "ts": _RECORDED_AT, "without_registeredAt": without},
            {"kind": "describe_lineage_registeredAt", "ts": _RECORDED_AT, "with_registeredAt": 0, "without_registeredAt": 0,
             "without": []}]


def _indented(text: str) -> str:
    """summarize.py 写出失败信息的样子：每行缩进 4 格。"""
    return "".join(f"    {line}\n" for line in text.split("\n"))


@pytest.mark.timeout(180)
def test_a_failing_assertion_and_an_exception_end_the_session_with_a_nonzero_code(tmp_path):
    from _exits import typed

    got, results, elapsed = _mirror_session(
        tmp_path, "injected_assertion_failure or injected_exception or injected_long_traceback")
    # 令牌由装置随机生成：取 harness 一行记下的那一个代入各处的前缀，它本身另按随机生成的写法核对
    token = _mirror_token(results)
    assertion_prefix, deep_prefix, exception_prefix = (f"gkp{token}{n:03d}-" for n in (1, 2, 3))
    assertion_at = _mirror_line('    assert "a" == "b", "INJECTED-ASSERTION"')
    exception_at = _mirror_line('    raise RuntimeError("INJECTED-EXCEPTION")')
    deep_call_at = _mirror_line("    _injected_deep(60)   # 失败信息远超几十行，异常的原因在最后")
    recursion_at = _mirror_line("    _injected_deep(n - 1)")
    cause_at = _mirror_line('        raise RuntimeError("INJECTED-DEEP-CAUSE")')
    # 失败信息里 pytest 写出用例的 aws 参数，其中各个句柄的地址每次执行都不同
    aws_arg = ("aws = Aws(ssm=<botocore.client.SSM object at <地址>>, ecs=<harness.AdaptedEcs object at <地址>>, "
               "ecr=<botocore.client.ECR object at <地址>>, ddb=<harness.LazyDdb object at <地址>>)\n")
    assertion = (aws_arg + "\n"
                 "    def test_injected_assertion_failure(aws):\n"
                 "        seed_backend(aws)\n"
                 '>       assert "a" == "b", "INJECTED-ASSERTION"\n'
                 "E       AssertionError: INJECTED-ASSERTION\n"
                 "E       assert 'a' == 'b'\n"
                 "E         \n"
                 "E         - b\n"
                 "E         + a\n"
                 "\n"
                 f"deploy_aws/tests/test_workers.py:{assertion_at}: AssertionError")
    exception = (aws_arg + "\n"
                 "    def test_injected_exception(aws):\n"
                 "        seed_backend(aws)\n"
                 '>       raise RuntimeError("INJECTED-EXCEPTION")\n'
                 "E       RuntimeError: INJECTED-EXCEPTION\n"
                 "\n"
                 f"deploy_aws/tests/test_workers.py:{exception_at}: RuntimeError")
    # 长 traceback 完整保存：失败信息共 138 行，其中 60 层递归各占两行，异常的原因在末尾，结果文件里留着它
    separator = "_ " * 40 + "\n"
    frame = f"deploy_aws/tests/test_workers.py:{recursion_at}: in _injected_deep\n    _injected_deep(n - 1)\n"
    cause = (separator + "\n"
             "n = 0\n"
             "\n"
             "    def _injected_deep(n):\n"
             "        if n == 0:\n"
             '>           raise RuntimeError("INJECTED-DEEP-CAUSE")\n'
             "E           RuntimeError: INJECTED-DEEP-CAUSE\n"
             "\n"
             f"deploy_aws/tests/test_workers.py:{cause_at}: RuntimeError")
    deep = (aws_arg + "\n"
            "    def test_injected_long_traceback(aws):\n"
            ">       _injected_deep(60)   # 失败信息远超几十行，异常的原因在最后\n"
            "        ^^^^^^^^^^^^^^^^^^\n"
            "\n"
            f"deploy_aws/tests/test_workers.py:{deep_call_at}: \n"
            + separator + frame * 60 + cause)
    # 未选中的用例数随原测试文件的用例数而变，会话耗时取真实的墙钟，按要素比
    out = ("FFF                                                                      [100%]\n"
           "=================================== FAILURES ===================================\n"
           "_______________________ test_injected_assertion_failure ________________________\n"
           "\n"
           + assertion + "\n"
           "_________________________ test_injected_long_traceback _________________________\n"
           "\n"
           + deep + "\n"
           "___________________________ test_injected_exception ____________________________\n"
           "\n"
           + exception + "\n"
           f"结果文件：{tmp_path / 'results.jsonl'}\n"
           "=========================== short test summary info ============================\n"
           f"FAILED {HARNESS}::test_injected_assertion_failure - A...\n"
           f"FAILED {HARNESS}::test_injected_long_traceback - Runt...\n"
           f"FAILED {HARNESS}::test_injected_exception - RuntimeEr...\n"
           "3 failed, <未选中数> deselected in <耗时>\n")
    # 用例失败时收尾照常执行；没有调用 seed_backend 的那一条没有适配，也没有记下待建的表
    rows = [*_mirror_session_rows(tmp_path, token),
            *_mirror_case_start(elapsed, "test_injected_assertion_failure", assertion_prefix),
            *_mirror_adaptations("test_injected_assertion_failure", assertion_prefix),
            _mirror_phase(elapsed, "test_injected_assertion_failure", "call", "failed", longrepr=_mirror_text(assertion)),
            _mirror_teardown("test_injected_assertion_failure", assertion_prefix, failures=0, built=[],
                             pending=[f"{assertion_prefix}runs"]),
            _mirror_phase(elapsed, "test_injected_assertion_failure", "teardown", "passed"),
            *_mirror_case_start(elapsed, "test_injected_long_traceback", deep_prefix),
            _mirror_phase(elapsed, "test_injected_long_traceback", "call", "failed", longrepr=_mirror_text(deep)),
            _mirror_teardown("test_injected_long_traceback", deep_prefix, failures=0, built=[], pending=[]),
            _mirror_phase(elapsed, "test_injected_long_traceback", "teardown", "passed"),
            *_mirror_case_start(elapsed, "test_injected_exception", exception_prefix),
            *_mirror_adaptations("test_injected_exception", exception_prefix),
            _mirror_phase(elapsed, "test_injected_exception", "call", "failed", longrepr=_mirror_text(exception)),
            _mirror_teardown("test_injected_exception", exception_prefix, failures=0, built=[],
                             pending=[f"{exception_prefix}runs"]),
            *_mirror_registered_at(4),
            _mirror_phase(elapsed, "test_injected_exception", "teardown", "passed"),
            {"kind": "session_finish", "ts": _RECORDED_AT, "exitstatus": 1, "problems": {}}]
    # summarize.py 打印每条失败用例失败信息的末尾 12 行（长 traceback 的原因在其中），并注明略去了前面多少行
    summary = ("{('setup', 'passed'): 3, ('call', 'failed'): 3, ('teardown', 'passed'): 3}\n"
               "需要处理：无\n"
               "会话退出码 [1]\n"
               + _mirror_summary_harness(tmp_path, token)
               + "FAILED test_injected_assertion_failure [call]\n"
               + _indented(assertion)
               + "FAILED test_injected_long_traceback [call]\n"
               "    （略去前 126 行）\n"
               + _indented(frame + cause)
               + "FAILED test_injected_exception [call]\n"
               + _indented(exception)
               + "register_response_registeredAt {'without_registeredAt': '4'}\n"
               "describe_lineage_registeredAt {'with_registeredAt': '0', 'without_registeredAt': '0', 'without': '[]'}\n"
               "adaptations {('executionRoleArn',): 4}\n"
               "tables built 0 seconds None\n"
               "teardowns 3 with failures 0 skipped 0\n")
    assert (typed(got), json_lines(results), typed(_summary_of(tmp_path / "results.jsonl"))) == (
        WorkerExit(1, _mirror_text(out), ""), rows, WorkerExit(0, _mirror_text(summary), ""))


@pytest.mark.timeout(180)
def test_a_teardown_failure_ends_the_session_with_a_nonzero_code_although_the_case_passed(tmp_path):
    from _exits import typed

    got, results, elapsed = _mirror_session(tmp_path, "injected_teardown_failure")
    # 令牌由装置随机生成：取 harness 一行记下的那一个代入前缀，它本身另按随机生成的写法核对
    token = _mirror_token(results)
    case, prefix = "test_injected_teardown_failure", f"gkp{token}001-"
    table = f"{prefix}runs"
    problem = {"prefix": prefix, "step": "delete_table", "target": table, "error": "RuntimeError('INJECTED-TEARDOWN')"}
    # 未选中的用例数随原测试文件的用例数而变，会话耗时取真实的墙钟，按要素比
    out = (".                                                                        [100%]\n"
           "======================= 装置记下的问题（与用例的通过与否无关，会话因此以非零退出码结束） =======================\n"
           f'收尾失败 {HARNESS}::{case}：{{"prefix": "{prefix}", "step": "delete_table", "target": "{table}", '
           '"error": "RuntimeError(\'INJECTED-TEARDOWN\')"}\n'
           "moto 模式下的资源随每条用例的模拟环境一起消失，不必清扫；这些问题说明装置或测试文件需要修正\n"
           f"结果文件：{tmp_path / 'results.jsonl'}\n"
           "1 passed, <未选中数> deselected, 1 装置问题 in <耗时>\n")
    rows = [*_mirror_session_rows(tmp_path, token),
            *_mirror_case_start(elapsed, case, prefix),
            *_mirror_adaptations(case, prefix),
            {"kind": "lazy_table_built", "ts": _RECORDED_AT, "nodeid": f"{HARNESS}::{case}", "table": table,
             "seconds": _mirror_seconds(elapsed, 2)},
            _mirror_phase(elapsed, case, "call", "passed"),
            {"kind": "teardown_failure", "ts": _RECORDED_AT, "nodeid": f"{HARNESS}::{case}", **problem},
            _mirror_teardown(case, prefix, failures=1, built=[table], pending=[]),
            *_mirror_registered_at(2),
            _mirror_phase(elapsed, case, "teardown", "passed"),
            {"kind": "session_finish", "ts": _RECORDED_AT, "exitstatus": 1, "problems": {"收尾失败": 1}}]
    assert (typed(got), json_lines(results)) == (WorkerExit(1, _mirror_text(out), ""), rows)
    # 建表等了多久取真实的墙钟：从上面整份核过的结果文件（即 summarize.py 的输入）里取出，summarize.py 写出它按一位小数取整的
    # 最小值与最大值（只建了一张表，两者相同）
    built_in = round(next(row["seconds"] for row in json_lines(results).value if row["kind"] == "lazy_table_built"), 1)
    # summarize.py 把它放在第一行计数之后、失败用例之前
    summary = ("{('setup', 'passed'): 1, ('call', 'passed'): 1, ('teardown', 'passed'): 1}\n"
               "需要处理：收尾失败 1 条\n"
               f"  收尾失败 {case} {{'prefix': '{prefix}', 'step': 'delete_table', 'target': '{table}', "
               "'error': \"RuntimeError('INJECTED-TEARDOWN')\"}\n"
               "会话退出码 [1]\n"
               + _mirror_summary_harness(tmp_path, token)
               + "register_response_registeredAt {'without_registeredAt': '2'}\n"
               "describe_lineage_registeredAt {'with_registeredAt': '0', 'without_registeredAt': '0', 'without': '[]'}\n"
               "adaptations {('executionRoleArn',): 2}\n"
               f"tables built 1 seconds ({built_in}, {built_in})\n"
               "teardowns 1 with failures 1 skipped 0\n")
    assert typed(_summary_of(tmp_path / "results.jsonl")) == WorkerExit(0, _mirror_text(summary), "")


# ── 注入用例的会话：整份出口 ──────────────────────────────────────────────────────

# 下面几条（参与方线程残留、收尾被超时打断、预期失败的判定）在 `_injected_mirror` 的副本上执行装置，比 pytest 子会话的整份出口与
# 整份结果文件；参与方线程残留与收尾被超时打断的四条另比 summarize.py 对这个结果文件的整份出口。子会话的环境只继承 `worker_env`
# 的几项，宿主的 pytest 选项与着色设置不进入子会话的输出。除 --runxfail 那一条外令牌由用例给出，资源名前缀因此写得出字面量；
# 回溯与调用栈里副本中各文件的行号、副本里测试文件顶层 test_ 函数的个数按副本里的源码拼出。用例固定不了的几处按要素比：装置记下的
# 时刻与各阶段的耗时取真实的墙钟（耗时不超过用例量到的子会话的墙钟），pytest 报的未选中的用例数随原测试文件的用例与参数增减，回溯里
# 对象的内存地址每次执行都不同。

def _injected_session_exit(tmp_path, token: str | None, select: str, *args: str,
                           **extra_env: str) -> tuple[WorkerExit, float]:
    """在 `_injected_mirror` 的副本上以真实账户模式的代码路径执行一次装置，取回这个 pytest 子会话的整份出口与它用掉的墙钟秒数（结果
    文件里记下的每一项耗时都不超过它）：令牌为 token（None 时不给 GKP_TOKEN、由装置随机生成），-k 选 select，另加命令行参数 args 与
    环境变量 extra_env；结果文件写在 tmp_path 下的 results.jsonl。"""
    import time

    from _exits import worker_env

    root = _injected_mirror(tmp_path)
    env = worker_env(GKP_RESULTS=str(tmp_path / "results.jsonl"), GKP_REGION=REGION, GKP_FORCE_REAL_PATHS="1", GKP_TOKEN=token,
                     **extra_env)
    started = time.monotonic()
    got = process_exit([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", HARNESS, "--timeout=60", "-k", select,
                        *args], cwd=root, env=env, timeout=120)
    return got, time.monotonic() - started


def _line_number(text: str, anchor: str, line: str) -> int:
    """text 里去掉首尾的空白之后恰为 anchor 的那一行（须恰有一行）之后，第一个去掉首尾的空白之后恰为 line 的行的行号（从 1 数）。"""
    lines = [s.strip() for s in text.split("\n")]
    assert lines.count(anchor) == 1, anchor
    return lines.index(line, lines.index(anchor) + 1) + 1


def _injected_line(anchor: str, line: str) -> int:
    """副本里的测试文件（原测试文件接上 `_INJECTED`）中，`_INJECTED` 里 anchor 之后第一个 line 的行号。"""
    return (REPO / ORIGINAL).read_bytes().decode("utf-8").count("\n") + _line_number(_INJECTED, anchor, line)


def _original_test_functions() -> int:
    """副本里的测试文件顶层以 test_ 开头的函数与类的个数：同名的只算一次（注入的同名用例替换原用例）。"""
    import ast

    tree = ast.parse((REPO / ORIGINAL).read_bytes().decode("utf-8") + _INJECTED)
    return len({node.name for node in tree.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name.startswith("test_")})


# 期望的文字里按要素比的几处，各写成一个记号：pytest 报的会话耗时（不到一分钟时两位小数，否则另带时分秒）与未选中的用例数、回溯里
# 对象的内存地址、summarize.py 报的建表秒数（一位小数）
_INJECTED_TEXT_HOLES = {"⟨秒数⟩": r"\d+\.\d\d(?: \(\d+:\d\d:\d\d\))?", "⟨未选中数⟩": r"[1-9]\d*", "⟨地址⟩": r"0x[0-9a-f]+",
                        "⟨建表秒数⟩": r"\d+\.\d"}


def _injected_pattern(text: str, holes: dict[str, str] | None = None) -> str:
    """期望的一段文字的正则：`_INJECTED_TEXT_HOLES` 与 holes 里的记号处是各自的正则，其余部分按字面。"""
    import re

    marks = {**_INJECTED_TEXT_HOLES, **(holes or {})}
    pieces = re.split("(" + "|".join(map(re.escape, marks)) + ")", text)
    return "".join(marks[piece] if piece in marks else re.escape(piece) for piece in pieces)


def _injected_text(text: str, holes: dict[str, str] | None = None):
    """期望的一段文字：`_INJECTED_TEXT_HOLES` 与 holes 里的记号处按各自的正则比，其余部分逐字相等（整串匹配）。"""
    return matching_text(_injected_pattern(text, holes))


def _recorded_rows(results: Path):
    """装置写下的结果文件 results 的各行（`json_lines` 读出）。会话没有写下它时是空的、读它不抛出：用例随后比对会话的出口时失败，
    失败信息里看得到会话的标准错误。"""
    return json_lines(results.read_bytes().decode("utf-8") if results.exists() else "")


def _generated_token(rows) -> str:
    """不给 GKP_TOKEN 的会话里装置随机生成的令牌：`json_lines` 读出的结果文件里 harness 一行记下的那个（没有这一行时是空串，随后的
    整份比对因此失败）。"""
    return next((row["token"] for row in rows.value if row.get("kind") == "harness"), "")


def _injected_session_head(tmp_path, token: str, *, generated: bool = False) -> list[dict]:
    """`_injected_session_exit` 的会话在结果文件开头记下的两行：session_start（环境里的 GKP_ 变量：那里给出的三项与令牌 token）与
    harness。generated 时用例没有给令牌、token 是装置生成之后写回环境的那个：harness 一行的令牌按生成的形态比（三位小写字母或数字，
    再接一个小写字母）。"""
    root = tmp_path / "mirror"
    return [{"kind": "session_start", "ts": _RECORDED_AT, "rootdir": str(root), "inifile": "",
             "env": {"GKP_RESULTS": str(tmp_path / "results.jsonl"), "GKP_REGION": "eu-west-1", "GKP_FORCE_REAL_PATHS": "1",
                     "GKP_TOKEN": token}},
            {"kind": "harness", "ts": _RECORDED_AT, "mode": "moto", "force_real_paths": True,
             "token": matching_text(r"[a-z0-9]{3}[a-z]") if generated else token,
             "region": "eu-west-1", "settle": 0.0, "adapt": True, "exec_role": "auto", "obs_n": 40,
             "original_test_functions": _original_test_functions(),
             "original_loader": "AssertionRewritingHook", "original_file": str(root / ORIGINAL)}]


def _injected_phase_row(elapsed: float, nodeid: str, phase: str, outcome: str, **detail) -> dict:
    """装置记下的一个阶段的结果：elapsed 是这次 pytest 子会话用掉的墙钟秒数，耗时一项取真实的墙钟、按 `_mirror_seconds` 比；detail
    是另带的几项（失败信息、跳过的原因，或预期失败的原因与实际抛出的异常）。"""
    return {"kind": "test", "ts": _RECORDED_AT, "nodeid": nodeid, "phase": phase, "outcome": outcome,
            "duration": _mirror_seconds(elapsed, 3), **detail}


def _injected_seeded_rows(elapsed: float, nodeid: str, prefix: str) -> list[dict]:
    """用 aws 夹具、在 call 阶段调用 seed_backend 的用例在 call 阶段的结果之前记下的四行：前缀、setup 通过，与两个引擎的种子模板
    各补上执行角色的一行适配。elapsed 同 `_injected_phase_row`。"""
    return [{"kind": "prefix", "ts": _RECORDED_AT, "nodeid": nodeid, "prefix": prefix},
            _injected_phase_row(elapsed, nodeid, "setup", "passed"),
            *({"kind": "adaptation", "ts": _RECORDED_AT, "nodeid": nodeid, "family": f"{prefix}{engine}-worker",
               "arn": f"arn:aws:ecs:eu-west-1:123456789012:task-definition/{prefix}{engine}-worker:1",
               "changes": ["executionRoleArn"]} for engine in ("novaact", "midscene"))]


def _injected_registered_at_rows(registered: int) -> list[dict]:
    """装置在会话的收尾记下的两行观察：注册响应里不带 registeredAt 的次数（moto 的注册响应不带它），没有带血缘的 revision 被 describe 过。"""
    return [{"kind": "register_response_registeredAt", "ts": _RECORDED_AT, "without_registeredAt": registered},
            {"kind": "describe_lineage_registeredAt", "ts": _RECORDED_AT, "with_registeredAt": 0, "without_registeredAt": 0,
             "without": []}]


def _injected_summary_harness_line(tmp_path, token: str) -> str:
    """summarize.py 对 `_injected_session_exit` 的会话（用例给出令牌 token）列出的 harness 一行。"""
    return (f"harness {{'mode': 'moto', 'force_real_paths': 'True', 'token': '{token}', 'region': 'eu-west-1', 'settle': '0.0', "
            f"'adapt': 'True', 'exec_role': 'auto', 'obs_n': '40', 'original_test_functions': '{_original_test_functions()}', "
            f"'original_loader': 'AssertionRewritingHook', 'original_file': '{tmp_path / 'mirror' / ORIGINAL}'}}\n")


def _injected_summary_registered_at_lines(registered: int) -> str:
    """summarize.py 对 `_injected_registered_at_rows` 那两行观察列出的两行。"""
    return (f"register_response_registeredAt {{'without_registeredAt': '{registered}'}}\n"
            "describe_lineage_registeredAt {'with_registeredAt': '0', 'without_registeredAt': '0', 'without': '[]'}\n")


def _lingering_party_session(tmp_path, elapsed: float, token: str, name: str, thread: str) -> tuple:
    """参与方线程 thread 在注入用例 name 结束之后仍存活时，(`_injected_session_exit` 的整份出口, 结果文件的各行, summarize.py 的整份
    出口) 的期望：这条用例照常通过；装置在清理之前查到残留并锁存，跳过对账户的清理（残留的线程仍可能写入），以退出码 2 终止会话，
    -k 选中的后一条用例没有开始。elapsed 是子会话用掉的墙钟秒数（见 `_injected_phase_row`）。"""
    nodeid, prefix, results = f"tools/workers_real_aws/harness.py::{name}", f"gkp{token}001-", tmp_path / "results.jsonl"
    out = (".\n"
           "======================= 装置记下的问题（与用例的通过与否无关，会话因此以非零退出码结束） =======================\n"
           f'参与方线程残留 {nodeid}：{{"threads": ["{thread}"], "cleanup_skipped": true}}\n'
           "moto 模式下的资源随每条用例的模拟环境一起消失，不必清扫；这些问题说明装置或测试文件需要修正\n"
           f"结果文件：{results}\n"
           f"! _pytest.outcomes.Exit: 用例 {nodeid} 结束之后仍有参与方线程存活（{thread}），它们之后仍可能对账户发出调用，"
           "已终止执行、后续用例不再执行；该条用例对账户的清理已跳过、资源留在原处（残留的线程仍可能写入，清理与它竞争没有意义），"
           "moto 模式下不必清扫 !\n"
           "1 passed, ⟨未选中数⟩ deselected in ⟨秒数⟩s\n")
    rows = [*_injected_session_head(tmp_path, token), *_injected_seeded_rows(elapsed, nodeid, prefix),
            _injected_phase_row(elapsed, nodeid, "call", "passed"),
            {"kind": "lingering_party_threads", "ts": _RECORDED_AT, "nodeid": nodeid, "threads": [thread],
             "cleanup_skipped": True},
            {"kind": "teardown", "ts": _RECORDED_AT, "nodeid": nodeid, "prefix": prefix, "skipped": "lingering_party_threads",
             "failures": None, "table_built": [], "table_create_unconfirmed": [], "pending_never_built": [f"{prefix}runs"],
             "ddb_writes": 0},
            _injected_phase_row(elapsed, nodeid, "teardown", "passed"),
            *_injected_registered_at_rows(2),
            {"kind": "session_finish", "ts": _RECORDED_AT, "exitstatus": 2, "problems": {"参与方线程残留": 1}}]
    summary = ("{('setup', 'passed'): 1, ('call', 'passed'): 1, ('teardown', 'passed'): 1}\n"
               "需要处理：参与方线程残留 1 条\n"
               f"  参与方线程残留 {name} {{'threads': \"['{thread}']\", 'cleanup_skipped': 'True'}}\n"
               "会话退出码 [2]\n"
               + _injected_summary_harness_line(tmp_path, token)
               + _injected_summary_registered_at_lines(2)
               + "adaptations {('executionRoleArn',): 2}\n"
               "tables built 0 seconds None\n"
               "teardowns 1 with failures 0 skipped 1\n")
    return WorkerExit(2, _injected_text(out), ""), rows, WorkerExit(0, _injected_text(summary), "")


@pytest.mark.timeout(180)
def test_a_lingering_party_thread_stops_the_session_before_the_next_case(tmp_path):
    from _exits import typed

    results = tmp_path / "results.jsonl"
    got, elapsed = _injected_session_exit(tmp_path, "linger", "injected_lingering_party or injected_after_lingering")
    assert (typed(got), _recorded_rows(results), typed(_summary_of(results))) == (
        _lingering_party_session(tmp_path, elapsed, "linger", "test_injected_lingering_party", "INJECTED-STUCK"))


@pytest.mark.timeout(180)
def test_a_party_that_would_resume_during_cleanup_is_caught_before_the_cleanup(tmp_path):
    """残留的一方若在清理期间恢复执行、写入并结束，清理之后再查询会漏检；装置在清理之前查询并锁存，跳过清理：注入用例在清理开始时
    写下的标记文件不存在。"""
    from _exits import typed

    marks, results = tmp_path / "marks.txt", tmp_path / "results.jsonl"
    got, elapsed = _injected_session_exit(tmp_path, "resume",
                                          "injected_party_resumes_during_cleanup or injected_after_resuming",
                                          INJECTED_MARKS=str(marks))
    assert (typed(got), _recorded_rows(results), typed(_summary_of(results)), marks.exists()) == (
        *_lingering_party_session(tmp_path, elapsed, "resume", "test_injected_party_resumes_during_cleanup", "INJECTED-LATE-WRITER"),
        False)


@pytest.mark.timeout(180)
def test_a_teardown_interrupted_by_a_signal_timeout_is_recorded_as_a_problem(tmp_path):
    """收尾删表时被 signal 方式的超时打断：装置记下打断时正在执行的那一步（清理被中断），不记成一次完成的收尾（没有 teardown 一行），
    pytest 把它报成收尾错误。"""
    from _exits import typed

    results = tmp_path / "results.jsonl"
    got, elapsed = _injected_session_exit(tmp_path, "s1gnal", "injected_teardown_interrupted")
    nodeid = "tools/workers_real_aws/harness.py::test_injected_teardown_interrupted"
    line = _injected_line("def test_injected_teardown_interrupted(aws):", "time.sleep(30)")
    longrepr = ("_ = {'TableName': 'gkps1gnal001-runs'}\n"
                "\n"
                "    def slow(**_):\n"
                ">       time.sleep(30)\n"
                "E       Failed: Timeout (>3.0s) from pytest-timeout.\n"
                "\n"
                f"deploy_aws/tests/test_workers.py:{line}: Failed")
    out = (".E" + " " * 71 + "[100%]\n"
           "==================================== ERRORS ====================================\n"
           "___________ ERROR at teardown of test_injected_teardown_interrupted ____________\n"
           "\n"
           + longrepr + "\n"
           "======================= 装置记下的问题（与用例的通过与否无关，会话因此以非零退出码结束） =======================\n"
           f'清理被中断 {nodeid}：{{"prefix": "gkps1gnal001-", "step": "ddb gkps1gnal001-runs", '
           '"error": "Timeout (>3.0s) from pytest-timeout."}\n'
           "moto 模式下的资源随每条用例的模拟环境一起消失，不必清扫；这些问题说明装置或测试文件需要修正\n"
           f"结果文件：{results}\n"
           "=========================== short test summary info ============================\n"
           f"ERROR {nodeid}\n"
           "1 passed, ⟨未选中数⟩ deselected, 1 error, 1 装置问题 in ⟨秒数⟩s\n")
    rows = [*_injected_session_head(tmp_path, "s1gnal"), *_injected_seeded_rows(elapsed, nodeid, "gkps1gnal001-"),
            {"kind": "lazy_table_built", "ts": _RECORDED_AT, "nodeid": nodeid, "table": "gkps1gnal001-runs",
             "seconds": _mirror_seconds(elapsed, 2)},
            _injected_phase_row(elapsed, nodeid, "call", "passed"),
            {"kind": "teardown_interrupted", "ts": _RECORDED_AT, "nodeid": nodeid, "prefix": "gkps1gnal001-",
             "step": "ddb gkps1gnal001-runs", "error": "Timeout (>3.0s) from pytest-timeout."},
            *_injected_registered_at_rows(2),
            _injected_phase_row(elapsed, nodeid, "teardown", "failed", longrepr=_injected_text(longrepr)),
            {"kind": "session_finish", "ts": _RECORDED_AT, "exitstatus": 1, "problems": {"清理被中断": 1}}]
    summary = ("{('setup', 'passed'): 1, ('call', 'passed'): 1, ('teardown', 'failed'): 1}\n"
               "需要处理：清理被中断 1 条\n"
               "  清理被中断 test_injected_teardown_interrupted {'prefix': 'gkps1gnal001-', 'step': 'ddb gkps1gnal001-runs', "
               "'error': 'Timeout (>3.0s) from pytest-timeout.'}\n"
               "会话退出码 [1]\n"
               + _injected_summary_harness_line(tmp_path, "s1gnal")
               + _injected_summary_registered_at_lines(2)
               + "FAILED test_injected_teardown_interrupted [teardown]\n"
               "    _ = {'TableName': 'gkps1gnal001-runs'}\n"
               "    \n"
               "        def slow(**_):\n"
               "    >       time.sleep(30)\n"
               "    E       Failed: Timeout (>3.0s) from pytest-timeout.\n"
               "    \n"
               f"    deploy_aws/tests/test_workers.py:{line}: Failed\n"
               "adaptations {('executionRoleArn',): 2}\n"
               "tables built 1 seconds (⟨建表秒数⟩, ⟨建表秒数⟩)\n"
               "teardowns 0 with failures 0 skipped 0\n")
    assert (typed(got), _recorded_rows(results), typed(_summary_of(results))) == (
        WorkerExit(1, _injected_text(out), ""), rows, WorkerExit(0, _injected_text(summary), ""))


@pytest.mark.timeout(180)
def test_a_teardown_cut_short_by_a_thread_timeout_is_flagged_by_summarize(tmp_path):
    """thread 方式的超时直接终止进程：装置记不下问题，结果文件停在 call 阶段的结果（没有 teardown、teardown_interrupted 与
    session_finish 一行），summarize.py 从结果文件推出收尾没有完成、会话没有正常结束。"""
    import re

    from _exits import typed

    results, mirror = tmp_path / "results.jsonl", tmp_path / "mirror"
    got, elapsed = _injected_session_exit(tmp_path, "killed", "injected_teardown_killed")
    nodeid = "tools/workers_real_aws/harness.py::test_injected_teardown_killed"
    # 终止进程之前，pytest-timeout 把各线程的调用栈写到标准输出。副本之外的各帧是本机解释器、pytest 与 pluggy 的，路径与行号随安装与
    # 版本而变，线程号每次不同，用例固定不了，按要素比；副本里的各帧逐字比：装置收尾删 runs 表的那几步（函数名与源码行，行号按副本里
    # harness.py 的源码拼出），最后是注入用例里被超时打断的那一行
    harness = (REPO / HARNESS).read_bytes().decode("utf-8")
    steps = [("aws", "def aws(request, monkeypatch):", "_teardown(raw, prefix, lazy, nodeid)"),
             ("_teardown", "def _teardown(raw, prefix: str, lazy: LazyDdb, nodeid: str) -> None:",
              "failures = _purge_recorded(raw, prefix, nodeid, tables=tables)"),
             ("_purge_recorded",
              "def _purge_recorded(raw, prefix: str, nodeid: str, *, tables: list[str], wait_table: bool = False,",
              "_purge_prefix(raw, prefix, tables=tables, failures=failures, progress=progress, wait_table=wait_table)"),
             ("_purge_prefix", "def _purge_prefix(raw, prefix: str, *, tables: list[str], failures: list, progress: dict,",
              "fn()"),
             ("<lambda>", "def _purge_prefix(raw, prefix: str, *, tables: list[str], failures: list, progress: dict,",
              'steps += [(f"ddb {t}", lambda t=t: _delete_table(raw["dynamodb"], t, failures, real=REAL, wait=wait_table))'),
             ("_delete_table", "def _delete_table(ddb, table: str, failures: list, *, real: bool, wait: bool = False) -> None:",
              "ddb.delete_table(TableName=table)")]
    banner = "+" * 35 + " Timeout " + "+" * 36 + "\n"
    out = ("." + banner
           + "⟨线程⟩\n"
           "⟨副本之外的各帧⟩"
           + "".join(f'  File "{mirror / HARNESS}", line {_line_number(harness, anchor, line)}, in {function}\n    {line}\n'
                     for function, anchor, line in steps)
           + f'  File "{mirror / ORIGINAL}", line {_injected_line("def test_injected_teardown_killed(aws):", "time.sleep(30)")}, '
           "in slow\n"
           "    time.sleep(30)\n"
           + banner)
    stack = {"⟨线程⟩": r"~+ Stack of MainThread \(\d+\) ~+",
             "⟨副本之外的各帧⟩": rf'(?:  File "(?!{re.escape(str(mirror))}/)[^\n]+", line \d+, in [^\n]+\n(?:    [^\n]+\n)?)*'}
    rows = [*_injected_session_head(tmp_path, "killed"), *_injected_seeded_rows(elapsed, nodeid, "gkpkilled001-"),
            {"kind": "lazy_table_built", "ts": _RECORDED_AT, "nodeid": nodeid, "table": "gkpkilled001-runs",
             "seconds": _mirror_seconds(elapsed, 2)},
            _injected_phase_row(elapsed, nodeid, "call", "passed")]
    summary = ("{('setup', 'passed'): 1, ('call', 'passed'): 1}\n"
               "需要处理：收尾没有完成 1 条、会话没有正常结束 1 次\n"
               "  收尾没有完成 test_injected_teardown_killed {'prefix': 'gkpkilled001-'}\n"
               "  会话没有正常结束：结果文件里 session_finish 少于 session_start（例如 thread 方式的超时直接终止了进程），"
               "收尾与结果文件都可能不完整\n"
               "会话退出码 没有 session_finish 一行（会话没有正常结束）\n"
               + _injected_summary_harness_line(tmp_path, "killed")
               + "adaptations {('executionRoleArn',): 2}\n"
               "tables built 1 seconds (⟨建表秒数⟩, ⟨建表秒数⟩)\n"
               "teardowns 0 with failures 0 skipped 0\n")
    assert (typed(got), _recorded_rows(results), typed(_summary_of(results))) == (
        WorkerExit(1, _injected_text(out, stack), ""), rows, WorkerExit(0, _injected_text(summary), ""))


_EXPECTED_FAILURE_CASES = "test_repush_retires_the_replaced_revision_and_prints_digest_change or injected_same_error"


# 注入的同名用例 test_repush_retires_the_replaced_revision_and_prints_digest_change 的节点名；注入用例抛出时 pytest 的失败信息里列出的
# aws 夹具参数（四个句柄，带 `_INJECTED_TEXT_HOLES` 的记号）；同名用例在 call 阶段抛出时失败信息里列出的那段源码
_REPUSH_CASE = "tools/workers_real_aws/harness.py::test_repush_retires_the_replaced_revision_and_prints_digest_change"
_INJECTED_AWS_ARG = ("aws = Aws(ssm=<botocore.client.SSM object at ⟨地址⟩>, ecs=<harness.AdaptedEcs object at ⟨地址⟩>, "
                     "ecr=<botocore.client.ECR object at ⟨地址⟩>, ddb=<harness.LazyDdb object at ⟨地址⟩>)\n")
_REPUSH_CALL_SOURCE = (
    '    @pytest.mark.parametrize("_injected_stage, form, operation, code", [\n'
    '        ("call", "client", "PutImage", "InvalidParameterException"),\n'
    '        ("call", "client", "CreateRepository", "AccessDeniedException"),\n'
    '        ("call", "client", "PutImage", "AccessDeniedException"),\n'
    '        ("setup", "client", "PutImage", "InvalidParameterException"),\n'
    '        ("teardown", "client", "PutImage", "InvalidParameterException"),\n'
    '        ("call", "same-text", "PutImage", "InvalidParameterException"),\n'
    '        ("call", "as-cause", "PutImage", "InvalidParameterException"),\n'
    '    ], indirect=["_injected_stage"],\n'
    '       ids=["matching", "other-operation", "other-code", "in-setup", "in-teardown", "same-text", "as-cause"])\n'
    '    def test_repush_retires_the_replaced_revision_and_prints_digest_change(aws, _injected_stage, form, operation, code):\n'
    '        seed_backend(aws)\n'
    '        if _injected_stage == "call":\n'
    '>           raise _injected_error(form, operation, code)\n')
# 注入用例抛出的 PutImage 操作、InvalidParameterException 的 ClientError：类型与整句
_PUT_IMAGE_INVALID = ("botocore.exceptions.ClientError: An error occurred (InvalidParameterException) when calling the PutImage "
                      "operation: INJECTED-CLIENT-ERROR")


def _repush_call_failure(form: str, operation: str, code: str, error: str, kind: str) -> str:
    """注入的同名用例取参数 (form, operation, code)、在 call 阶段抛出 error（类型与整句）时 pytest 的失败信息，kind 是末行写的类型名。"""
    line = _injected_line("def test_repush_retires_the_replaced_revision_and_prints_digest_change(aws, _injected_stage, form, "
                          "operation, code):", "raise _injected_error(form, operation, code)")
    return (_INJECTED_AWS_ARG
            + f"_injected_stage = 'call', form = '{form}', operation = '{operation}'\n"
            f"code = '{code}'\n"
            "\n"
            + _REPUSH_CALL_SOURCE
            + f"E           {error}\n"
            "\n"
            f"deploy_aws/tests/test_workers.py:{line}: {kind}")


def _injected_teardown_row(nodeid: str, prefix: str, pending: list[str]) -> dict:
    """装置在一条用例的收尾完成之后记下的一行：没有失败的一步、没有建出表，pending 是记下了建表参数而没有建出的表。"""
    return {"kind": "teardown", "ts": _RECORDED_AT, "nodeid": nodeid, "prefix": prefix, "failures": 0, "table_built": [],
            "table_create_unconfirmed": [], "pending_never_built": pending, "ddb_writes": 0}


@pytest.mark.timeout(180)
def test_only_a_putimage_invalid_parameter_error_in_the_call_phase_is_an_expected_failure(tmp_path):
    """各组参数里只有 matching 改判为预期失败（结果文件里记下原因与实际抛出的异常）；别的操作、别的错误码、文字相同的别的异常、以它为
    起因的 AssertionError、setup 与 teardown 阶段的同一个错误、别的用例抛出的同一个错误都照常失败。"""
    from _exits import typed

    results = tmp_path / "results.jsonl"
    got, elapsed = _injected_session_exit(tmp_path, "xfail", _EXPECTED_FAILURE_CASES)
    raise_in_stage = 'raise _injected_client_error("PutImage", "InvalidParameterException")'
    in_setup_line = _injected_line("def _injected_stage(request):", raise_in_stage)
    in_teardown_line = _injected_line('if request.param == "teardown":', raise_in_stage)
    another_line = _injected_line("def test_injected_same_error_in_another_case(aws):", raise_in_stage)
    stage_source = ('    @pytest.fixture\n'
                    '    def _injected_stage(request):\n'
                    '        """在 setup 或 teardown 阶段抛出与预期失败相同操作、相同错误码的 ClientError；取 call 时什么也不做。"""\n'
                    '        if request.param == "setup":\n')
    failure = {
        "matching": _repush_call_failure("client", "PutImage", "InvalidParameterException", _PUT_IMAGE_INVALID, "ClientError"),
        "other-operation": _repush_call_failure(
            "client", "CreateRepository", "AccessDeniedException",
            "botocore.exceptions.ClientError: An error occurred (AccessDeniedException) when calling the CreateRepository "
            "operation: INJECTED-CLIENT-ERROR", "ClientError"),
        "other-code": _repush_call_failure(
            "client", "PutImage", "AccessDeniedException",
            "botocore.exceptions.ClientError: An error occurred (AccessDeniedException) when calling the PutImage operation: "
            "INJECTED-CLIENT-ERROR", "ClientError"),
        "in-setup": ("request = <SubRequest '_injected_stage' for <Function "
                     "test_repush_retires_the_replaced_revision_and_prints_digest_change[in-setup]>>\n"
                     "\n"
                     + stage_source
                     + '>           raise _injected_client_error("PutImage", "InvalidParameterException")\n'
                     f"E           {_PUT_IMAGE_INVALID}\n"
                     "\n"
                     f"deploy_aws/tests/test_workers.py:{in_setup_line}: ClientError"),
        "in-teardown": ("request = <SubRequest '_injected_stage' for <Function "
                        "test_repush_retires_the_replaced_revision_and_prints_digest_change[in-teardown]>>\n"
                        "\n"
                        + stage_source
                        + '            raise _injected_client_error("PutImage", "InvalidParameterException")\n'
                        "        yield request.param\n"
                        '        if request.param == "teardown":\n'
                        '>           raise _injected_client_error("PutImage", "InvalidParameterException")\n'
                        f"E           {_PUT_IMAGE_INVALID}\n"
                        "\n"
                        f"deploy_aws/tests/test_workers.py:{in_teardown_line}: ClientError"),
        "same-text": _repush_call_failure(
            "same-text", "PutImage", "InvalidParameterException",
            "RuntimeError: An error occurred (InvalidParameterException) when calling the PutImage operation: "
            "INJECTED-CLIENT-ERROR", "RuntimeError"),
        "as-cause": (f"{_PUT_IMAGE_INVALID}\n"
                     "\n"
                     "The above exception was the direct cause of the following exception:\n"
                     "\n"
                     + _repush_call_failure("as-cause", "PutImage", "InvalidParameterException",
                                            "AssertionError: INJECTED-WRAPPED", "AssertionError")),
        "another-case": (_INJECTED_AWS_ARG
                         + "\n"
                         "    def test_injected_same_error_in_another_case(aws):\n"
                         "        seed_backend(aws)\n"
                         '>       raise _injected_client_error("PutImage", "InvalidParameterException")\n'
                         f"E       {_PUT_IMAGE_INVALID}\n"
                         "\n"
                         f"deploy_aws/tests/test_workers.py:{another_line}: ClientError"),
    }
    another = "tools/workers_real_aws/harness.py::test_injected_same_error_in_another_case"
    call_failed = ("other-operation", "other-code", "same-text", "as-cause")
    out = ("xFFE.EFFF" + " " * 64 + "[100%]\n"
           "==================================== ERRORS ====================================\n"
           "_ ERROR at setup of test_repush_retires_the_replaced_revision_and_prints_digest_change[in-setup] _\n"
           "\n"
           + failure["in-setup"] + "\n"
           "_ ERROR at teardown of test_repush_retires_the_replaced_revision_and_prints_digest_change[in-teardown] _\n"
           "\n"
           + failure["in-teardown"] + "\n"
           "=================================== FAILURES ===================================\n"
           + "".join(f"_ test_repush_retires_the_replaced_revision_and_prints_digest_change[{case}] _\n\n{failure[case]}\n"
                     for case in ("other-operation", "other-code", "same-text"))
           # 带起因的失败信息从起因开始，标题之后不空行
           + "_ test_repush_retires_the_replaced_revision_and_prints_digest_change[as-cause] _\n"
           + failure["as-cause"] + "\n"
           "___________________ test_injected_same_error_in_another_case ___________________\n"
           "\n"
           + failure["another-case"] + "\n"
           f"结果文件：{results}\n"
           "=========================== short test summary info ============================\n"
           + "".join(f"FAILED {_REPUSH_CASE}[{case}]\n" for case in call_failed)
           + f"FAILED {another}\n"
           f"ERROR {_REPUSH_CASE}[in-setup]\n"
           f"ERROR {_REPUSH_CASE}[in-teardown]\n"
           "5 failed, 1 passed, ⟨未选中数⟩ deselected, 1 xfailed, 2 errors in ⟨秒数⟩s\n")

    def seeded(seq: int, nodeid: str, outcome: str, **detail) -> list[dict]:   # call 阶段的结果之外，各阶段与收尾都照常
        prefix = f"gkpxfail{seq:03d}-"
        return [*_injected_seeded_rows(elapsed, nodeid, prefix), _injected_phase_row(elapsed, nodeid, "call", outcome, **detail),
                _injected_teardown_row(nodeid, prefix, [f"{prefix}runs"]), _injected_phase_row(elapsed, nodeid, "teardown", "passed")]

    in_setup, in_teardown = f"{_REPUSH_CASE}[in-setup]", f"{_REPUSH_CASE}[in-teardown]"
    rows = [*_injected_session_head(tmp_path, "xfail"),
            *seeded(1, f"{_REPUSH_CASE}[matching]", "skipped",
                    xfail_reason="用例用 ecr.put_image 放一份没有 layer 的手写 manifest，真实 ECR 以 InvalidParameterException 拒绝；"
                                 "与清理和推送协议无关",
                    xfail_detail=_injected_text(failure["matching"])),
            *seeded(2, f"{_REPUSH_CASE}[other-operation]", "failed", longrepr=_injected_text(failure["other-operation"])),
            *seeded(3, f"{_REPUSH_CASE}[other-code]", "failed", longrepr=_injected_text(failure["other-code"])),
            {"kind": "prefix", "ts": _RECORDED_AT, "nodeid": in_setup, "prefix": "gkpxfail004-"},
            _injected_phase_row(elapsed, in_setup, "setup", "failed", longrepr=_injected_text(failure["in-setup"])),
            _injected_teardown_row(in_setup, "gkpxfail004-", []),
            _injected_phase_row(elapsed, in_setup, "teardown", "passed"),
            *_injected_seeded_rows(elapsed, in_teardown, "gkpxfail005-"),
            _injected_phase_row(elapsed, in_teardown, "call", "passed"),
            _injected_teardown_row(in_teardown, "gkpxfail005-", ["gkpxfail005-runs"]),
            _injected_phase_row(elapsed, in_teardown, "teardown", "failed", longrepr=_injected_text(failure["in-teardown"])),
            *seeded(6, f"{_REPUSH_CASE}[same-text]", "failed", longrepr=_injected_text(failure["same-text"])),
            *seeded(7, f"{_REPUSH_CASE}[as-cause]", "failed", longrepr=_injected_text(failure["as-cause"])),
            *_injected_seeded_rows(elapsed, another, "gkpxfail008-"),
            _injected_phase_row(elapsed, another, "call", "failed", longrepr=_injected_text(failure["another-case"])),
            _injected_teardown_row(another, "gkpxfail008-", ["gkpxfail008-runs"]),
            *_injected_registered_at_rows(14),
            _injected_phase_row(elapsed, another, "teardown", "passed"),
            {"kind": "session_finish", "ts": _RECORDED_AT, "exitstatus": 1, "problems": {}}]
    assert (typed(got), _recorded_rows(results)) == (WorkerExit(1, _injected_text(out), ""), rows)


@pytest.mark.timeout(180)
def test_runxfail_reports_the_expected_failure_as_a_failure(tmp_path):
    """给了 --runxfail 时装置不改判：那一种特定失败与 xfail 标记的用例一样照常报告失败，结果文件里没有预期失败的原因与详情。"""
    from _exits import typed

    results = tmp_path / "results.jsonl"
    # 照使用者的缺省用法不给令牌：装置随机生成令牌的那条路径由这一条守。令牌固定不了，按要素比：harness 一行里的令牌按生成的形态比，
    # session_start 记下的环境与各处的资源名前缀都由这个令牌拼出（各处须是同一个令牌）
    got, elapsed = _injected_session_exit(
        tmp_path, None, "test_repush_retires_the_replaced_revision_and_prints_digest_change and matching", "--runxfail")
    recorded = _recorded_rows(results)
    token = _generated_token(recorded)
    prefix = f"gkp{token}001-"
    nodeid = f"{_REPUSH_CASE}[matching]"
    failure = _repush_call_failure("client", "PutImage", "InvalidParameterException", _PUT_IMAGE_INVALID, "ClientError")
    out = ("F" + " " * 72 + "[100%]\n"
           "=================================== FAILURES ===================================\n"
           "_ test_repush_retires_the_replaced_revision_and_prints_digest_change[matching] _\n"
           "\n"
           + failure + "\n"
           f"结果文件：{results}\n"
           "=========================== short test summary info ============================\n"
           f"FAILED {nodeid}\n"
           "1 failed, ⟨未选中数⟩ deselected in ⟨秒数⟩s\n")
    rows = [*_injected_session_head(tmp_path, token, generated=True), *_injected_seeded_rows(elapsed, nodeid, prefix),
            _injected_phase_row(elapsed, nodeid, "call", "failed", longrepr=_injected_text(failure)),
            _injected_teardown_row(nodeid, prefix, [f"{prefix}runs"]),
            *_injected_registered_at_rows(2),
            _injected_phase_row(elapsed, nodeid, "teardown", "passed"),
            {"kind": "session_finish", "ts": _RECORDED_AT, "exitstatus": 1, "problems": {}}]
    assert (typed(got), recorded) == (WorkerExit(1, _injected_text(out), ""), rows)


# 下面几条对副本执行装置，整份比对三样出口：这次 pytest 会话的出口、结果文件，与 summarize.py 对结果文件的出口。子会话的标准输出是
# 管道，宽度取缺省的 80 列（子进程只继承 `worker_env` 的几项，不带 COLUMNS），进度行、分隔线与简短摘要照这个宽度写成字面量。不由用例的
# 输入决定、按要素比的有这几样：装置给结果文件的每一行记下写入时的墙钟（这里只核形态；记的是写入那一刻，由
# test_the_harness_starts_a_new_line_before_appending_to_a_half_written_file 逐行核对），各阶段的耗时与惰性建表的耗时（取真实的墙钟），
# 会话末行的用时与没有选中的用例数（随原测试文件增删用例而变），未给 GKP_TOKEN 时装置随机生成的令牌。


def _harness_exit_on_injected_mirror(tmp_path, select: str, *, drop_role_in_copy: bool = False,
                                     **extra_env: str) -> tuple[WorkerExit, object]:
    """对 `_injected_mirror` 在 tmp_path 下布置的副本执行一次装置（在 moto 上以真实账户模式的代码路径执行，只选中 select 的用例），
    返回这次 pytest 会话的整份出口，与结果文件里耗时一项的期望。结果文件写在 tmp_path 下的 results.jsonl，由用例另读；变异了被测代码的
    副本经 PYTHONPATH 让副本里的包先于仓库里的包被导入。子进程只继承 `worker_env` 的几项：宿主里改变 pytest 输出的环境变量
    （PY_COLORS、PYTEST_ADDOPTS 一类）不带进子会话。装置记下的耗时取真实的墙钟、用例固定不了，按要素比：不小于 0，也不超过用例
    自己量到的这个子进程从起到结束的墙钟。"""
    import time

    from _exits import worker_env

    root = _injected_mirror(tmp_path, drop_role_in_copy=drop_role_in_copy)
    env = worker_env(GKP_RESULTS=str(tmp_path / "results.jsonl"), GKP_REGION=REGION, GKP_FORCE_REAL_PATHS="1", **extra_env)
    if drop_role_in_copy:
        env["PYTHONPATH"] = os.pathsep.join(p for p in (str(root / "deploy_aws"), env.get("PYTHONPATH")) if p)
    started = time.monotonic()
    got = process_exit([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", HARNESS, "--timeout=60", "-k", select],
                       cwd=root, env=env, timeout=120)
    elapsed = time.monotonic() - started
    return got, matching(f"0 到 {elapsed:.3f} 之间的秒数", lambda s: type(s) in (int, float) and 0 <= s <= elapsed)


# 装置记下的问题一节的标题行（pytest 按 80 列的宽度在两侧补齐等号），与 moto 模式下这一节的说明行
_PROBLEMS_SECTION = "=" * 23 + " 装置记下的问题（与用例的通过与否无关，会话因此以非零退出码结束） " + "=" * 23 + "\n"
_MOTO_PROBLEMS_NOTE = "moto 模式下的资源随每条用例的模拟环境一起消失，不必清扫；这些问题说明装置或测试文件需要修正\n"
# pytest 会话末行里的用时：取真实的墙钟，满 60 秒时另带时分秒，按要素比
_SESSION_SECONDS = r" in \d+\.\d\ds(?: \(\d+:\d\d:\d\d\))?\n"


def _original_test_function_count() -> int:
    """副本里的原测试文件（仓库里的原测试文件末尾追加 `_INJECTED`）在模块顶层定义的、名字以 test_ 开头的函数个数，同名的重复定义
    算一个：装置载入副本之后记下的 original_test_functions。"""
    import ast

    tree = ast.parse((REPO / ORIGINAL).read_bytes().decode("utf-8") + _INJECTED)
    return len({node.name for node in tree.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_")})


def _injected_head_rows(tmp_path, token: str, *, token_given: bool) -> list[dict]:
    """对副本执行的装置在结果文件开头记下的两行（session_start 与 harness）。token_given 为假时令牌是装置随机生成的：session_start
    一行里它按形态比，token 是用例从那里取出、代入其余各处的值。"""
    mirror = tmp_path / "mirror"
    env = {"GKP_RESULTS": str(tmp_path / "results.jsonl"), "GKP_REGION": REGION, "GKP_FORCE_REAL_PATHS": "1",
           "GKP_TOKEN": token if token_given else _RANDOM_TOKEN}
    return [{"kind": "session_start", "ts": _RECORDED_AT, "env": env, "rootdir": str(mirror), "inifile": ""},
            {"kind": "harness", "ts": _RECORDED_AT, "mode": "moto", "force_real_paths": True, "token": token, "region": REGION,
             "settle": 0.0, "adapt": True, "exec_role": "auto", "obs_n": 40, "original_test_functions": _original_test_function_count(),
             "original_loader": "AssertionRewritingHook", "original_file": str(mirror / ORIGINAL)}]


def _case_phase_row(nodeid: str, phase: str, seconds, outcome: str = "passed", **extra) -> dict:
    """装置给一条用例的一个阶段记下的结果一行；seconds 是耗时一项的期望，extra 是失败时另带的失败信息。"""
    return {"kind": "test", "ts": _RECORDED_AT, "nodeid": nodeid, "phase": phase, "outcome": outcome,
            "duration": seconds, **extra}


def _injected_adaptation_rows(nodeid: str, prefix: str) -> list[dict]:
    """用例经 seed_backend 注册两个引擎的种子模板时，装置为它们补上执行角色而记下的两行。"""
    return [{"kind": "adaptation", "ts": _RECORDED_AT, "nodeid": nodeid, "family": f"{prefix}{engine}-worker",
             "arn": f"arn:aws:ecs:eu-west-1:123456789012:task-definition/{prefix}{engine}-worker:1",
             "changes": ["executionRoleArn"]} for engine in ("novaact", "midscene")]


def _case_teardown_row(nodeid: str, prefix: str, *, failures: int = 0, table_built=(), table_create_unconfirmed=(),
                           pending_never_built=()) -> dict:
    """装置收尾完成时记下的 teardown 一行，用于收尾之前装置没有记到写表请求的用例（ddb_writes 为 0）。"""
    return {"kind": "teardown", "ts": _RECORDED_AT, "nodeid": nodeid, "prefix": prefix, "failures": failures,
            "table_built": list(table_built), "table_create_unconfirmed": list(table_create_unconfirmed),
            "pending_never_built": list(pending_never_built), "ddb_writes": 0}


def _case_summary_harness_line(tmp_path, token: str) -> str:
    """summarize.py 对 `_injected_head_rows` 那一行 harness 输出的观察行：各值先转成字符串。"""
    return (f"harness {{'mode': 'moto', 'force_real_paths': 'True', 'token': '{token}', 'region': '{REGION}', "
            f"'settle': '0.0', 'adapt': 'True', 'exec_role': 'auto', 'obs_n': '40', "
            f"'original_test_functions': '{_original_test_function_count()}', "
            f"'original_loader': 'AssertionRewritingHook', 'original_file': '{tmp_path / 'mirror' / ORIGINAL}'}}\n")


@pytest.mark.timeout(180)
def test_a_production_copy_that_drops_the_template_role_fails_instead_of_being_repaired(tmp_path):
    import re

    from _exits import typed

    got, seconds = _harness_exit_on_injected_mirror(tmp_path, "test_push_worker_happy_path", drop_role_in_copy=True)
    results = tmp_path / "results.jsonl"
    rows = _recorded_rows(results)
    # 令牌是装置随机生成的：取出来代入其余各处的期望，取出的那一处在期望里按形态比（没有结果文件时为空串，会话的出口先比、先失败）
    token = rows.value[0]["env"]["GKP_TOKEN"] if rows.value else ""
    prefix, case = f"gkp{token}001-", f"{HARNESS}::test_push_worker_happy_path"
    novaact = f"arn:aws:ecs:eu-west-1:123456789012:task-definition/{prefix}novaact-worker"
    role = "arn:aws:iam::123456789012:role/gkp-moto-exec"
    refused = ("被测代码从种子模板复制 revision 的请求没有原样带着模板的字段（装置只适配种子模板、不替复制请求补字段）："
               f"{prefix}novaact-worker {{'executionRoleArn': {{'template': '{role}', 'request': None}}}}")
    # 两个失败阶段的失败信息是 pytest 的回溯。开头是出错的那一帧的参数（对象地址按要素比）、一个空行与那个函数的定义，逐字比：call
    # 阶段是原测试文件里的用例，teardown 阶段是装置的 aws 夹具。其后到失败点之前带着原测试文件与装置的源码、局部变量的值（含对象地址），
    # 不由用例的输入决定，每一行的内容都接受，但其中不许有别的失败点（以 E 开头的行）与链接的异常；失败点与其后的文件位置写全，只有
    # 行号按要素比（随那两个文件改动而变）。call 阶段的失败点是原测试文件核对请求序列时，第 7 个请求（从种子模板复制 revision 的那一次
    # 注册）与期望不同，请求的参数里带着原测试文件的种子模板，按要素比；teardown 阶段的失败点是装置拒绝漏带字段的复制请求
    source_lines = r"(?:(?!E |During handling of the above exception|The above exception was the direct cause).*\n)*"
    monkeypatch_arg = "monkeypatch = <_pytest.monkeypatch.MonkeyPatch object at ⟨地址⟩>\n"
    call_failure = (_injected_pattern(_INJECTED_AWS_ARG + monkeypatch_arg + "\n"
                                      "    def test_push_worker_happy_path(aws, monkeypatch):\n")
                    + source_lines
                    + re.escape("E       AssertionError: assert [AwsRequest(s...TAGS']}), ...] == [AwsRequest(s...TAGS']}), ...]\n"
                                "E         \n"
                                "E         At index 6 diff: AwsRequest(service='ecs', operation='RegisterTaskDefinition', params={")
                    + r".*\n"
                    + re.escape("E         \n"
                                "E         ...Full output truncated (2 lines hidden), use '-vv' to show\n"
                                "\n"
                                "deploy_aws/tests/test_workers.py:")
                    + r"\d+: AssertionError")
    teardown_failure = (_injected_pattern("request = <SubRequest 'aws' for <Function test_push_worker_happy_path>>\n"
                                          + monkeypatch_arg + "\n"
                                          "    @pytest.fixture\n"
                                          "    def aws(request, monkeypatch):\n")
                        + source_lines + r"E +AssertionError: " + re.escape(refused + "\n\ntools/workers_real_aws/harness.py:")
                        + r"\d+: AssertionError")
    problem = (f'复制请求与模板不符 {case}：{{"family": "{prefix}novaact-worker", "template": "{novaact}:1", '
               f'"fields": {{"executionRoleArn": {{"template": "{role}", "request": null}}}}}}\n')
    # 简短摘要里每条失败之后的说明截到 80 列
    assert typed(got) == WorkerExit(1, matching_text(
        re.escape("FE".ljust(73) + "[100%]\n"
                  + "=" * 36 + " ERRORS " + "=" * 36 + "\n"
                  + "_" * 15 + " ERROR at teardown of test_push_worker_happy_path " + "_" * 15 + "\n"
                  "\n")
        + teardown_failure
        + re.escape("\n"
                    + "=" * 35 + " FAILURES " + "=" * 35 + "\n"
                    + "_" * 25 + " test_push_worker_happy_path " + "_" * 26 + "\n"
                    "\n")
        + call_failure
        + re.escape("\n" + _PROBLEMS_SECTION + problem + _MOTO_PROBLEMS_NOTE + f"结果文件：{results}\n"
                    + "=" * 27 + " short test summary info " + "=" * 28 + "\n"
                    f"FAILED {case} - Asser...\n"
                    f"ERROR {case} - Assert...\n"
                    "1 failed, ")
        + r"\d+ deselected" + re.escape(", 1 error, 1 装置问题") + _SESSION_SECONDS), "")
    # 适配只出现在种子模板上（两个引擎各一个），复制请求没有被适配；漏带角色的复制请求复制的正是其中的模板
    assert rows == _injected_head_rows(tmp_path, token, token_given=False) + [
        {"kind": "prefix", "ts": _RECORDED_AT, "nodeid": case, "prefix": prefix},
        _case_phase_row(case, "setup", seconds),
        *_injected_adaptation_rows(case, prefix),
        {"kind": "copy_request_mismatch", "ts": _RECORDED_AT, "nodeid": case, "family": f"{prefix}novaact-worker",
         "template": f"{novaact}:1", "fields": {"executionRoleArn": {"template": role, "request": None}}},
        _case_phase_row(case, "call", seconds, "failed", longrepr=matching_text(call_failure)),
        _case_teardown_row(case, prefix, pending_never_built=[f"{prefix}runs"]),
        {"kind": "register_response_registeredAt", "ts": _RECORDED_AT, "without_registeredAt": 3},
        {"kind": "describe_lineage_registeredAt", "ts": _RECORDED_AT, "with_registeredAt": 0, "without_registeredAt": 1,
         "without": [f"{novaact}:2"]},
        _case_phase_row(case, "teardown", seconds, "failed", longrepr=matching_text(teardown_failure)),
        {"kind": "session_finish", "ts": _RECORDED_AT, "exitstatus": 1, "problems": {"复制请求与模板不符": 1}},
    ]

    def listed(longrepr: str) -> str:
        """summarize.py 列出一段失败信息的样子：只列末尾 12 行、每行缩进四格，更早的行只注明略去了几行。"""
        lines = longrepr.split("\n")
        return ((f"    （略去前 {len(lines) - 12} 行）\n" if len(lines) > 12 else "")
                + "".join(f"    {line}\n" for line in lines[-12:]))

    # summarize.py 读的是上面整份核对过的结果文件：两段失败信息按它读到的拼出
    call, teardown = rows.value[7]["longrepr"], rows.value[11]["longrepr"]
    assert _summary_of(results) == WorkerExit(0, (
        "{('setup', 'passed'): 1, ('call', 'failed'): 1, ('teardown', 'failed'): 1}\n"
        "需要处理：复制请求与模板不符 1 条\n"
        f"  复制请求与模板不符 test_push_worker_happy_path {{'family': '{prefix}novaact-worker', 'template': '{novaact}:1', "
        f"'fields': \"{{'executionRoleArn': {{'template': '{role}', 'request': None}}}}\"}}\n"
        "会话退出码 [1]\n"
        + _case_summary_harness_line(tmp_path, token)
        + "FAILED test_push_worker_happy_path [call]\n"
        + listed(call)
        + "register_response_registeredAt {'without_registeredAt': '3'}\n"
        "describe_lineage_registeredAt {'with_registeredAt': '0', 'without_registeredAt': '1', "
        f"'without': \"['{novaact}:2']\"}}\n"
        "FAILED test_push_worker_happy_path [teardown]\n"
        + listed(teardown)
        + "adaptations {('executionRoleArn',): 2}\n"
        "tables built 0 seconds None\n"
        "teardowns 1 with failures 0 skipped 0\n"), "")


@pytest.mark.timeout(180)
def test_residue_with_only_a_repository_or_only_inactive_revisions_is_found(tmp_path):
    import re

    from _exits import typed

    token = "injx"
    got, seconds = _harness_exit_on_injected_mirror(tmp_path, "test_injected_residue", GKP_TOKEN=token)
    results = tmp_path / "results.jsonl"
    rows = _recorded_rows(results)
    repo, inactive = f"{HARNESS}::test_injected_residue[repo]", f"{HARNESS}::test_injected_residue[inactive]"
    no_revisions = {"novaact": [], "midscene": []}
    inactive_arn = "arn:aws:ecs:eu-west-1:123456789012:task-definition/gkpinjx002-novaact-worker:1"

    def found(case: str, prefix: str, **residue) -> list[dict]:
        """用例开始前的残留检查找到 residue，用例与收尾照常完成：从 prefix 一行到 teardown 一行。"""
        return [{"kind": "prefix", "ts": _RECORDED_AT, "nodeid": case, "prefix": prefix},
                {"kind": "residue", "ts": _RECORDED_AT, "nodeid": case, "prefix": prefix, "revisions": no_revisions, "params": [],
                 "table": False, **residue},
                _case_phase_row(case, "setup", seconds), *_injected_adaptation_rows(case, prefix),
                _case_phase_row(case, "call", seconds),
                _case_teardown_row(case, prefix, pending_never_built=[f"{prefix}runs"])]

    # 残留是装置问题：用例都通过，会话的退出码仍为 1
    assert typed(got) == WorkerExit(1, matching_text(
        re.escape("..".ljust(73) + "[100%]\n"
                  + _PROBLEMS_SECTION
                  + f"同前缀残留 {repo}："
                  '{"prefix": "gkpinjx001-", "revisions": {"novaact": [], "midscene": []}, '
                  '"inactive_revisions": {"novaact": [], "midscene": []}, "params": [], '
                  '"repos": ["gkpinjx001-novaact-worker"], "table": false}\n'
                  f"同前缀残留 {inactive}："
                  '{"prefix": "gkpinjx002-", "revisions": {"novaact": [], "midscene": []}, '
                  f'"inactive_revisions": {{"novaact": ["{inactive_arn}"], "midscene": []}}, "params": [], '
                  '"repos": [], "table": false}\n'
                  + _MOTO_PROBLEMS_NOTE + f"结果文件：{results}\n"
                  "2 passed, ")
        + r"\d+ deselected" + re.escape(", 2 装置问题") + _SESSION_SECONDS), "")
    assert rows == _injected_head_rows(tmp_path, token, token_given=True) + [
        *found(repo, "gkpinjx001-", inactive_revisions=no_revisions, repos=["gkpinjx001-novaact-worker"]),
        _case_phase_row(repo, "teardown", seconds),
        *found(inactive, "gkpinjx002-", inactive_revisions={"novaact": [inactive_arn], "midscene": []}, repos=[]),
        {"kind": "register_response_registeredAt", "ts": _RECORDED_AT, "without_registeredAt": 4},
        {"kind": "describe_lineage_registeredAt", "ts": _RECORDED_AT, "with_registeredAt": 0, "without_registeredAt": 0,
         "without": []},
        _case_phase_row(inactive, "teardown", seconds),
        {"kind": "session_finish", "ts": _RECORDED_AT, "exitstatus": 1, "problems": {"同前缀残留": 2}},
    ]
    assert _summary_of(results) == WorkerExit(0, (
        "{('setup', 'passed'): 2, ('call', 'passed'): 2, ('teardown', 'passed'): 2}\n"
        "需要处理：同前缀残留 2 条\n"
        "  同前缀残留 test_injected_residue[repo] {'prefix': 'gkpinjx001-', 'revisions': \"{'novaact': [], 'midscene': []}\", "
        "'inactive_revisions': \"{'novaact': [], 'midscene': []}\", 'params': '[]', "
        "'repos': \"['gkpinjx001-novaact-worker']\", 'table': 'False'}\n"
        "  同前缀残留 test_injected_residue[inactive] {'prefix': 'gkpinjx002-', "
        "'revisions': \"{'novaact': [], 'midscene': []}\", "
        f"'inactive_revisions': \"{{'novaact': ['{inactive_arn}'], 'midscene': []}}\", 'params': '[]', 'repos': '[]', "
        "'table': 'False'}\n"
        "会话退出码 [1]\n"
        + _case_summary_harness_line(tmp_path, token)
        + "register_response_registeredAt {'without_registeredAt': '4'}\n"
        "describe_lineage_registeredAt {'with_registeredAt': '0', 'without_registeredAt': '0', 'without': '[]'}\n"
        "adaptations {('executionRoleArn',): 4}\n"
        "tables built 0 seconds None\n"
        "teardowns 2 with failures 0 skipped 0\n"), "")


@pytest.mark.timeout(180)
@pytest.mark.parametrize("path", ["lazy", "direct"])
def test_a_table_whose_create_response_was_lost_is_still_deleted_by_the_teardown(tmp_path, path):
    """建表请求已被服务端接受、客户端随后收到连接错误：装置没有收到建表的应答，收尾仍按前缀删掉这张表，不得是零失败、
    没有记录而表仍在。"""
    import re

    from _exits import typed

    marks = tmp_path / "marks.json"
    got, seconds = _harness_exit_on_injected_mirror(tmp_path, f"test_injected_create_table_response_lost and {path}",
                                                    INJECTED_MARKS=str(marks))
    results = tmp_path / "results.jsonl"
    rows = _recorded_rows(results)
    # 令牌是装置随机生成的：取出来代入其余各处的期望，取出的那一处在期望里按形态比（没有结果文件时为空串，会话的出口先比、先失败）
    token = rows.value[0]["env"]["GKP_TOKEN"] if rows.value else ""
    prefix, case = f"gkp{token}001-", f"{HARNESS}::test_injected_create_table_response_lost[{path}]"
    assert typed(got) == WorkerExit(0, matching_text(
        re.escape(".".ljust(73) + "[100%]\n" f"结果文件：{results}\n" "1 passed, ") + r"\d+ deselected" + _SESSION_SECONDS), "")
    assert rows == _injected_head_rows(tmp_path, token, token_given=False) + [
        {"kind": "prefix", "ts": _RECORDED_AT, "nodeid": case, "prefix": prefix},
        _case_phase_row(case, "setup", seconds),
        *_injected_adaptation_rows(case, prefix),
        _case_phase_row(case, "call", seconds),
        _case_teardown_row(case, prefix, table_create_unconfirmed=[f"{prefix}runs"] if path == "lazy" else []),
        {"kind": "register_response_registeredAt", "ts": _RECORDED_AT, "without_registeredAt": 2},
        {"kind": "describe_lineage_registeredAt", "ts": _RECORDED_AT, "with_registeredAt": 0, "without_registeredAt": 0,
         "without": []},
        _case_phase_row(case, "teardown", seconds),
        {"kind": "session_finish", "ts": _RECORDED_AT, "exitstatus": 0, "problems": {}},
    ]
    assert json_doc(marks.read_bytes().decode("utf-8"), end="") == [], "收尾之后表仍在"
    assert _summary_of(results) == WorkerExit(0, (
        "{('setup', 'passed'): 1, ('call', 'passed'): 1, ('teardown', 'passed'): 1}\n"
        "需要处理：无\n"
        "会话退出码 [0]\n"
        + _case_summary_harness_line(tmp_path, token)
        + "register_response_registeredAt {'without_registeredAt': '2'}\n"
        "describe_lineage_registeredAt {'with_registeredAt': '0', 'without_registeredAt': '0', 'without': '[]'}\n"
        "adaptations {('executionRoleArn',): 2}\n"
        "tables built 0 seconds None\n"
        "teardowns 1 with failures 0 skipped 0\n"), "")


@pytest.mark.timeout(180)
def test_the_teardown_leaves_a_table_outside_the_prefix_alone_and_reports_it(tmp_path):
    """收尾只删以本用例前缀开头的表：用例建了前缀之外的表时，收尾不删它，记一条收尾失败，会话以非零退出码结束。"""
    import re

    from _exits import typed

    marks = tmp_path / "marks.json"
    got, seconds = _harness_exit_on_injected_mirror(tmp_path, "test_injected_table_outside_the_prefix",
                                                    INJECTED_MARKS=str(marks))
    results = tmp_path / "results.jsonl"
    rows = _recorded_rows(results)
    # 令牌是装置随机生成的：取出来代入其余各处的期望，取出的那一处在期望里按形态比（没有结果文件时为空串，会话的出口先比、先失败）
    token = rows.value[0]["env"]["GKP_TOKEN"] if rows.value else ""
    prefix, case = f"gkp{token}001-", f"{HARNESS}::test_injected_table_outside_the_prefix"
    refused = "表名不以本用例的前缀开头，收尾没有删除它"
    assert typed(got) == WorkerExit(1, matching_text(
        re.escape(".".ljust(73) + "[100%]\n"
                  + _PROBLEMS_SECTION
                  + f'收尾失败 {case}：{{"prefix": "{prefix}", "step": "ddb gkpforeign-table", "target": "gkpforeign-table", '
                  f'"error": "{refused}"}}\n'
                  + _MOTO_PROBLEMS_NOTE + f"结果文件：{results}\n"
                  "1 passed, ")
        + r"\d+ deselected" + re.escape(", 1 装置问题") + _SESSION_SECONDS), "")
    assert rows == _injected_head_rows(tmp_path, token, token_given=False) + [
        {"kind": "prefix", "ts": _RECORDED_AT, "nodeid": case, "prefix": prefix},
        _case_phase_row(case, "setup", seconds),
        {"kind": "lazy_table_built", "ts": _RECORDED_AT, "nodeid": case, "table": "gkpforeign-table", "seconds": seconds},
        _case_phase_row(case, "call", seconds),
        {"kind": "teardown_failure", "ts": _RECORDED_AT, "nodeid": case, "prefix": prefix, "step": "ddb gkpforeign-table",
         "target": "gkpforeign-table", "error": refused},
        _case_teardown_row(case, prefix, failures=1, table_built=["gkpforeign-table"]),
        {"kind": "register_response_registeredAt", "ts": _RECORDED_AT},
        {"kind": "describe_lineage_registeredAt", "ts": _RECORDED_AT, "with_registeredAt": 0, "without_registeredAt": 0,
         "without": []},
        _case_phase_row(case, "teardown", seconds),
        {"kind": "session_finish", "ts": _RECORDED_AT, "exitstatus": 1, "problems": {"收尾失败": 1}},
    ]
    assert json_doc(marks.read_bytes().decode("utf-8"), end="") == ["gkpforeign-table"], "收尾不应删前缀之外的表"
    # summarize.py 读的是上面整份核对过的结果文件：建表耗时一项是它读到的那一次建表的耗时，按一位小数取整之后的最小值与最大值
    built = round(rows.value[4]["seconds"], 1)
    assert _summary_of(results) == WorkerExit(0, (
        "{('setup', 'passed'): 1, ('call', 'passed'): 1, ('teardown', 'passed'): 1}\n"
        "需要处理：收尾失败 1 条\n"
        f"  收尾失败 test_injected_table_outside_the_prefix {{'prefix': '{prefix}', 'step': 'ddb gkpforeign-table', "
        f"'target': 'gkpforeign-table', 'error': '{refused}'}}\n"
        "会话退出码 [1]\n"
        + _case_summary_harness_line(tmp_path, token)
        + "register_response_registeredAt {}\n"
        "describe_lineage_registeredAt {'with_registeredAt': '0', 'without_registeredAt': '0', 'without': '[]'}\n"
        "adaptations {}\n"
        f"tables built 1 seconds ({built}, {built})\n"
        "teardowns 1 with failures 1 skipped 0\n"), "")


# ── 残留检查遇到删除中的 runs 表：替身 client ─────────────────────────────────────

# moto 上删表即刻生效、构造不出 DELETING，这几条在子进程里按路径载入装置，直接调用它的残留检查。DynamoDB 是挂了 botocore
# Stubber 的真 client（等待用的是 botocore 真实的 table_not_exists 等待器，只把它的 sleep 换成记录秒数），ECS、SSM、ECR
# 是只回答残留检查与清理所需调用的替身。子进程不连 AWS：Stubber 在发出请求之前给出应答，没有预置的调用直接报错。
_RESIDUE_PROBE = r'''
import importlib.util, json, os, sys, types

import boto3
import botocore.waiter
from botocore.exceptions import ClientError
from botocore.stub import Stubber

scenario, harness_path, out_path = sys.argv[1:4]
spec = importlib.util.spec_from_file_location("gkp_harness_probe", harness_path)
h = importlib.util.module_from_spec(spec)
spec.loader.exec_module(h)

prefix, nodeid = "gkpprobe001-", "probe::case"
table = h.names.default_name(prefix, h.names.BASE_RUNS_TABLE)
repo = h.names.ecr_repo_name(prefix, "novaact")
sleeps = []
botocore.waiter.time = types.SimpleNamespace(sleep=sleeps.append)


class Ecs:
    def list_task_definitions(self, **kw):
        return {"taskDefinitionArns": []}


class Ssm:
    def get_parameters_by_path(self, **kw):
        return {"Parameters": []}


class Ecr:
    def __init__(self, repos):
        self.repos = set(repos)

    def describe_repositories(self, repositoryNames):
        if repositoryNames[0] in self.repos:
            return {"repositories": [{"repositoryName": repositoryNames[0]}]}
        raise ClientError({"Error": {"Code": "RepositoryNotFoundException", "Message": "probe"}}, "DescribeRepositories")

    def delete_repository(self, repositoryName, force):
        self.repos.discard(repositoryName)


ddb = boto3.client("dynamodb", region_name="eu-west-1")
stub = Stubber(ddb)


def described(status):
    stub.add_response("describe_table", {"Table": {"TableName": table, "TableStatus": status}}, {"TableName": table})


def gone():
    stub.add_client_error("describe_table", service_error_code="ResourceNotFoundException", http_status_code=400,
                          expected_params={"TableName": table})


repos = []
if scenario == "deleting_then_gone":        # 残留检查读到 DELETING，等待器再读两次 DELETING、第三次表已不在
    for _ in range(3):
        described("DELETING")
    gone()
elif scenario == "deleting_with_other":     # 同时有一个 ECR 仓库残留：residue 照记、表的那一项为 false
    described("DELETING")
    gone()
    stub.add_client_error("delete_table", service_error_code="ResourceNotFoundException", http_status_code=400,
                          expected_params={"TableName": table})
    repos = [repo]
elif scenario.startswith("status:"):        # DELETING 以外的状态（ACTIVE、CREATING 等）算残留：清掉时删表、等它消失
    described(scenario.split(":", 1)[1])
    stub.add_response("delete_table", {"TableDescription": {"TableName": table, "TableStatus": "DELETING"}},
                      {"TableName": table})
    gone()
elif scenario == "describe_denied":         # DescribeTable 报不是「表不存在」的错误：不吞掉
    stub.add_client_error("describe_table", service_error_code="AccessDeniedException", http_status_code=400,
                          expected_params={"TableName": table})
elif scenario == "denied_while_waiting":    # 读到 DELETING 之后，等待中 DescribeTable 报别的错误：照实报告，不说成没有删完
    described("DELETING")
    stub.add_client_error("describe_table", service_error_code="AccessDeniedException", http_status_code=400,
                          expected_params={"TableName": table})
elif scenario == "deleting_forever":        # 残留检查一次加等待器的全部 120 次都读到 DELETING
    for _ in range(1 + h._TABLE_GONE_WAIT["MaxAttempts"]):
        described("DELETING")
else:
    raise SystemExit(f"unknown scenario {scenario}")

with stub:
    h._precheck_residue({"dynamodb": ddb, "ecs": Ecs(), "ssm": Ssm(), "ecr": Ecr(repos)}, prefix, nodeid)
    try:
        stub.assert_no_pending_responses()
        pending = 0
    except AssertionError as exc:
        pending = str(exc)
json.dump({"table": table, "repo": repo, "sleeps": sleeps, "pending": pending,
           "problems": [p["kind"] for p in h._conftest().problems()]}, open(out_path, "w"))
'''


def _probe_residue(tmp_path, scenario: str) -> tuple[WorkerExit, str, str]:
    """在子进程里对 scenario 执行一次 `_RESIDUE_PROBE`：返回这个子进程的整份出口、它写下的 probe.json 的全文，与装置写下的结果文件的
    全文（没有写下时为空串）。"""
    script, out, results = tmp_path / "probe.py", tmp_path / "probe.json", tmp_path / "results.jsonl"
    script.write_text(_RESIDUE_PROBE, encoding="utf-8")
    env = _env(GKP_RESULTS=str(results), GKP_TOKEN="probe", AWS_ACCESS_KEY_ID="t", AWS_SECRET_ACCESS_KEY="t")
    got = process_exit([sys.executable, str(script), scenario, str(REPO / HARNESS), str(out)], cwd=tmp_path, env=env, timeout=120)
    return got, out.read_bytes().decode("utf-8"), results.read_bytes().decode("utf-8") if results.exists() else ""


# probe 里那个前缀下的 runs 表与 ECR 仓库的名字
_PROBE_TABLE, _PROBE_REPO = "gkpprobe001-runs", "gkpprobe001-novaact-worker"
# 装置给结果文件的每一行记下写入时的墙钟（毫秒），用例固定不了，按要素比
_RECORDED_AT = matching_text(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}\+00:00")


def _probe_doc(sleeps: list[int], problems: list[str]) -> dict:
    """probe.json 的整份内容：预置的应答都已用完（pending 为 0），等待器每次 sleep 的秒数与装置记下的问题种类。"""
    return {"table": _PROBE_TABLE, "repo": _PROBE_REPO, "sleeps": sleeps, "pending": 0, "problems": problems}


def _residue_row(*, repos: list[str], table: bool) -> dict:
    """残留检查记下的 residue 一行：这个探针里没有 revision 与参数残留。"""
    return {"kind": "residue", "ts": _RECORDED_AT, "nodeid": "probe::case", "prefix": "gkpprobe001-",
            "revisions": {"novaact": [], "midscene": []}, "inactive_revisions": {"novaact": [], "midscene": []}, "params": [],
            "repos": repos, "table": table}


def _residue_check_failure(error) -> dict:
    """残留检查失败时记下的收尾失败一行，error 是那一项的期望。"""
    return {"kind": "teardown_failure", "ts": _RECORDED_AT, "nodeid": "probe::case", "prefix": "gkpprobe001-",
            "step": "residue check", "target": None, "error": error}


@pytest.mark.timeout(180)
def test_a_runs_table_still_being_deleted_is_waited_for_and_is_not_residue(tmp_path):
    """共用令牌的上一条命令收尾时发起删表、不等删完：下一条命令看到同前缀的表处于 DELETING。这是正在完成的清理，
    残留检查等它消失（等待器真的读到了表消失）、记一行信息，不记 residue、不进问题清单。等了多久取真实的墙钟，按要素比。"""
    got, probe, results = _probe_residue(tmp_path, "deleting_then_gone")
    waited = {"kind": "waited_for_table_deletion", "ts": _RECORDED_AT, "nodeid": "probe::case", "prefix": "gkpprobe001-",
              "table": _PROBE_TABLE, "seconds": matching("不小于 0 的秒数", lambda s: type(s) in (int, float) and s >= 0)}
    assert (got, json_doc(probe, end=""), json_lines(results)) == (WorkerExit(0, "", ""), _probe_doc([2, 2], []), [waited])


@pytest.mark.timeout(180)
def test_a_runs_table_being_deleted_alongside_other_residue_is_not_counted(tmp_path):
    got, probe, results = _probe_residue(tmp_path, "deleting_with_other")
    waited = {"kind": "waited_for_table_deletion", "ts": _RECORDED_AT, "nodeid": "probe::case", "prefix": "gkpprobe001-",
              "table": _PROBE_TABLE, "seconds": matching("不小于 0 的秒数", lambda s: type(s) in (int, float) and s >= 0)}
    assert (got, json_doc(probe, end=""), json_lines(results)) == (
        WorkerExit(0, "", ""), _probe_doc([], ["residue"]), [waited, _residue_row(repos=[_PROBE_REPO], table=False)])


@pytest.mark.timeout(180)
@pytest.mark.parametrize("status", ["ACTIVE", "CREATING", "UPDATING", "ARCHIVING", "ARCHIVED",
                                    "INACCESSIBLE_ENCRYPTION_CREDENTIALS", "REPLICATION_NOT_AUTHORIZED"])
def test_a_runs_table_in_any_other_status_is_still_residue(tmp_path, status):
    """清掉时删了表、等到它消失。"""
    got, probe, results = _probe_residue(tmp_path, f"status:{status}")
    assert (got, json_doc(probe, end=""), json_lines(results)) == (
        WorkerExit(0, "", ""), _probe_doc([], ["residue"]), [_residue_row(repos=[], table=True)])


@pytest.mark.timeout(180)
def test_a_runs_table_that_never_finishes_deleting_fails_the_residue_check(tmp_path):
    """等满时限（每 2 秒查一次、至多 120 次）表仍为 DELETING：残留检查失败、记一条收尾失败（问题），不记 residue，也不记
    等待完成的那一行。说明里的秒数是真实墙钟上等了多久（sleep 换成了记录），按要素比。"""
    got, probe, results = _probe_residue(tmp_path, "deleting_forever")
    timed_out = matching_text(r"TimeoutError\('表 gkpprobe001-runs 处于 DELETING，\d+\.\d 秒内没有删完："
                              r"Waiter TableNotExists failed: Max attempts exceeded'\)")
    assert (got, json_doc(probe, end=""), json_lines(results)) == (
        WorkerExit(0, "", ""), _probe_doc([2] * 119, ["teardown_failure"]), [_residue_check_failure(timed_out)])


@pytest.mark.timeout(180)
@pytest.mark.parametrize("scenario, error", [
    ("describe_denied", "ClientError('An error occurred (AccessDeniedException) when calling the DescribeTable operation: ')"),
    ("denied_while_waiting", "WaiterError('Waiter TableNotExists failed: An error occurred (AccessDeniedException): ')"),
], ids=["describe_denied", "denied_while_waiting"])
def test_other_describe_table_errors_fail_the_residue_check(tmp_path, scenario, error):
    """DescribeTable 报不是「表不存在」的错误（残留检查的第一次读取，或等删除中的表消失期间）：残留检查失败、记一条
    收尾失败，错误码如实保留，不按没有残留处理，也不说成等待超时。"""
    got, probe, results = _probe_residue(tmp_path, scenario)
    assert (got, json_doc(probe, end=""), json_lines(results)) == (
        WorkerExit(0, "", ""), _probe_doc([], ["teardown_failure"]), [_residue_check_failure(error)])


def _load_module(rel: str):
    spec = importlib.util.spec_from_file_location(f"_gkp_{Path(rel).stem}", REPO / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_summarize_names_the_same_problem_kinds_as_the_harness():
    """summarize.py 只读结果文件、不导入装置，问题种类另写了一份：两份须相同，否则新加的一类不会出现在「需要处理」里。"""
    kinds = _load_module(SUMMARIZE).PROBLEM_KINDS
    assert kinds == _load_module("tools/workers_real_aws/conftest.py").PROBLEM_KINDS
    assert "waited_for_table_deletion" not in kinds   # 等删除中的表消失是信息记录，不是问题


# ── summarize.py 的推断：直接构造结果文件 ─────────────────────────────────────────

_CASE = "tools/workers_real_aws/harness.py::test_push_worker_happy_path"
_OTHER_CASE = "tools/workers_real_aws/harness.py::test_cleanup_deletes_after_quiet_period_when_unreferenced"


def _session(token: str, *, real: bool, finished: bool = True, torn_down: bool = True, prefix_seq: int = 1,
             case: str = _CASE) -> list[dict]:
    """一次会话写进结果文件的记录（只含 summarize.py 推断要用的几种）：真实账户模式的代码路径下，收尾完成时有 teardown 一行。"""
    prefix = f"gkp{token}{prefix_seq:03d}-"
    rows = [{"kind": "session_start", "env": {"GKP_TOKEN": token}},
            {"kind": "harness", "mode": "real" if real else "moto", "force_real_paths": False},
            {"kind": "prefix", "nodeid": case, "prefix": prefix}]
    rows += [{"kind": "test", "nodeid": case, "phase": phase, "outcome": "passed"} for phase in ("setup", "call")]
    if real and torn_down:
        rows.append({"kind": "teardown", "nodeid": case, "prefix": prefix, "failures": 0})
    if finished:
        rows.append({"kind": "test", "nodeid": case, "phase": "teardown", "outcome": "passed"})
        rows.append({"kind": "session_finish", "exitstatus": 0, "problems": {}})
    return rows


def _write_results(tmp_path, rows: list[dict], tail: bytes = b"") -> Path:
    path = tmp_path / "results.jsonl"
    path.write_bytes("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows).encode("utf-8") + tail)
    return path


def _summary_of(path: Path) -> WorkerExit:
    """仓库里的 summarize.py 对结果文件 path 的整份出口：照使用者的用法，以真实子进程执行这个脚本（它的输出写到函数参数的缺省值里
    导入时取到的标准输出上，在测试进程里调用它的 main 取不到）。"""
    return process_exit([sys.executable, str(REPO / SUMMARIZE), str(path)], cwd=REPO, timeout=60)


def _summary_footer(modes: list[str], teardowns: int) -> str:
    """summarize.py 对 `_session` 写出的结果文件输出的末尾几行：每次会话的 harness 一行（按会话的先后，mode 是 moto 或 real），没有适配、
    没有建表，完成的收尾的条数。这几行与第一行的计数一样按 Python 的 repr 输出：观察行里的各值先转成字符串（布尔值因此写成 'False'），
    没有建表时写 None。"""
    return ("".join(f"harness {{'mode': '{mode}', 'force_real_paths': 'False'}}\n" for mode in modes)
            + f"adaptations {{}}\ntables built 0 seconds None\nteardowns {teardowns} with failures 0 skipped 0\n")


def _broken_line(number: int) -> str:
    """summarize.py 拒绝第 number 行这一坏行时的整个标准错误。"""
    return (f"结果文件第 {number} 行不是完整的 JSON 对象（剩下的部分不是一个没有写完的 JSON 对象，或它后面接着的不是下一次会话的 "
            "session_start）；进程被终止时没有写完的只可能是一个 JSON 对象的开头，且它要么在文件末尾，要么后面紧接着下一次会话的 "
            "session_start，这一行不属于这两种情形\n")


# 第 1 个会话被终止、没有完成收尾（令牌 olda），第 2 个会话正常结束时 summarize.py 列出的两项
_OLD_SESSION_UNFINISHED = ("  收尾没有完成 第 1 个会话 test_push_worker_happy_path {'prefix': 'gkpolda001-'}\n"
                           "  会话没有正常结束 第 1 个会话（令牌 olda）：没有 session_finish 一行（例如 thread 方式的超时直接终止了进程），"
                           "收尾与结果文件都可能不完整\n")
# 结果文件第 n 行里有上一次会话没有写完的对象、其后紧接着下一次会话的 session_start 时 summarize.py 列出的那一项
_HALF_LINE_IN_THE_MIDDLE = ("  结果文件中途有一行没有完整写入：第 {} 行里有上一次会话没有写完的一个对象（进程在写它时被终止），"
                            "其后紧接着下一次会话的 session_start；没有写完的部分略去，其余照常汇总\n")


def test_summarize_judges_each_session_by_its_own_mode(tmp_path):
    """纯 moto 会话不记 teardown 行；与一次执行了别的用例的真实账户会话写进同一个文件时，它的用例不算「收尾没有完成」。"""
    path = _write_results(tmp_path, _session("motoa", real=False, case=_OTHER_CASE) + _session("reala", real=True))
    assert _summary_of(path) == WorkerExit(0, (
        "{('setup', 'passed'): 2, ('call', 'passed'): 2, ('teardown', 'passed'): 2}\n"
        "需要处理：无\n"
        "会话退出码 第 1 个会话 0，第 2 个会话 0\n"
        + _summary_footer(["moto", "real"], 1)), "")


def test_summarize_does_not_let_a_later_session_hide_an_unfinished_teardown(tmp_path):
    """较早的会话没有完成收尾（进程被终止），后来的会话完成了同名用例：前者仍要列出，带上第几个会话与它的前缀。"""
    path = _write_results(tmp_path, _session("olda", real=True, finished=False, torn_down=False)
                          + _session("newa", real=True))
    assert _summary_of(path) == WorkerExit(0, (
        "{('setup', 'passed'): 2, ('call', 'passed'): 2, ('teardown', 'passed'): 1}\n"
        "需要处理：收尾没有完成 1 条、会话没有正常结束 1 次\n"
        + _OLD_SESSION_UNFINISHED
        + "会话退出码 第 1 个会话 没有 session_finish 一行，第 2 个会话 0\n"
        + _summary_footer(["real", "real"], 1)), "")


def test_summarize_matches_a_teardown_to_its_case_by_prefix_within_a_session(tmp_path):
    """同一次会话里同名用例执行了两次（两个前缀），只有一次完成了收尾：另一次照样列出。"""
    first = _session("sama", real=True, finished=False, torn_down=False)
    second = [r for r in _session("sama", real=True, prefix_seq=2) if r["kind"] != "session_start"]
    assert _summary_of(_write_results(tmp_path, first + second)) == WorkerExit(0, (
        "{('setup', 'passed'): 2, ('call', 'passed'): 2, ('teardown', 'passed'): 1}\n"
        "需要处理：收尾没有完成 1 条\n"
        "  收尾没有完成 test_push_worker_happy_path {'prefix': 'gkpsama001-'}\n"
        "会话退出码 [0]\n"
        + _summary_footer(["real", "real"], 1)), "")


@pytest.mark.parametrize("real, torn_down, finished, counts, expected, footer", [
    (False, False, True, "{('setup', 'passed'): 1, ('call', 'passed'): 1, ('teardown', 'passed'): 1}",
     ["需要处理：无", "会话退出码 [0]"], (["moto"], 0)),
    (True, True, True, "{('setup', 'passed'): 1, ('call', 'passed'): 1, ('teardown', 'passed'): 1}",
     ["需要处理：无", "会话退出码 [0]"], (["real"], 1)),
    (True, False, False, "{('setup', 'passed'): 1, ('call', 'passed'): 1}",
     ["需要处理：收尾没有完成 1 条、会话没有正常结束 1 次",
      "  收尾没有完成 test_push_worker_happy_path {'prefix': 'gkpsoloa001-'}",
      "  会话没有正常结束：结果文件里 session_finish 少于 session_start（例如 thread 方式的超时直接"
      "终止了进程），收尾与结果文件都可能不完整",
      "会话退出码 没有 session_finish 一行（会话没有正常结束）"], (["real"], 0)),
], ids=["moto", "real", "real-killed"])
def test_summarize_output_for_a_single_session_is_unchanged(tmp_path, real, torn_down, finished, counts, expected, footer):
    """只有一次会话时不标会话序号，输出与按整个文件判断时相同。"""
    rows = _session("soloa", real=real, torn_down=torn_down, finished=finished)
    assert _summary_of(_write_results(tmp_path, rows)) == WorkerExit(
        0, "".join(f"{line}\n" for line in [counts, *expected]) + _summary_footer(*footer), "")


@pytest.mark.parametrize("tail", [b'{"kind": "test", "nodeid": "tools/wor', '{"kind": "step", "note": "中'.encode("utf-8")[:-1]],
                         ids=["half-json", "half-multibyte-char"])
def test_summarize_reports_a_truncated_last_line_and_uses_the_complete_rows(tmp_path, tail):
    """进程被硬终止时最后一行可能只写了一半（可能截在多字节字符中间）：明确报告，并用之前的完整记录汇总。"""
    rows = _session("cuta", real=True, finished=False, torn_down=False)
    assert _summary_of(_write_results(tmp_path, rows, tail)) == WorkerExit(0, (
        "{('setup', 'passed'): 1, ('call', 'passed'): 1}\n"
        "需要处理：收尾没有完成 1 条、会话没有正常结束 1 次、结果文件最后一行没有完整写入\n"
        "  收尾没有完成 test_push_worker_happy_path {'prefix': 'gkpcuta001-'}\n"
        "  会话没有正常结束：结果文件里 session_finish 少于 session_start（例如 thread 方式的超时直接终止了进程），收尾与结果文件都可能不完整\n"
        f"  结果文件最后一行没有完整写入：第 {len(rows) + 1} 行末尾的一个对象只写了一部分（进程在写它时被终止），会话没有正常结束；"
        "以下按它之前的完整记录汇总\n"
        "会话退出码 没有 session_finish 一行（会话没有正常结束）\n"
        + _summary_footer(["real"], 0)), "")


@pytest.mark.parametrize("finished", [True, False], ids=["next-session-finished", "next-session-killed-too"])
def test_summarize_reads_a_session_start_appended_to_a_half_written_line(tmp_path, finished):
    """被终止的会话最后一行只写了一半、没有换行，同一路径下一次会话的 session_start 接在同一行：略去没有写完的部分，
    session_start 照常读入，两次会话各自判断；下一次会话也只写了 session_start 就被终止时，这一行同时是文件的最后一行。"""
    old = _session("olda", real=True, finished=False, torn_down=False)
    new = _session("newa", real=True) if finished else _session("newa", real=True)[:1]
    lines = [json.dumps(r, ensure_ascii=False) for r in old + new]
    lines[len(old)] = '{"kind": "test", "nodeid": "tools/wor' + lines[len(old)]
    path = tmp_path / "results.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if finished:
        out = ("{('setup', 'passed'): 2, ('call', 'passed'): 2, ('teardown', 'passed'): 1}\n"
               "需要处理：收尾没有完成 1 条、会话没有正常结束 1 次、结果文件中途有 1 行没有完整写入\n"
               + _OLD_SESSION_UNFINISHED + _HALF_LINE_IN_THE_MIDDLE.format(len(old) + 1)
               + "会话退出码 第 1 个会话 没有 session_finish 一行，第 2 个会话 0\n"
               + _summary_footer(["real", "real"], 1))
    else:
        out = ("{('setup', 'passed'): 1, ('call', 'passed'): 1}\n"
               "需要处理：收尾没有完成 1 条、会话没有正常结束 2 次、结果文件中途有 1 行没有完整写入\n"
               + _OLD_SESSION_UNFINISHED
               + "  会话没有正常结束 第 2 个会话（令牌 newa）：没有 session_finish 一行（例如 thread 方式的超时直接终止了进程），"
               "收尾与结果文件都可能不完整\n"
               + _HALF_LINE_IN_THE_MIDDLE.format(len(old) + 1)
               + "会话退出码 第 1 个会话 没有 session_finish 一行，第 2 个会话 没有 session_finish 一行\n"
               + _summary_footer(["real"], 0))
    assert _summary_of(path) == WorkerExit(0, out, "")


@pytest.mark.parametrize("broken", ['{"kind": "pre', '{"kind": "pre{"kind": "session_start", "env": {'],
                         ids=["half-line", "half-start"])
def test_summarize_refuses_a_broken_line_in_the_middle_and_names_it(tmp_path, broken):
    """中间的坏行不是被终止的会话留下的形态（接在后面的 session_start 也不完整时同样不是）：报错并指出行号。"""
    rows = _session("bada", real=True)
    path = tmp_path / "results.jsonl"
    lines = [json.dumps(r, ensure_ascii=False) for r in rows]
    lines.insert(2, broken)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert _summary_of(path) == WorkerExit(1, "", _broken_line(3))


@pytest.mark.parametrize("filler", [" \t\r", "\x0b", "\x0c", " \x0c ", "\u00a0"],
                         ids=["json-whitespace", "vertical-tab", "form-feed", "form-feed-in-spaces", "no-break-space"])
def test_summarize_skips_only_lines_of_json_whitespace(tmp_path, filler):
    """只含 JSON 允许的空白（空格、制表符、回车、换行）的行是空行、略去；只含其它空白字符（垂直制表符、换页符、不间断空格）的行是坏行，
    报错并指出行号。"""
    rows = _session("blka", real=True)
    path = tmp_path / "results.jsonl"
    lines = [json.dumps(r, ensure_ascii=False) for r in rows]
    lines.insert(2, filler)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if filler.strip(" \t\r\n"):
        expected = WorkerExit(1, "", _broken_line(3))
    else:
        expected = WorkerExit(0, ("{('setup', 'passed'): 1, ('call', 'passed'): 1, ('teardown', 'passed'): 1}\n"
                                  "需要处理：无\n"
                                  "会话退出码 [0]\n"
                                  + _summary_footer(["real"], 1)), "")
    assert _summary_of(path) == expected


def test_summarize_keeps_complete_objects_that_lost_their_newline(tmp_path):
    """上一次会话最后的 session_finish 是完整的、只是缺了换行，下一次会话的 session_start 接在同一行：两个对象都读入，
    上一次会话照常算作正常结束，不报没有写完的行。"""
    old, new = _session("olda", real=True), _session("newa", real=True)
    lines = [json.dumps(r, ensure_ascii=False) for r in old + new]
    lines[len(old) - 1:len(old) + 1] = [lines[len(old) - 1] + lines[len(old)]]
    path = tmp_path / "results.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert _summary_of(path) == WorkerExit(0, (
        "{('setup', 'passed'): 2, ('call', 'passed'): 2, ('teardown', 'passed'): 2}\n"
        "需要处理：无\n"
        "会话退出码 第 1 个会话 0，第 2 个会话 0\n"
        + _summary_footer(["real", "real"], 2)), "")


def test_summarize_keeps_complete_objects_before_a_half_written_one(tmp_path):
    """一行里没有写完的对象前面连着缺换行的完整对象（这里是上一次会话的 teardown 与 session_finish）：完整的照常读入，
    只略去没有写完的部分。"""
    old, new = _session("olda", real=True), _session("newa", real=True)
    lines = [json.dumps(r, ensure_ascii=False) for r in old + new]
    at = len(old) - 3   # 从这一行起的四行连成一行
    lines[at:len(old) + 1] = [lines[at] + lines[len(old) - 2] + lines[len(old) - 1] + '{"kind": "test", "nodeid": "tools/wor'
                              + lines[len(old)]]
    path = tmp_path / "results.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert _summary_of(path) == WorkerExit(0, (
        "{('setup', 'passed'): 2, ('call', 'passed'): 2, ('teardown', 'passed'): 2}\n"
        "需要处理：结果文件中途有 1 行没有完整写入\n"
        + _HALF_LINE_IN_THE_MIDDLE.format(at + 1)
        + "会话退出码 第 1 个会话 0，第 2 个会话 0\n"
        + _summary_footer(["real", "real"], 2)), "")


def test_summarize_refuses_a_half_line_that_could_never_become_json(tmp_path):
    """接在 session_start 前面的部分不可能靠继续写入变成合法的 JSON（这里是未加引号的 INVALID）：不是被终止的会话留下的
    形态，报错并指出行号。"""
    rows = _session("olda", real=True, finished=False, torn_down=False) + _session("newa", real=True)
    lines = [json.dumps(r, ensure_ascii=False) for r in rows]
    at = len(_session("olda", real=True, finished=False, torn_down=False))
    lines[at] = '{"kind": INVALID, ' + lines[at]
    path = tmp_path / "results.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert _summary_of(path) == WorkerExit(1, "", _broken_line(at + 1))


def test_the_harness_starts_a_new_line_before_appending_to_a_half_written_file(tmp_path, monkeypatch):
    """结果文件末字节不是换行（上一次会话写到一半被终止）：装置追加之前先补一个换行，新会话的 session_start 在新的一行上；
    summarize.py 照样读出这个形态。末字节已是换行时不多补。"""
    import re
    import time
    from datetime import datetime, timezone

    old = _session("olda", real=True, finished=False, torn_down=False)
    half = b'{"kind": "test", "nodeid": "tools/wor'
    path = _write_results(tmp_path, old, half)
    before = path.read_bytes()
    monkeypatch.setenv("GKP_RESULTS", str(path))

    def between(start: datetime, end: datetime):
        """start 与 end 之间写下的时刻：UTC、截到毫秒的 ISO 写法。"""
        floor = start.replace(microsecond=start.microsecond // 1000 * 1000)
        return matching(f"{floor.isoformat(timespec='milliseconds')} 到 {end.isoformat()} 之间、截到毫秒的 UTC 时刻",
                        lambda ts: re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}\+00:00", ts)
                        and floor <= datetime.fromisoformat(ts) <= end)

    conftest = _load_module("tools/workers_real_aws/conftest.py")
    # 装置给每一行记下写入那一刻的墙钟，用例固定不了，按要素比：落在这一次写入前后各取的一刻之间。每次写入之前先等 2 毫秒，逐行的
    # 时刻因此分得开，记成同一个时刻（例如载入时取一次）照得出
    written_at = []
    for row in _session("newa", real=True):
        time.sleep(0.002)
        start = datetime.now(timezone.utc)
        conftest.record(row.pop("kind"), **row)
        written_at.append(between(start, datetime.now(timezone.utc)))
    # 已有的部分原样留着、只多补一个换行；其后是逐行的新记录，没有多出的空行
    head, kept, appended = path.read_bytes().partition(before + b"\n")
    assert (head, kept, json_lines(appended.decode("utf-8"))) == (
        b"", before + b"\n", [{**row, "ts": at} for row, at in zip(_session("newa", real=True), written_at)])
    assert _summary_of(path) == WorkerExit(0, (
        "{('setup', 'passed'): 2, ('call', 'passed'): 2, ('teardown', 'passed'): 1}\n"
        "需要处理：收尾没有完成 1 条、会话没有正常结束 1 次、结果文件中途有 1 行没有完整写入\n"
        + _OLD_SESSION_UNFINISHED + _HALF_LINE_IN_THE_MIDDLE.format(len(old) + 1)
        + "会话退出码 第 1 个会话 没有 session_finish 一行，第 2 个会话 0\n"
        + _summary_footer(["real", "real"], 1)), "")


# 判断「是不是一个 JSON 对象没有写完的开头」用的合法记录：各种值的形态（嵌套、空容器、转义、多字节字符、各种数字与字面量，
# 含 json 模块写出的 NaN 与 Infinity）
_SAMPLE_RECORDS = [
    {"kind": "test", "nodeid": "tools/workers_real_aws/harness.py::test_x[a-1]", "phase": "call", "outcome": "failed",
     "duration": 0.125, "longrepr": "E   assert 'a' == \"b\"\n\tline\\two \u0001 中文 ✓", "xfail": None, "ok": True,
     "bad": False},
    {"kind": "residue", "revisions": {"novaact": [], "act": ["arn:aws:ecs:eu-west-1:123:task-definition/x:1"]},
     "params": [], "table": False, "n": -12, "e": 1.5e-7, "z": 0, "f": -0.0, "big": 12345678901234567890, "x": 1e21},
    {"kind": "step", "nested": [[], {}, [1, [2, {"k": [None, True, False]}]]], "emoji": "😀", "esc": "\\u0041", "": ""},
    # 装置用 json.dumps 的缺省设置写出，nan 与 inf 写成 NaN、Infinity、-Infinity
    {"kind": "lazy_table_built", "seconds": float("nan"), "hi": float("inf"), "lo": [float("-inf"), -1]},
]


def _sample_texts() -> list[str]:
    return [json.dumps(r, ensure_ascii=ensure, separators=seps) for r in _SAMPLE_RECORDS
            for ensure in (False, True) for seps in ((", ", ": "), (",", ":"))]


def test_every_proper_prefix_of_a_valid_record_counts_as_unfinished():
    unfinished = _load_module(SUMMARIZE)._unfinished_object
    for text in _sample_texts():
        data = text.encode("utf-8")
        for k in range(1, len(data)):   # 逐个字节截断，含截在多字节字符中间
            assert unfinished(data[:k].decode("utf-8", "surrogateescape")), data[:k]
        assert not unfinished(text), "完整的对象不算没有写完"


def _insert_positions(text: str) -> tuple[list[int], list[int]]:
    """合法 JSON 文本里可以插入字符的位置：（字符串之外的，字符串里两个完整字符或转义序列之间的）。"""
    outside, inside = [0], []
    i, in_string = 0, False
    while i < len(text):
        c = text[i]
        if in_string:
            inside.append(i)
            if c == '"':
                in_string = False
                i += 1
                outside.append(i)
            else:
                i += 6 if text.startswith("\\u", i) else 2 if c == "\\" else 1
        elif c == '"':
            in_string, i = True, i + 1
        else:
            i += 1
            outside.append(i)
    return outside, inside


def test_randomly_corrupted_prefixes_are_refused():
    """在合法记录的随机位置做一处一定不合法的改动，再在改动之后的随机位置截断：都不算没有写完的开头。改动有四种：插入
    控制字符（JSON 里任何位置都不允许）、在字符串之外插入不可能出现在那里的字符、在字符串里插入不合法的转义、插入不可能
    出现在 UTF-8 里的字节 0xFF。"""
    import random

    unfinished = _load_module(SUMMARIZE)._unfinished_object
    rng = random.Random(20261114)
    for text in _sample_texts():
        outside, inside = _insert_positions(text)
        for _ in range(150):
            kind = rng.choice(("control", "outside", "escape", "byte"))
            if kind == "byte":
                data = text.encode("utf-8")
                p = rng.randrange(len(data) + 1)
                bad = data[:p] + b"\xff" + data[p:]
                cut = bad[:rng.randrange(p + 1, len(bad) + 1)].decode("utf-8", "surrogateescape")
            else:
                if kind == "control":
                    p, piece = rng.randrange(len(text) + 1), chr(rng.choice([*range(0x01, 0x09), 0x0B, 0x0C,
                                                                             *range(0x0E, 0x20)]))
                elif kind == "outside":
                    p, piece = rng.choice(outside), rng.choice("#@;=|x'")
                else:
                    p, piece = rng.choice(inside), "\\" + rng.choice("qxa0'")
                bad = text[:p] + piece + text[p:]
                cut = bad[:rng.randrange(p + len(piece), len(bad) + 1)]
            assert not unfinished(cut), (kind, cut)


# 在仓库里执行装置的 pytest 会话的命令（配置有误时在收集之前以用法错误结束，退出码 4）。下面两条的子进程只继承 `worker_env` 的几项：
# 宿主里改变 pytest 输出的环境变量（PY_COLORS、PYTEST_ADDOPTS 一类）不带进子会话
_HARNESS_SESSION_IN_REPO = (sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", HARNESS)


@pytest.mark.parametrize("extra, message", [
    ({"GKP_REGION": "us-east-1"},
     "real 模式必须显式给出 GKP_EXEC_ROLE：一个已有的 ECS 任务执行角色的 ARN，或 none（不补角色，种子模板的注册预期被真实 ECS 拒绝）。"
     "本装置不建、不删、不改任何 IAM 角色"),
    ({"GKP_REGION": "us-east-1", "GKP_EXEC_ROLE": "some-role"}, "GKP_EXEC_ROLE 必须是 none 或一个 IAM 角色的 ARN，现为 'some-role'"),
    ({"GKP_EXEC_ROLE": "none", "AWS_REGION": "", "AWS_DEFAULT_REGION": ""},
     "real 模式需要 region：设 GKP_REGION（或 AWS_REGION / AWS_DEFAULT_REGION）"),
], ids=["no-exec-role", "exec-role-not-an-arn", "no-region"])
def test_real_mode_refuses_to_start_without_an_explicit_role_or_region(tmp_path, extra, message):
    """配置校验失败时不进入会话：结果文件没有写下。"""
    from _exits import worker_env

    results = tmp_path / "results.jsonl"
    got = process_exit(_HARNESS_SESSION_IN_REPO, cwd=REPO, timeout=60,
                       env=worker_env(GKP_MODE="real", GKP_RESULTS=str(results), **extra))
    assert (got, results.exists()) == (WorkerExit(4, "", f"ERROR: 装置配置有误：{message}\n\n"), False)


@pytest.mark.parametrize("var, value", [("GKP_SETTLE", "nan"), ("GKP_SETTLE", "inf"), ("GKP_SETTLE", "-1"),
                                        ("GKP_SETTLE", "abc"), ("GKP_OBS_N", "0"), ("GKP_OBS_N", "-3"),
                                        ("GKP_OBS_N", "1.5"), ("GKP_OBS_N", "x")])
def test_an_invalid_settle_or_observation_count_is_refused_before_collection(tmp_path, var, value):
    """GKP_SETTLE 只接受有限的非负秒数、GKP_OBS_N 只接受正整数，任何模式下都校验（这里是缺省的 moto 模式）。配置校验失败时
    不进入会话：结果文件没有写下。"""
    from _exits import worker_env

    results = tmp_path / "results.jsonl"
    got = process_exit(_HARNESS_SESSION_IN_REPO, cwd=REPO, env=worker_env(GKP_RESULTS=str(results), **{var: value}), timeout=60)
    accepted = {"GKP_SETTLE": "只能是有限的非负秒数", "GKP_OBS_N": "只能是正整数"}[var]
    assert (got, results.exists()) == (WorkerExit(4, "", f"ERROR: 装置配置有误：{var} {accepted}，现为 '{value}'\n\n"), False)
