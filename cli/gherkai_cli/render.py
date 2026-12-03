"""渲染：把 ADR 0024 事件流与 RunResult 变成人看的文本 / 机器读的 JSON（cli 表层）。

core 产出纯数据（RunResult、Event）；怎么展示是前端的事，故渲染逻辑留在 cli。
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from gherkai_core.adapters.run_store import run_dir
from gherkai_core.data_versions import gherkai_release, release_text
from gherkai_core.model import (EVIDENCE_REF_KIND, TERMINAL_STATUSES, Event, Job, JobResult, RunListing, RunResult, RunState,
                                SessionRecord, Status)
from gherkai_core import run_status
from gherkai_core.redact import redact_deep
from gherkai_core.run_deadline import overdue_at, past_overdue
from gherkai_runtime import settle
from gherkai_runtime.textui import DIM, Text, TreeNode, render_table, render_tree, status_text, styled  # rich 只经 textui 进来（ADR 0047 渲染面单点）
from gherkai_core.serialize import RUN_RECORD_FORMAT_VERSION, instant_to_iso, run_state_to_dict, to_dict  # 单一真理源（ADR 0027）：cli --json 与 manifest 共用
# ReportRef → dict 与 jobs/*.json、run --json 同一份（单一序列化真源，ADR 0027）；explain 的 report_refs 原样搬。
from gherkai_core.serialize import ref_to_dict
from gherkai_core.device_session import console_url, device_label, representative_device


def progress_line(job: Job, ev: Event) -> str:
    """前台进度的一行：`[core <scope>:event] <事件>`，scope 取调度连同事件交来的 job（`ports.Sink`），不读事件体里的 scopeId。
    一条事件属于哪个 job 由通道决定（ADR 0030 决定一「回调的形态」小节），所以 worker 把 scopeId 写成别的标识、或执行前被拒时写
    成兜底值，进度行仍显示在所属 job 名下；不带 scopeId 的 scenario 与 step 事件同样如此。前缀与 worker 透传行
    `[worker <scope>:err]` 同一视觉骨架 `[producer scope:kind]`：并发运行期间多个 job 的行交错，读者只认一个模式即可分辨来源。"""
    return f"[core {job.scope_id}:event] {format_event(ev)}"


def format_event(ev: Event) -> str:
    """单个 ADR 0024 事件 → 一行进度文本（不含 scope_id——scope 归 `progress_line` 的 `[core <scope>:event]` 前缀；
    行内只留前缀没有的 scenario_id/step_index/status/error_type/votes/cost，
    会话事件另显 origin/release/name/observed_s（ADR 0051 决策 4）；step_done 与 scope_done 带归因时也显 error_type）。"""
    parts: list[str] = [ev.type]
    for attr in ("scenario_id", "step_index", "status", "origin", "release", "error_type"):
        v = getattr(ev, attr, None)
        if v is not None:
            parts.append(f"{attr}={getattr(v, 'value', v)}")
    # 会话事件（ADR 0051 决策 4）：只显会话名与计量，不显端点（事件本就不带端点地址）
    name = getattr(ev, "name", None)
    if name is not None:
        parts.append(f"name={name}")
    observed = getattr(ev, "observed_s", None)
    if observed is not None:
        parts.append(f"observed_s={observed}")
    votes = getattr(ev, "votes", None)
    if votes and votes.total > 1:  # total==1 即单次判定，无抖动 tally 意义，不显（避免 1/1 噪声）
        parts.append(f"votes={votes.yes}/{votes.total}")
    cost = getattr(ev, "cost", None)
    if cost:
        if cost.tokens is not None:
            parts.append(f"tokens={cost.tokens}")
        if cost.time_worked_s is not None:
            parts.append(f"time_worked_s={cost.time_worked_s}")
    return " ".join(str(p) for p in parts)


def _cost_bits(tokens: int | None, time_worked_s: float | None) -> list[str]:
    """原生量成本拼装（core 只合计原生量，美元折算交消费者，ADR 0024）。"""
    bits: list[str] = []
    if tokens is not None:
        bits.append(f"{tokens} tokens")
    if time_worked_s is not None:
        bits.append(f"{time_worked_s:.1f}s agent-time")
    return bits


def _one_line(text) -> str:
    """多行/带多余空白的原因文本折叠成一行（防御：引擎异常的 repr 可能多行，版式不该被它撑开）。"""
    return " ".join(str(text).split()) if text is not None else ""


def _ms(duration_ms: float | None) -> str:
    return f"{duration_ms / 1000:.1f}s" if duration_ms is not None else "?"


# 连锁失败旁注的措辞（ADR 0031 决定六）：run 的文本汇总（`render_text`）与 explain 的 step 节点（`_add_step`）
# 共用这一句；RunReport index.html 里还有措辞相同的第三份，在 core 的 ReportStore 侧（跨包不共享常量），
# 改这句要一并改那边。
_SHORTCIRCUIT_NOTE = "⚠ 因前置 step error 被跳过（未执行）"
# scope 级 error 后合成的 skipped（status=skipped 且 shortcircuited=False，ADR 0051 决策 4 / 0031 决定六）：这一步没执行，
# 原因在 job 判定（被测对象未就绪或会话丢失）。报告入口页有同一句字面量（core 不能 import cli），由 test_render 逐字锁定。
_SCOPE_SKIPPED_NOTE = "未执行（scope 级错误，原因见 job 判定）"
_ATTEMPTED_LABEL = "结果未知的创建尝试"


def _step_note(status: str, shortcircuited: bool) -> str:
    """step 行旁注：被短路的 skipped 与 scope 级 error 后合成的 skipped 各一句（ADR 0031 决定六两种 SKIPPED）。"""
    if shortcircuited:
        return _SHORTCIRCUIT_NOTE
    if status == "skipped":
        return _SCOPE_SKIPPED_NOTE
    return ""


def device_header_lines(sessions: list[SessionRecord], session_id: str | None) -> list[str]:
    """scope 表头的设备两行（ADR 0051 决策 8）：代表会话的设备描述、会话 ARN 对应的 Device Farm 控制台链接；桌面 job 两行都没有。
    run 文本树用（explain 文本另由 _explain_session_lines 按 JSON 字段名输出）；入参是 SessionRecord 列表。"""
    lines: list[str] = []
    label = device_label(representative_device(sessions, session_id))
    if label:
        lines.append(f"设备: {label}")
    url = console_url(session_id)
    if url:
        lines.append(f"设备控制台: {url}")
    return lines


class _SessionView:
    """机读文档里 sessions[] 一项的 dict → 具 session_id / device 属性的视图，供 _explain_session_lines 把 dict 交给 representative_device。"""

    def __init__(self, d: dict) -> None:
        self.session_id = d.get("session_id")
        self.device = d.get("device")


def session_lines(jr: JobResult) -> list[str]:
    """job 的会话摘要行（ADR 0051 决策 4、7；0034 机制二 U 集）：设备 job 给设备占用时长与缺计量会话数；未确认停止的会话按名列出，
    结果未知的创建尝试单独标出。桌面 worker 也发会话事件，桌面 job 同样可有后两类行，只是没有占用时长一行；没有会话记录的桌面 job
    返回空列表。run 文本树用。"""
    lines: list[str] = []
    if jr.device_observed_s is not None or jr.device_observed_missing is not None:
        missing = jr.device_observed_missing or 0
        lines.append(f"设备占用时长: {_ms((jr.device_observed_s or 0.0) * 1000.0)}"
                     + (f"（另有 {missing} 个会话缺计量）" if missing else ""))
    unconfirmed = [s for s in jr.sessions if not s.confirmed and s.origin != "attempted"]
    attempted = [s for s in jr.sessions if s.origin == "attempted"]
    if unconfirmed:
        lines.append("未确认停止的会话: " + "、".join(s.name for s in unconfirmed))
    if attempted:
        lines.append(f"{_ATTEMPTED_LABEL}: " + "、".join(s.name for s in attempted))
    return lines


def run_json_doc(result: RunResult, *, artifacts: dict[str, str]) -> dict:
    """`run --json` 的整个文档：RunResult 的序列化（`serialize.to_dict`，单一序列化真源，ADR 0027）整份脱敏，有产物落点时并入
    `artifacts` 键。

    定义里的预热地址带令牌、证据里的地址可能带签名类参数，所以展示层对整份文档做脱敏遍历，落盘的运行定义不动（ADR 0035 决策 5）。
    产物落点由组合根给出，不经脱敏。序列化成文本由调用方做。"""
    doc = redact_deep(to_dict(result))
    if artifacts:
        doc["artifacts"] = artifacts
    return doc


def render_text(result: RunResult) -> str:
    """从记录组装的 RunResult → 人看的汇总树（job → scenario → step，带时长、成本与报告指针；ADR 0047）。run 与 job 的状态取运行态
    （ADR 0030 决定三），有 run 级说明时紧跟总状态给出；有判定明细的 job 按运行定义的次序列出明细树，由结束写结束的 job（没有判定明细）
    排在其后，各一行给出状态与运行态里的说明（与报告入口页同一规则，ADR 0027「index.html 形态」；说明表见 ADR 0031 决定三「结束写」小节）。

    面向人的文本模式：用自然的词、不用变量名式术语（RunResult/sessionId/step[0] 这类）；
    但 job/scenario/step/scope 是领域概念（feature 作者写 feature、看 plan 都在用），保留原词。JSON 模式（to_dict）是
    机器读的、字段名照旧。
    """
    return "\n" + render_tree(run_tree(result))


def run_tree(result: RunResult) -> TreeNode:
    """run 汇总的树（`render_text` 的结构；测试按节点归属断言，不按排版）。"""
    root = TreeNode(Text.assemble("运行结果  总状态: ", status_text(result.status.value)))
    if result.message:  # run 级说明：结束写写下的结束原因（ADR 0031 决定三「结束写」小节的说明表），紧跟总状态
        root.add(f"说明: {_one_line(result.message)}")
    if result.duration_ms is not None:
        root.add(f"总墙钟时长: {_ms(result.duration_ms)}")
    cost_bits = _cost_bits(result.total_tokens, result.total_time_worked_s)
    if cost_bits:
        root.add(f"成本原生量合计: {' + '.join(cost_bits)}")
    if result.device_observed_s is not None or result.device_observed_missing is not None:
        missing = result.device_observed_missing or 0
        root.add(f"设备占用时长合计: {_ms((result.device_observed_s or 0.0) * 1000.0)}"
                 + (f"（另有 {missing} 个会话缺计量）" if missing else ""))

    for outcome in result.jobs:
        jr = outcome.detail
        if jr is None:  # 由结束写结束的 job 在下面列出
            continue
        jbits = _cost_bits(jr.total_tokens, jr.total_time_worked_s)
        cost_str = f"  [{', '.join(jbits)}]" if jbits else ""
        # 说明文字取判定明细：error 类带分类前缀；被中止的 job（aborted）没有归因（ADR 0031 决定一），原因只在 message 里，
        # 故无分类时也显 message——否则人读视图只剩一个光秃的态、原因得改用 --json。状态取运行态。
        if jr.error_type:
            err = f"  ({jr.error_type}: {jr.message})" if jr.message else f"  ({jr.error_type})"  # 空 message 不留吊着的冒号（与报告页判法一致）
        else:
            err = f"  ({jr.message})" if jr.message else ""
        jn = root.add(Text.assemble(f"job {jr.scope_id!r}: ", status_text(outcome.status.value), styled(cost_str, DIM), err))
        if jr.duration_ms is not None:
            jn.add(f"scope 墙钟: {_ms(jr.duration_ms)}")
        for sr in jr.scenarios:
            dur = f"  ({_ms(sr.duration_ms)})" if sr.duration_ms is not None else ""
            sn = jn.add(Text.assemble(f"scenario {sr.scenario_id!r}: ", status_text(sr.status.value), dur))
            for st in sr.steps:
                # total>1 才显投票 tally（与 format_event/index.html 一致；1/1 无抖动意义，不显）
                v = f" 投票 {st.votes.yes}/{st.votes.total}" if st.votes and st.votes.total > 1 else ""
                # 旁注（ADR 0031 决定六）：被 scope 内短路的 step（shortcircuited=True）解释"为何 skipped"；scope 级 error 后合成的
                # skipped（shortcircuited=False）说明这一步没执行、原因在 job 判定。都读正交布尔，不改判定/severity（守纯 reducer 红线）。
                n = _step_note(st.status.value, st.shortcircuited)
                note = f"  {n}" if n else ""
                stn = sn.add(Text.assemble(f"step {st.index}: ", status_text(st.status.value),
                                           f" ({_ms(st.duration_ms)}){v}{note}"))
                # step 级失败原因（ADR 0042 决策三）：与 job 行同样处理——有 message 就显，人读视图不只剩一个光秃的态
                if st.message:
                    stn.add(f"原因: {_one_line(st.message)}")
                # step 级原生报告产物（Nova trajectory 挂这层，来自 step_done 下沉，ADR 0027）
                for rr in st.report_refs:
                    stn.add(styled(f"report（{rr.label or rr.kind}）: {rr.ref}", DIM))
            # scenario 级原生报告产物：当前引擎均不填（Nova 已下沉 step 级、Midscene 报 scope 级），
            # 保留作扩展兜底——未来引擎若在 scenario_done 报 report_refs 仍能显示（不透明搬运哲学，ADR 0027）
            for rr in sr.report_refs:
                sn.add(styled(f"report（{rr.label or rr.kind}）: {rr.ref}", DIM))
        if jr.session_id:
            jn.add(styled(f"session id: {jr.session_id}", DIM))
        for line in device_header_lines(jr.sessions, jr.session_id):  # 设备描述与控制台链接（ADR 0051 决策 8）
            jn.add(line)
        for line in session_lines(jr):  # 会话摘要（ADR 0051 决策 4、7）：桌面与设备 job 都可能有
            jn.add(line)
        # scope 级原生报告产物（Midscene report.html 挂这层，来自 scope_done）
        for rr in jr.report_refs:
            jn.add(styled(f"report（{rr.label or rr.kind}）: {rr.ref}", DIM))
    # 由结束写结束的 job（没有启动，或 run 被结束时没有结果）排在有判定明细的之后、按运行定义的次序：没有明细树，状态与说明都取
    # 运行态（ADR 0027「index.html 形态」，说明表见 ADR 0031 决定三「结束写」小节）
    for outcome in result.jobs:
        if outcome.detail is not None:
            continue
        note = f"  ({_one_line(outcome.state.message)})" if outcome.state.message else ""
        root.add(Text.assemble(f"job {outcome.scope_id!r}: ", status_text(outcome.status.value), note))
    return root


def render_run_state(state: RunState) -> str:
    """`status` 的 RunState 人读渲染（轻量；机读用 `status --json`，判定明细用 `explain` 看，ADR 0041 决策三）。

    local/cloud 两路共用一份（保两路一致，ADR 0034）——渲染是前端的事，故住这里而非产品本体层。
    """
    lines = [f"run {state.run_id}: {state.status.value}"]
    # run 级消息：结束这个 run 的原因（各来路的句子见 ADR 0031 决定三「结束写」小节的说明表，边界见 ADR 0037 决策 7「run 级消息的边界」
    # 一段），紧跟状态行
    if state.message:
        lines.append(f"message={state.message}")
    if state.jobs:  # job 清单是同构表（ADR 0047）；无会话血缘的 job 该格显示 -
        lines.append(render_table(["scope_id", "状态", "session"],
                                  [[sid, status_text(js.status.value), js.session_id or None] for sid, js in state.jobs.items()]))
    if state.ended_at:
        lines.append(f"ended_at={state.ended_at}")
    return "\n".join(lines)


def status_to_dict(state: RunState, *, artifacts: dict, deadline_at: datetime | None) -> dict:
    """`status --json` 的整个文档（ADR 0041 决策三）：RunState 的键形状不变（与 manifest 同一份序列化），另附两个键。

    - `deadline_at`：提交记录里的运行期限（UTC 的 ISO 时刻，与提交记录同一写法），取自过记录格式版本的闸时读到的那份头，不为它另读；
      读不到（头里没有这一项或不是合法的期限，`serialize.listing_deadline`）时省键。不另给由它推出的键（如是否已过期限加 300 秒）：
      读者拿它与当前时刻比较。
    - `artifacts`：这个 run 的约定落点（compose 单点拼），不论是否终态都给出；落点上有没有内容不由它表达。"""
    doc = run_state_to_dict(state)
    if deadline_at is not None:
        doc["deadline_at"] = instant_to_iso(deadline_at)
    doc["artifacts"] = artifacts
    return doc


# ---- run 清单（list-runs，ADR 0041 决策七「人读形态」「机读形态」「写出版本的标记」）----
# 本机的 run 记录格式版本取 `RUN_RECORD_FORMAT_VERSION`，`serialize.listing_row` 判断一行按哪种格式解析时用的也是这个常量：标出
# 记录格式的行恰是只经运行态的公共部分读出的行，两处不会对一行是哪种格式给出不同的结论。

# 无法读取的行的状态列，记录格式与本机相同时写这一句（记录不合约定，ADR 0041 决策七「不合约定的记录」①）；标出记录格式的行写
# 「无法读取」接上它的记录格式标注（`record_format_mark`）
UNREADABLE_RUN_STATUS = "无法读取（记录可能已损坏）"

# 表格上方的第二种说明：有标为记录格式未知的行时给出。头读不到的 run 不算别的格式写出，所以不断言本机能否查看与处置它，也不预告
# status 与 settle-runs 的结果
UNKNOWN_RECORD_FORMAT_NOTE = "标为记录格式未知的 run，它的提交记录不存在或读不出，能否查看与处置以 status 与 settle-runs 给出的为准。"


def other_record_format_note(cli_version: str | None) -> str:
    """表格上方的第一种说明：有记录格式版本与本机不同的行时给出，只针对这些行。本机的发行版本取不到时写「未知」，句式不变
    （`data_versions.gherkai_release`）。"""
    return (f"本机 {gherkai_release(cli_version, '读写的')} run 记录格式版本是 {RUN_RECORD_FORMAT_VERSION}；"
            "记录格式版本与之不同的 run，本机的 gherkai 不能查看细节或处置。")


def listing_versions(item: RunListing) -> tuple[int | None, str | None]:
    """列举项的（记录格式版本, 写出版本），取自提交记录的头：头读不到时两项都为 None；写出版本不是字符串时只那一项为 None，记录格式
    照旧（`serialize.listing_header`）。人读与机读两种形态都经这一处取。"""
    return item.header if item.header is not None else (None, None)


def record_format_mark(item: RunListing) -> str | None:
    """这一行要标出的记录格式：头读不到为「（记录格式未知）」，记录格式版本与本机不同为「（记录格式 N）」，与本机相同为 None、不标。
    写出版本取不到不影响它：写出版本只作事实，不决定一行能不能被查看。"""
    record_format, _writer = listing_versions(item)
    if record_format is None:
        return "（记录格式未知）"
    return None if record_format == RUN_RECORD_FORMAT_VERSION else f"（记录格式 {record_format}）"


# 期限提示（ADR 0041 决策七「人读形态」）：list-runs 的提示列与不带 --wait 的 status 给同一句，本机与云端相同。只看记录与期限、不碰锁
OVERDUE_HINT = "已超过允许运行的时间（可用 settle-runs 或 status --wait 记为已结束）"


def overdue_hint(state: RunState | None, deadline: datetime | None, now: datetime) -> str | None:
    """期限提示的判断（list-runs 与不带 --wait 的 status 共用这一处）：run 未结束、期限读得到、当前时刻已过期限加 300 秒
    （`run_deadline.past_overdue`，与处置条件同一个判断）时给 `OVERDUE_HINT`，其余不给期限提示。运行态读不出（`state` 为 None）
    的不给：它没有可用的状态。只给人读输出，`--json` 不带它（读者拿 `deadline_at` 与当前时刻比较）。"""
    if state is None or deadline is None or state.status in TERMINAL_STATUSES:
        return None
    return OVERDUE_HINT if past_overdue(now, deadline) else None


def run_job_counts(state: RunState) -> dict[str, int]:
    """按 job 状态计数：只含出现的状态，键序取 `Status` 的声明序（缺的状态读作 0）。"""
    counts = Counter(js.status for js in state.jobs.values())
    return {s.value: counts[s] for s in Status if counts[s]}


def run_listing_to_dict(item: RunListing) -> dict:
    """`list-runs --json` 的一项（ADR 0041 决策七「机读形态」「写出版本的标记」）。

    可读的项：`run_id`、`status` 必有，`started_at` / `ended_at` / `message` 无值省略，`job_counts` 恒有；`deadline_at` 是提交记录里的
    运行期限（UTC 的 ISO 时刻，与提交记录同一写法），读不到时省略；`detached` 只对记录格式与本机相同的可读项给出。标出记录格式的项
    两者都没有（`RunListing.deadline_at`、`RunListing.detached` 对它们为 None），只带由运行态的公共部分推出的几项。无法读取的项只含
    `run_id`、`unreadable` 与下面两个版本键。不另给由期限推出的键（如是否已过期限加 300 秒）：读者拿 `deadline_at` 与当前时刻比较。

    每项恒带 `cli_version`（写出这个 run 的发行版本，取不到为 null，只作事实）与 `run_record_format_version`（这个 run 的记录格式
    版本，头读不到为 null）。本机能不能查看与处置这个 run，由读者拿后者与文档顶层的同名键比较，每项不另设布尔键。"""
    record_format, writer = listing_versions(item)
    st = item.state
    if st is None:
        d: dict = {"run_id": item.run_id, "unreadable": True}
    else:
        d = {"run_id": item.run_id, "status": st.status.value}
        for key in ("started_at", "ended_at", "message"):
            if getattr(st, key) is not None:
                d[key] = getattr(st, key)
        d["job_counts"] = run_job_counts(st)
        if item.deadline_at is not None:
            d["deadline_at"] = instant_to_iso(item.deadline_at)
        if item.detached is not None:
            d["detached"] = item.detached
    d["cli_version"] = writer
    d["run_record_format_version"] = record_format
    return d


def run_list_to_dict(location: dict, items: list[RunListing], *, cli_version: str | None) -> dict:
    """`list-runs --json` 整个文档：顶层是所查的落点（compose 的清单落点单点给出）、执行这次清单的 gherkai 版本 `cli_version`（取不到
    为 null，只作事实）与本机的 run 记录格式版本 `run_record_format_version`（各项同名键的比对对象），加 `runs` 数组（顺序同输入）。"""
    return {**location, "cli_version": cli_version, "run_record_format_version": RUN_RECORD_FORMAT_VERSION,
            "runs": [run_listing_to_dict(i) for i in items]}


def _instant(ts: str | None) -> datetime | None:
    """运行态里的 ISO 8601 时刻 → 带时区的 datetime（不带时区的按 UTC 读）；None 或解析不了为 None。只供人读表格换算与计时用。"""
    if ts is None:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _local_label(dt: datetime) -> str | None:
    """带时区的时刻 → 本机时区的 `YYYY-MM-DD HH:MM:SS`；换算后越出可表示范围（年份在边界上）为 None。"""
    try:
        return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, ValueError, OSError):
        return None


def _local_time_label(ts: str | None) -> str | None:
    """ISO 8601 时刻 → 本机时区的 `YYYY-MM-DD HH:MM:SS`（不带时区的按 UTC 读）；解析或换算不了时原样给出，None 仍为 None（表格显示 -），
    不让一行坏值中断整张表。只用于人读表格：机读输出保留原始的 ISO 时刻；run_id 开头的时间戳是 UTC，与这两列差一个时区偏移。"""
    if ts is None:
        return None
    dt = _instant(ts)
    return (_local_label(dt) if dt is not None else None) or ts


def _span_text(seconds: float) -> str:
    """一段时长的人读写法（list-runs 的「已运行」列）：不足一分钟写秒，不足一小时写分与秒，不足一天写时与分，再长写天与时；不足一秒
    的部分舍去，负值（运行态里的时刻来自别的机器的时钟，可能比本机快）按 0 写。"""
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s"
    minutes, sec = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m{sec:02d}s"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h{minutes:02d}m"
    days, hours = divmod(hours, 24)
    return f"{days}d{hours:02d}h"


def _elapsed_text(state: RunState, deadline: datetime | None, now: datetime) -> str | None:
    """「已运行」一格（ADR 0041 决策七「人读形态」）：已结束的 run 是开始到结束的总时长；未结束的是开始到现在（`now`），读得到期限时
    括注离期限还剩多久或已超过多久。开始时刻读不出、已结束而结束时刻读不出时为 None（表格显示 -）。"""
    started = _instant(state.started_at)
    if started is None:
        return None
    if state.status in TERMINAL_STATUSES:
        ended = _instant(state.ended_at)
        return None if ended is None else _span_text((ended - started).total_seconds())
    text = _span_text((now - started).total_seconds())
    if deadline is None:
        return text
    left = (deadline - now).total_seconds()
    return f"{text}（还剩 {_span_text(left)}）" if left >= 0 else f"{text}（超过期限 {_span_text(-left)}）"


def render_run_list(items: list[RunListing], *, cli_version: str | None, now: datetime) -> str:
    """`list-runs` 的人读表格（ADR 0047）：一行一个 run，顺序同输入。run_id 是标识列、不折断，状态与提示列可折行。列序依 ADR 0041
    决策七「人读形态」：run_id、状态、开始、结束、已运行、允许运行至、job、版本、提示。`now` 是这次清单读的墙钟时刻，各行共用这一个
    读数：「已运行」（`_elapsed_text`）与期限提示（`overdue_hint`）都拿它比。

    「允许运行至」是运行期限换算到本机时区，读不到期限时为 -（标出记录格式的行不读期限，恒为 -）。job 列是 job 总数；各 job 的状态与
    run 的状态不全相同时，括注各状态的个数（全相同时状态列已经说明，不重复）。提示列放期限提示与 run 级 `message`，没有任何一行有提示时
    整列不出现；后台执行标记（`detached`）只作描述、不进提示；job 级的原因不在运行态里，清单不列，用 `explain` 看。

    版本列只显示写出这个 run 的发行版本（取不到为「未知」），记录格式与本机不同或头读不到的行在其后标出记录格式
    （`record_format_mark`），与本机相同的不加标注。有标出的行时表格上方加说明：记录格式版本与本机不同的行一句
    （`other_record_format_note`，`cli_version` 是本机的发行版本、只进这一句），标为记录格式未知的行一句（`UNKNOWN_RECORD_FORMAT_NOTE`），
    各自只在有这种行时给出。无法读取的行只有 run_id、状态与版本列有值，状态列写「无法读取」：记录格式与本机相同的接
    `UNREADABLE_RUN_STATUS` 的括注，标出记录格式的接它的记录格式标注。空清单由调用方打一行落点提示，不经这里。"""
    rows = []
    for item in items:
        mark = record_format_mark(item)
        version = release_text(listing_versions(item)[1]) + (mark or "")
        st = item.state
        if st is None:
            unreadable = f"无法读取{mark}" if mark else UNREADABLE_RUN_STATUS
            rows.append([item.run_id, unreadable, None, None, None, None, None, version, ""])
            continue
        hint = overdue_hint(st, item.deadline_at, now)
        notes = ([hint] if hint else []) + ([_one_line(st.message)] if st.message else [])
        counts = run_job_counts(st)
        jobs = str(sum(counts.values()))
        if set(counts) - {st.status.value}:  # 有 job 的状态与 run 的状态不同才展开，否则只是把状态列再说一遍
            jobs += "（" + " · ".join(f"{k} {n}" for k, n in counts.items()) + "）"
        until = _local_label(item.deadline_at) if item.deadline_at is not None else None
        rows.append([item.run_id, status_text(st.status.value), _local_time_label(st.started_at), _local_time_label(st.ended_at),
                     _elapsed_text(st, item.deadline_at, now), until, jobs, version, "；".join(notes)])
    headers = ["run_id", "状态", "开始（本地）", "结束（本地）", "已运行", "允许运行至（本地）", "job", "版本", "提示"]
    formats = {listing_versions(item)[0] for item in items}
    explanations = []
    if any(f is not None and f != RUN_RECORD_FORMAT_VERSION for f in formats):
        explanations.append(other_record_format_note(cli_version))
    if None in formats:
        explanations.append(UNKNOWN_RECORD_FORMAT_NOTE)
    above = "".join(line + "\n" for line in explanations)
    hint_col = len(headers) - 1
    if not any(r[hint_col] for r in rows):  # 没有任何提示时不留一列空白
        headers, rows = headers[:hint_col], [r[:hint_col] for r in rows]
        return above + render_table(headers, rows, wrap=[1])
    return above + render_table(headers, rows, wrap=[1, hint_col])


# ---- run 处置（settle-runs 与等待中的 status --wait，ADR 0054 决策八）----
# 原因的句子只在这里（两个入口共用）；取哪一句只看 reason 与结构字段（期限读不读得出、提交记录读得怎样、边界检查的结论、锁的结果），
# 说明文字不参与任何判断。


def overdue_label(deadline: datetime) -> str:
    """期限加 300 秒的时刻（`run_deadline.overdue_at`），换算到本机时区，供等待中的说明点名：到这个时刻仍没有结束就按期限处置。"""
    return overdue_at(deadline).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _not_yet_overdue() -> str:
    # 可以按期限记为已结束的时刻只有 `settle.overdue_phrase` 一种说法，两个命令的帮助与本机后台推进进程的日志也用它
    return f"还没有到可以记为已结束的时刻（{settle.overdue_phrase()}）"


# 提交记录读不出的两种情形（期限因此读不出）在说明里的说法；记录格式版本与本机不同（别的格式写出）另有一句，见 settle_reason_text
_DEFINITION_PROBLEM = {settle.DefinitionRead.MISSING: "不存在", settle.DefinitionRead.MALFORMED: "不完整或形态不对"}


def definition_problem(r: settle.SettleResult) -> str:
    """提交记录读不出时它怎么了（「不存在」或「不完整或形态不对」），按 `definition` 取；期限读得出时不调用。"""
    return _DEFINITION_PROBLEM.get(r.definition, "读不出")


def error_text(e: BaseException | None) -> str:
    """原错误在说明里的写法：系统错误取它的文字（不带错误码与路径），其余取 str()。"""
    return (getattr(e, "strerror", None) or str(e)) if e is not None else "原因未知"


def unreadable_state_remedy(run_dir: Path | None) -> str:
    """运行态读不出的 run 的「怎么办」（ADR 0054 决策八「settle-runs」一条，`unreadable`）：两个处置命令都不改动它，确认不需要之后可以
    手工移走。settle-runs 的原因、等待中的 status --wait、不带 --wait 的 status 与后台推进进程因此退出时的说明都用这一句；给出 run 目录时
    点名它，表格里一行一个 run 时不给。"""
    where = "这个 run 目录" if run_dir is None else f" run 目录 {run_dir}"
    return f"settle-runs 与 status --wait 不改动这个 run 的记录，确认不需要之后可以手工移走{where}"


def cloud_unreadable_state_remedy(table: str | None = None) -> str:
    """云端运行态读不出的 run 的「怎么办」（ADR 0054 决策八「settle-runs」一条，`unreadable`）：处置命令不改动它，请部署方核对这条记录。
    不建议删去记录，也不说用写出它的版本查看：记录格式版本不合的已排在前面给出 `other_version`，同一记录格式版本下读不出出自记录被改动或
    环境损坏。settle-runs 的原因、等待中的 status --wait、不带 --wait 的 status 与 explain 都用这一句；给出表名时点名它，表格里一行一个
    run 时不给。"""
    where = "运行状态表" if table is None else f"运行状态表 {table} "
    return f"settle-runs 与 status --wait 不改动这条记录，请部署方核对{where}里这个 run 的记录"


def settle_reason_text(r: settle.SettleResult, *, cloud: bool) -> str:
    """一次处置结果的原因（人读）：`settle-runs` 的原因列与 `status --wait` 处置之后那一句都取它。`cloud` 是这个 run 所在的后端：运行态
    读不出时「怎么办」按它选句（本机是这个 run 目录，云端是运行状态表里的这条记录）。"""
    R = settle.Reason
    if r.reason is R.OTHER_VERSION:
        e = r.definition_error  # UnsupportedDefinitionSchema：这个 run 的记录格式版本与原样的写出版本，句子在 core 一处拼出
        return run_status.format_mismatch_settle_reason(e.found, e.cli_version)
    if r.reason is R.UNREADABLE:
        remedy = cloud_unreadable_state_remedy() if cloud else unreadable_state_remedy(None)
        return f"运行状态记录读不出（{r.state_error}）：{remedy}"
    if r.reason is R.ALREADY_FINISHED:
        return "已结束"
    if r.reason is R.UNSUPPORTED_FILESYSTEM:
        b = r.boundary
        if b.verdict is run_dir.Boundary.UNKNOWN:
            return f"无法判断 run 目录所在的文件系统（{b.unknown_reason}），无法确认执行它的进程是否还在"
        return f"run 目录所在的文件系统是 {b.fs_type}，本机后端不支持，无法确认执行它的进程是否还在"
    if r.reason is R.ADVANCER_EXITED:
        return "执行它的 gherkai 进程已退出"
    if r.reason is R.PAST_DEADLINE:
        return "已超过允许运行的时间"
    if r.reason is R.LOCK_HELD:
        head = "执行它的 gherkai 进程还在，或另一个 gherkai 命令正在处理它"
        if r.deadline is not None:
            return f"{head}；{_not_yet_overdue()}"
        return f"{head}；提交记录{definition_problem(r)}，不知道它允许运行到什么时候"
    if r.reason is R.UNDETERMINED:
        if r.lock is run_dir.LockState.UNAVAILABLE:
            head = f"无法确认执行它的进程是否还在（在 run 目录上加锁失败：{error_text(r.lock_error)}）"
            if r.deadline is not None:
                return f"{head}，也{_not_yet_overdue()}"
            return f"{head}，提交记录也{definition_problem(r)}，不知道它允许运行到什么时候"
        return f"提交记录{definition_problem(r)}，不知道它允许运行到什么时候"  # 没有锁的后端：只剩期限一条
    return _not_yet_overdue()  # WITHIN_DEADLINE：没有锁的后端，期限读得出、还没有到


_SETTLE_OUTCOME = {settle.Outcome.SETTLED: "已记为已结束", settle.Outcome.WOULD_SETTLE: "会记为已结束（--dry-run，没有改动）",
                   settle.Outcome.SKIPPED: "跳过"}


def settle_outcome_text(r: settle.SettleResult) -> str:
    """一次处置结果的「处置」一栏；写成而报告没有生成时一并说明原因（ADR 0054 决策七「报告」）。"""
    text = _SETTLE_OUTCOME[r.outcome]
    if r.outcome is settle.Outcome.SETTLED and not r.report_written:
        text += f"，报告没有生成：{r.report_missing.detail}"
    return text


def settle_result_to_dict(r: settle.SettleResult) -> dict:
    """`settle-runs --json` 的 `runs[]` 一项：`run_id`、`outcome`、`reason`，`outcome` 为 settled 时另带 `report_written`。"""
    d = {"run_id": r.run_id, "outcome": r.outcome.value, "reason": r.reason.value}
    if r.outcome is settle.Outcome.SETTLED:
        d["report_written"] = bool(r.report_written)
    return d


_STAGING_OUTCOME = {run_dir.StagingOutcome.REMOVED: "已删除", run_dir.StagingOutcome.WOULD_REMOVE: "会删除（--dry-run，没有改动）",
                    run_dir.StagingOutcome.SKIPPED: "跳过"}


def staging_reason_text(s: run_dir.StagingSweep) -> str | None:
    """一个暂存目录的跳过原因（人读）；没有跳过时为 None（表格显示 -）。"""
    S = run_dir.StagingSkip
    if s.skip is None:
        return None
    if s.skip is S.HELD:
        return "另一个 gherkai 进程正在使用它（正在建立 run，或另一个 settle-runs 正在处理）"
    if s.skip is S.UNSUPPORTED_FILESYSTEM:
        b = s.boundary
        if b is not None and b.verdict is run_dir.Boundary.UNKNOWN:
            return f"无法判断所在的文件系统（{b.unknown_reason}）"
        return f"所在的文件系统是 {b.fs_type if b is not None else '未知'}，本机后端不支持"
    if s.skip is S.LOCK_UNAVAILABLE:
        return f"加锁失败：{error_text(s.error)}"
    if s.skip is S.UNOPENABLE:
        return f"无法打开：{error_text(s.error)}"
    return f"删除时出错：{error_text(s.error)}；已删去的部分不恢复，再执行一次会接着删"


def staging_sweep_to_dict(s: run_dir.StagingSweep) -> dict:
    """`settle-runs --json` 的 `staging_dirs[]` 一项：`name`、`outcome`，`reason` 在跳过时是跳过的原因、否则为 null。"""
    return {"name": s.name, "outcome": s.outcome.value, "reason": s.skip.value if s.skip is not None else None}


def settle_runs_to_dict(location: dict, *, dry_run: bool, runs: list, staging: list | None) -> dict:
    """`settle-runs --json` 整个文档：顶层是所查的落点（与 `list-runs` 同源）与 `dry_run`，加 `runs`（次序同处理的次序，即 run_id 降序）；
    清理暂存目录时（本机、不给 run 标识）另有 `staging_dirs`（名字升序），否则不带这个键（云端没有暂存目录，恒不带）。"""
    doc = {**location, "dry_run": dry_run, "runs": [settle_result_to_dict(r) for r in runs]}
    if staging is not None:
        doc["staging_dirs"] = [staging_sweep_to_dict(s) for s in staging]
    return doc


def render_settle_runs(runs: list, staging: list | None, *, empty_line: str | None, cloud: bool) -> str:
    """`settle-runs` 的人读输出（ADR 0047）：run 一张表；清理暂存目录且有项时另有一张（只在本机）。没有处理任何 run 时给 `empty_line`
    （调用方选句：报告目录不存在是一句，不给 run 标识、列举完成而列出的 run 为零是另一句，其余为 None，不说没有）。两张表的 run_id 与
    名字是标识列、不折断，处置与原因可折行。`cloud` 是所处理的后端，原因的句子按它选（`settle_reason_text`）。"""
    parts: list[str] = []
    if runs:
        parts.append(render_table(["run_id", "处置", "原因"],
                                  [[r.run_id, settle_outcome_text(r), settle_reason_text(r, cloud=cloud)] for r in runs], wrap=[1, 2]))
    elif empty_line is not None:
        parts.append(empty_line)
    if staging:
        parts.append(render_table(["暂存目录（建立 run 时中断留下的）", "处置", "原因"],
                                  [[s.name, _STAGING_OUTCOME[s.outcome], staging_reason_text(s)] for s in staging],
                                  wrap=[1, 2]))
    return "\n".join(parts)


# ---- 用例预检（plan）渲染：纯本地、零费用，展示 .feature → scope/job 分组 ----

def render_plan_text(jobs: list[Job], default_engine: str, dispatch: dict | None = None, devices: dict | None = None) -> str:
    """plan 产出的 Job[] → 人读的树形用例预检视图（job → scenario → step 及派发标注，不实际运行；结构见 plan_tree，ADR 0047）。

    dispatch（可选，ADR 0036 决策 4）：{(scope_id, scenario_id, step_index): probe}——worker 的命中
    自述。命中 → 行尾标「← 确定性:」；冲突或关键字不符 → 标 ⚠（实际运行该 step 将 error）；None/缺失 → 不标（默认 AI，少噪声）。
    """
    return render_tree(plan_tree(jobs, default_engine, dispatch, devices))


def plan_tree(jobs: list[Job], default_engine: str, dispatch: dict | None = None, devices: dict | None = None) -> TreeNode:
    """plan 视图的树（`render_plan_text` 的结构）。`devices`：平台 → 设备选择（None 即未指定），每个平台一行标注（ADR 0053 决策 4）。"""
    from gherkai_cli.device_selection import selection_label
    n_scenarios = sum(len(j.scenarios) for j in jobs)
    # 远程访问会话数（ADR 0048 决策 5）：一个设备 scope 一个会话；plan 不写金额（单价随计费方式与区域变化），会话数是作者能直接控制的量
    root = TreeNode(f"plan（用例预检，未执行）  {len(jobs)} job(scope)  ·  {n_scenarios} scenario  ·  远程访问会话 {device_session_count(jobs)}"
                    f"  ·  default_engine={default_engine}")
    for platform, sel in (devices or {}).items():
        root.add(styled(selection_label(sel, platform), "yellow" if sel is None else "green"))
    for j in jobs:
        votes = f"  votes={j.assertion_votes}" if j.assertion_votes != 1 else ""
        # name 只在与 scope_id 不同时显示：named scope 二者同为 @scope 值（重复无信息）；未标 scope 时 id 是 uri:line、name 是标题
        name = f" (name={j.scope_name!r})" if j.scope_name != j.scope_id else ""
        # 每个 job 行显示测试目标（ADR 0048 决策 5），紧凑写法 desktop/web、android/app:shop
        jn = root.add(f"job scope={j.scope_id!r}{name} engine={j.engine} target={j.target.as_text()}{votes}")
        for sc in j.scenarios:
            sn = jn.add(f"scenario {sc.id!r}  ({len(sc.steps)} step)")
            for st in sc.steps:
                hint = _dispatch_hint(dispatch, j.scope_id, sc.id, st.index)
                sn.add(Text.assemble(f"[{st.index}] {st.keyword} {st.text}{_arg_hint(st.argument)}",
                                     styled(hint, "yellow" if "⚠" in hint else "green")))
    return root


# 测试目标的产品语言名称（ADR 0049 决策 6；ADR 0039：用户可见文本不带内部指代）——list-deterministic、doctor、plan 的目标核对提示与
# 确定性标注，以及 run / submit 的目标拒绝消息共用这一份。
_DEVICE_LABEL = {"desktop": "桌面", "android": "Android", "ios": "iOS"}
_UI_KIND_LABEL = {"web": "网页", "app": "应用"}
_REQUIRES_LABEL = {"web_context": "需要网页上下文"}


def spaced(label: str) -> str:
    """把名称嵌进中文句子时，拉丁字母开头或结尾处补一个空格（「在 Android 网页上」而不是「在Android 网页上」）；全中文的名称原样。"""
    head = " " if label[:1].isascii() and label[:1].isalnum() else ""
    tail = " " if label[-1:].isascii() and label[-1:].isalnum() else ""
    return f"{head}{label}{tail}"


def target_label(device: str, ui_kind: str) -> str:
    """(device, ui_kind) → 「桌面网页」「Android 应用」这类名称；未知取值原样拼出（自述形态由组合根校验，这里只呈现）。"""
    d = _DEVICE_LABEL.get(device, device)
    k = _UI_KIND_LABEL.get(ui_kind, ui_kind)
    return f"{d}{k}" if device == "desktop" else f"{d} {k}"


def requires_label(requires: list[str]) -> str:
    """前提清单 → 「需要网页上下文」；未知取值按「需要 <取值>」原样显示（ADR 0049 决策 1：CLI 不另立取值集合）。"""
    return "、".join(_REQUIRES_LABEL.get(r, f"需要 {r}") for r in requires)


def targets_label(targets: list[dict], *, with_requires: bool = True, with_session_limit: bool = False) -> str:
    """一组目标条目 → 「桌面网页、Android 网页（需要网页上下文）」；带 max_session_s 的条目按分钟附会话上限（doctor 用）；
    空清单显示「无」（worker 声明不支持任何目标）。"""
    if not targets:
        return "无"
    parts: list[str] = []
    for t in targets:
        names = "、".join(target_label(t["device"], k) for k in t["ui_kinds"])
        notes: list[str] = []
        if with_requires and t.get("requires"):
            notes.append(requires_label(t["requires"]))
        if with_session_limit and t.get("max_session_s") is not None:
            minutes = t["max_session_s"] / 60
            notes.append(f"会话上限 {minutes:.0f} 分钟" if float(minutes).is_integer() else f"会话上限 {minutes:.1f} 分钟")
        parts.append(names + (f"（{'；'.join(notes)}）" if notes else ""))
    return "、".join(parts)


def _dispatch_hint(dispatch: dict | None, scope_id: str, scenario_id: str, step_index: int) -> str:
    """step 的派发预期标注（ADR 0036）：确定性命中/冲突才标，AI 默认不标（噪声控制）。"""
    probe = (dispatch or {}).get((scope_id, scenario_id, step_index))
    if not probe:
        return ""
    if "conflict" in probe:
        return "  ← ⚠ 命中多条确定性模式（实际执行该 step 将 error；请测试开发收紧注册表里的匹配模式）"
    if "keyword_mismatch" in probe:
        kws = " / ".join(probe.get("keywords") or [])
        return f"  ← ⚠ 写法与关键字不符：这条 step 只在 {kws} 下有意义（实际执行该 step 将 error）"
    hint = f"  ← 确定性: {probe.get('description', probe.get('pattern', ''))}"
    if probe.get("requires"):  # 该 scope 目标上的运行期前提（ADR 0049 决策 6）：运行期不满足时这一步记 error、不转 AI
        hint += f"（{requires_label(probe['requires'])}；设备不提供时记为错误）"
    return hint


def _arg_hint(arg) -> str:
    """step 多行参数的轻量标注（文本视图保持紧凑；完整 content/rows 用 --json 看）。
    dataTable → +dataTable(行×列)；docString → +docString(N 行)。"""
    if arg is None:
        return ""
    if arg.kind == "dataTable":
        rows = arg.rows or ()
        cols = len(rows[0]) if rows else 0
        return f"  +dataTable({len(rows)}×{cols})"
    if arg.kind == "docString":
        n = len((arg.content or "").splitlines())
        return f"  +docString({n} 行)"
    return f"  +{arg.kind}"


def device_session_count(jobs: list[Job]) -> int:
    """这次 run 将建立的远程访问会话数（ADR 0048 决策 5 / 0051）：一个设备 scope 一个会话。"""
    return sum(1 for j in jobs if not j.target.is_desktop)


def plan_to_dict(jobs: list[Job], default_engine: str, dispatch: dict | None = None, devices: dict | None = None) -> dict:
    """plan 产出 → 机器可读 dict（--json）。复用 gherkai_core.serialize 的 job 序列化保单一真理源。

    dispatch 非 None 时给每个 step dict 注入 "deterministic" 键（plan 视图字段、非 definition——
    值为 worker 自述的命中结果：null / {"pattern","description"} / {"conflict":[...]} / {"keyword_mismatch","keywords"}，ADR 0036）；
    命中条目在该 scope 目标上带运行期前提时另有 `requires`（字符串数组），无前提省略该键（ADR 0049 决策 6）。
    """
    from gherkai_core.serialize import job_to_dict

    from gherkai_cli.device_selection import selection_to_dict
    job_dicts = []
    for j in jobs:
        d = job_to_dict(j)
        if dispatch is not None:
            for sc_j, sc_d in zip(j.scenarios, d["scenarios"]):
                for st_j, st_d in zip(sc_j.steps, sc_d["steps"]):
                    st_d["deterministic"] = dispatch.get((j.scope_id, sc_j.id, st_j.index))
        job_dicts.append(d)
    return {
        "default_engine": default_engine,
        "job_count": len(jobs),
        "scenario_count": sum(len(j.scenarios) for j in jobs),
        "device_session_count": device_session_count(jobs),  # ADR 0048 决策 5
        # 各平台的设备选择（ADR 0053 决策 4）：只列 jobs 里出现的平台；未指定为 null（run / submit 会拒绝）
        "devices": {platform: selection_to_dict(sel) for platform, sel in (devices or {}).items()},
        "jobs": job_dicts,
    }


# ---- explain：step 级证据视图（ADR 0042 决策四）——判定树骨架 + evidence 合成 ----
# 文档只有一个组装器 `explain_to_dict`：`--json` 直接输出它产的文档，文本形态由 `render_explain_text` 从同一个组装器产的文档渲染。
# 两路分头组装必漂移（run/status 的教训）。两路的差别都在组装器之外给出，不为文本形态往文档里加键：
# - 组装时文本形态只读要展开的 step 的证据（`wants_evidence`，省掉云端不展开的那些 step 的读取），`--json` 全读；
# - 文本形态另收不进文档的输入：展开与预算的选项（`expand_passed` 来自 --all 与 --step，`full` 来自 --full），与运行态里没有认领时刻
#   的 job（`unclaimed`，决定打不打「诊断细节见 worker 日志」）。JSON 的读者从 `status --json` 的 `jobs[].claimed_at` 得到同一事实。
# IO（读 evidence）不在本模块：由调用方注入 `evidence_reader`（前端的 IO 归 __main__，渲染层保持无副作用、可测）。

_NO_RECORD = "无记录（未执行或未上报）"          # 骨架有、判定记录没有的 step / scenario
_THOUGHT_BUDGET = 800                            # 单段推理文本的字符预算（ADR 0042 决策四「文本预算」）
# 补取提示的前半句：只在需要从事件流补取却补不到或不补取时打，后接原因（ADR 0042 决策七）。要补取的 job 状态是 aborted 或 error，
# 状态已在 scope 行与判定行给出，这里不再说状态。前半句只说没有取到的那几项：有判定明细的 job 会话取自明细，只说 step（第一句）；
# 没有判定明细的 job 的会话记录也取自事件流，读不到事件或不补取时连同会话一并说明（第二句），读到了事件、补上了 step 而没有会话记录时
# 只说会话记录（第三句）；后两种情形设备 job 的两个计量键为 null。机读输出的键名 aborted_hint 不随之改动
_ABORTED_PARTIAL_HINT = "无法从事件流补取本 job 已执行 step 的记录与证据"  # 后接原因（ADR 0042 决策七）
_ABORTED_NO_SESSIONS_HINT = "无法从事件流补取本 job 已执行 step 的记录、证据与会话记录"  # 后接原因
_ABORTED_SESSIONS_HINT = "无法从事件流补取本 job 的会话记录"  # 后接原因
_FROM_EVENTS = "（记录取自事件流）"
_UNFINISHED = "未完成"
_EVIDENCE_MISSING_TEXT = {
    "no_ref": "无 AI 证据",
    "unreadable": "AI 证据读不到（文件不在或内容已损坏）",
    "unsupported_schema": "AI 证据的格式版本这个版本的 gherkai 认不出（升级后再看）",
}
# 设备目标上 failed / error 的 step（含确定性与导航 step）都应产 evidence，缺指针即抽取失败（ADR 0042 决策四 / 0051 决策 8）
_DEVICE_EVIDENCE_LOST = "证据缺失（设备目标上这一步应产证据，抽取失败）"
_CONTROLS_BUDGET = 20  # 文本形态默认最多列出的控件条数（--full 全列）


def explain_step_expands(step: dict, *, expand_passed: bool) -> bool:
    """这个 step 要不要展开证据（ADR 0042 决策四）：默认展开 failed / error / skipped，
    `--all` 或显式 `--step` 点名时也展开 passed（调用方把这两种情形归一成 `expand_passed`）。

    **同时兼作「要不要去读 evidence」的判据**（`explain_to_dict` 的 `wants_evidence`）：文本模式下不展开就不读，
    省掉云端逐 step 一次 GetObject 的白下载；`--json` 契约要求全给，那一路不传本谓词。

    **无记录的 step 不经本谓词**：文本侧由 `_add_step` 提前打「无记录（未执行或未上报）」直接返回，
    `explain_to_dict` 的 `st is not None` 守卫也不会把它交给 `wants_evidence`。下面那行只作全函数防御——
    让这个导出的谓词对任意 step dict 都给出正确答案，当前没有调用点能进到那里。
    """
    if step["record_missing"]:
        return False  # 无记录即没有 ref 可读，展不出东西（状态行已说明它未执行/未上报）
    return expand_passed or step["status"] != "passed"


def explain_to_dict(*, run_id: str, status: str | None, results: list[JobResult],
                    evidence_reader, wants_evidence=None,
                    scenario_ids: "set[str] | None" = None, step_index: int | None = None,
                    recovered: "dict | None" = None, recovery_errors: "dict | None" = None,
                    session_sources: "dict[str, str | None]") -> dict:
    """把 JobResult 列表 + evidence 合成 explain 的机读文档（形状即 ADR 0042 决策四的 JSON 形态）。

    **骨架是 job 定义**（`JobResult.job`）而非判定记录：worker 被外部中止时未完成的 scenario 不进 `jobs/*.json`，
    以判定记录为骨架会让这些 step 直接消失（看不出「未执行」与「没这步」的区别）。故逐 scenario / 逐 step 按定义走、
    没有记录的给 `status: null` + `record_missing: true`。

    evidence_reader(report_refs) → `(evidence | None, evidence_missing | None)`：读 kind=evidence 的 ref（IO 在调用方）。
    wants_evidence(step_dict) → bool：None 表示每个有记录的 step 都读（`--json` 契约要求全给）；文本模式传
    `explain_step_expands` 的绑定版，跳过不渲染的 step（见其 docstring）。
    scenario_ids / step_index：`--scenario` / `--step` 的筛选结果（None 表示不筛）；匹配器在前端（它还要出候选清单）。
    recovered：scope_id → 从事件流补取的视图（`project.RecoveredScope`，ADR 0042 决策七），这里只用其中的 scenario：补到的 step 以
    record_source="events" 进文档，scenario 的 status 取事件流里的 scenario_done（没有即 null 并标 unfinished）。会话记录由调用方
    先放进 results 里那一项（`_explain_session_views`），这里与有明细的 job 同样渲染。
    recovery_errors：scope_id → 需要补取却补不到或不补取时的原因（这个 run 记下的 worker 协议版本与本机不同、事件流读不到、事件流里
    没有读到这个 job 的事件、读到的事件里没有会话记录、云端过了事件保留期），落到该 scope 的 aborted_hint。
    session_sources：scope_id → 会话记录与设备计量的来源（`verdict` / `events` / None），随 sessions 进文档为 `sessions_source`。
    必传、results 里每个 scope 都要有一项：来源只有调用方知道（这个 job 有没有判定明细、读到了会话记录没有），这里不设缺省，免得漏传时
    把没有明细的 job 标成取自明细（`_explain_session_views` 给出它）。aborted_hint 的前半句按来源与补取结果给（`_recovery_hint_prefix`）。
    """
    scopes = []
    recovered = recovered or {}
    recovery_errors = recovery_errors or {}
    for jr in results:
        recovery_error = recovery_errors.get(jr.scope_id)
        sessions_source = session_sources[jr.scope_id]
        by_scenario = {sr.scenario_id: sr for sr in jr.scenarios}
        rec_scope = recovered.get(jr.scope_id)
        from_events = {u.scenario_id: u for u in (rec_scope.scenarios if rec_scope is not None else [])}
        # 记录缺口按**整个 job 定义**算、不受 --scenario/--step 影响：has_step_records 与 aborted_hint 说的是这个 job 的事实，
        # 不该随筛选闪烁。
        recorded = {(sr.scenario_id, st.index) for sr in jr.scenarios for st in sr.steps}
        scenarios = []
        for sc in jr.job.scenarios:
            if scenario_ids is not None and sc.id not in scenario_ids:
                continue
            sr = by_scenario.get(sc.id)
            by_index = {st.index: st for st in (sr.steps if sr is not None else ())}
            rec_sc = from_events.get(sc.id) if sr is None else None  # 判定真值里有的 scenario 不再看事件流
            ev_index = {st.index: st for st in rec_sc.steps} if rec_sc is not None else {}
            steps = []
            for sd in sc.steps:
                if step_index is not None and sd.index != step_index:
                    continue
                st = by_index.get(sd.index)
                source = "verdict" if st is not None else ("events" if sd.index in ev_index else None)
                if st is None:
                    st = ev_index.get(sd.index)
                d = {
                    "index": sd.index,
                    "keyword": sd.keyword,
                    "text": sd.text,
                    "status": None if st is None else st.status.value,
                    "votes": ({"yes": st.votes.yes, "total": st.votes.total}
                              if st is not None and st.votes else None),
                    "error_type": None if st is None else st.error_type,
                    "message": None if st is None else st.message,
                    "shortcircuited": bool(st is not None and st.shortcircuited),
                    "duration_ms": None if st is None else st.duration_ms,
                    "report_refs": [] if st is None else [ref_to_dict(rr) for rr in st.report_refs],
                    "record_missing": st is None,
                    "record_source": source,  # verdict：判定真值；events：从事件流补取（ADR 0042 决策七）；无记录为 null
                    "evidence": None,
                    # 无记录的 step 没有任何 ref，故与「有记录但没挂 evidence」同归 no_ref
                    "evidence_missing": "no_ref" if st is None else None,
                }
                if st is not None and (wants_evidence is None or wants_evidence(d)):
                    d["evidence"], d["evidence_missing"] = evidence_reader(st.report_refs)
                steps.append(d)
            scenarios.append({
                "scenario_id": sc.id,
                "name": sc.name,
                # 判定真值没有这条 scenario 时，status 可来自事件流里的 scenario_done（同步 run 在归约前退出的情形）；两处都没有即 null
                "status": (sr.status.value if sr is not None
                           else (rec_sc.status.value if rec_sc is not None and rec_sc.status is not None else None)),
                "unfinished": rec_sc is not None and rec_sc.status is None,  # 事件流里有它的 step 记录、却没有 scenario_done
                "steps": steps,
            })
        if (scenario_ids is not None or step_index is not None) and not scenarios:
            continue  # 筛选生效且本 scope 无一命中：不产空壳 scope（文本与 JSON 规则一致）
        scope_doc = {
            "scope_id": jr.scope_id,
            "engine": jr.engine,
            "status": jr.status.value,
            "error_type": jr.error_type,
            "message": jr.message,
            "session_id": jr.session_id,
            "report_refs": [ref_to_dict(rr) for rr in jr.report_refs],
            # 被中止或出错的 job 的 step 记录（没有判定明细的还有会话记录）正常从事件流补取（ADR 0042 决策七）；只有需要补取却没有取到
            # 时才打这句并带原因。调用方只为需要补取的 job 给出原因
            "aborted_hint": (None if recovery_error is None
                             else f"{_recovery_hint_prefix(sessions_source, rec_scope)}：{recovery_error}"),
            # 「这个 job 有没有任何 step 记录」是 job 的事实、按未筛的判定树算一次——渲染层据此在 scope 节点下给出 job 级判定；
            # 曾在筛后的 scenarios 上重算，--scenario/--step 筛剩无记录 step 时会把有完整记录的 job 误判为零记录。
            "has_step_records": bool(recorded),
            "scenarios": scenarios,
        }
        # 从事件流补到的 step 数同样是 job 级事实、按未筛的补取结果算（曾按筛后文档数：--scenario/--step 筛剩无记录 step 时会把
        # 补回了记录的 job 当成零记录、重新打出「诊断细节见 worker 日志」）
        scope_doc["recovered_steps"] = sum(len(u.steps) for u in from_events.values())
        # 会话记录与计量（ADR 0051 决策 4、7），形状同 run --json 的 jobs[]：sessions[] 桌面 job 有会话记录时也有，计量两键仅设备目标；
        # 带 sessions 的 scope 另标会话与计量的来源（ADR 0042 决策四「JSON 形态」）
        device_keys = _device_keys_for_explain(jr)
        scope_doc.update(device_keys)
        if "sessions" in device_keys:
            scope_doc["sessions_source"] = sessions_source
        url = console_url(jr.session_id)  # 代表会话是 Device Farm 会话 ARN 时给控制台链接（ADR 0051 决策 8）；桌面省键
        if url:
            scope_doc["console_url"] = url
        scopes.append(scope_doc)
    return redact_deep({"run_id": run_id, "status": status, "scopes": scopes})  # 预热地址的令牌与证据里的签名类参数可能出现：整份脱敏（ADR 0035 决策 5）


def _recovery_hint_prefix(sessions_source: "str | None", recovered_scope) -> str:
    """aborted_hint 的前半句（ADR 0042 决策七「explain 的用法」）：会话取自判定明细的只说 step；会话也要从事件流取的，这次补取有结果
    （`recovered_scope` 不为 None：读到了这个 job 的事件、step 已照常补上，只是没有会话记录）只说会话记录，没有结果的连同 step 与会话
    一并说明。只看来源与补取结果这两项结构化的事实，不看原因句。"""
    if sessions_source == "verdict":
        return _ABORTED_PARTIAL_HINT
    return _ABORTED_SESSIONS_HINT if recovered_scope is not None else _ABORTED_NO_SESSIONS_HINT


def _device_keys_for_explain(jr: JobResult) -> dict:
    """explain 一个 scope 的会话与计量键：形状取判定明细的序列化（`job_result_to_dict`，不另写第二份），出现条件只按目标——设备目标恒带
    `sessions` 与两个计量键，计量读不到（没有判定明细、事件流里也没有读到会话记录）时两键为 null、`sessions` 为空数组，不省键也不按 0 计；桌面目标
    只在有会话记录时带 `sessions`（ADR 0042 决策四「JSON 形态」、ADR 0051 决策 7）。"""
    from gherkai_core.project import is_device_job
    from gherkai_core.serialize import job_result_to_dict

    d = job_result_to_dict(jr, include_job=False)
    keys = {k: d[k] for k in ("sessions", "device_observed_s", "device_observed_missing") if k in d}
    if is_device_job(jr.job):
        keys.setdefault("sessions", [])
        keys.setdefault("device_observed_s", None)
        keys.setdefault("device_observed_missing", None)
    return keys


def _ref_line(rr: dict) -> str:
    """产物 ref 一行（与 render_text 的 step/scope 行措辞相同，label 缺省回落 kind）。"""
    return f"report（{rr.get('label') or rr['kind']}）: {rr['ref']}"


def _evidence_ref(step: dict) -> str:
    """该 step 的 evidence ref（截断提示里指给读者的「完整内容在哪」）；没有则空串。"""
    for rr in step["report_refs"]:
        if rr["kind"] == EVIDENCE_REF_KIND:
            return rr["ref"]
    return ""


def _thought_text(thought: str, *, ref: str, full: bool) -> str:
    """一段推理文本（超预算截断，除 --full）。文本形态的 key 一律用 `--json` 的字段名（thought / screenshot /
    message / error，与 vote= / url= 规则一致）——agent 读文本再对 JSON 零翻译；中文只留给整句提示。"""
    text = thought
    if not full and len(text) > _THOUGHT_BUDGET:
        text = text[:_THOUGHT_BUDGET] + f"…（已截断；完整内容见 --json 或 evidence.json：{ref}）"
    head = "thought: "
    return head + text.replace("\n", "\n" + " " * len(head))  # 多行原文的续行对齐到 key 之后（树只在最前加引导线）


def _add_act(parent: TreeNode, act: dict, *, ref: str, full: bool) -> None:
    """一次 AI 调用（evidence 的 act）→ 树节点。

    默认预算：只渲染**最后一个带推理的 frame**（判否理由通常落在末次观察）及其截图，其余 frame 只报个数；
    `--full` 逐 frame 全文。frames 为空是 Nova 出错 act 的正常形态（SDK 不落轨迹 json，ADR 0042 决策一），
    不当异常报——`error:` 那行才是这种 act 的信息所在。
    """
    vote = act.get("vote")
    # vote 用 json 的写法（true/false/null）：null 表示本次调用不是投票调用（Given/When 的动作），与「投否」不同
    bits = [f"act {act.get('index')}", "vote=" + ("null" if vote is None else ("true" if vote else "false"))]
    if act.get("url"):
        bits.append(f"url={act['url']}")
    an = parent.add("  ".join(bits))
    if act.get("error"):
        an.add(f"error: {_one_line(act['error'])}")
    frames = act.get("frames") or []
    if full:
        for j, fr in enumerate(frames):
            url = fr.get("url")
            fn = an.add(f"frame {j}" + (f"  url={url}" if url else ""))
            if fr.get("thought"):
                fn.add(_thought_text(fr["thought"], ref=ref, full=True))
            if fr.get("screenshot"):
                fn.add(styled(f"screenshot: {fr['screenshot']}", DIM))
        return
    last = next((i for i in range(len(frames) - 1, -1, -1) if frames[i].get("thought")), None)
    if last is not None:
        an.add(_thought_text(frames[last]["thought"], ref=ref, full=False))
        if frames[last].get("screenshot"):
            an.add(styled(f"screenshot: {frames[last]['screenshot']}", DIM))
    omitted = len(frames) - (0 if last is None else 1)
    if omitted > 0:
        an.add(styled(f"其余 {omitted} 个 frame 已省略（--full 查看）", DIM))


def _add_device_evidence(stn: TreeNode, ev: dict, *, full: bool) -> None:
    """设备 evidence 的加键（ADR 0051 决策 8 / 0042 决策一）→ 树节点，key 一律用 JSON 字段名（文本与 --json 零翻译）。
    step_kind 不是 ai 时点明（没有 act 是正常形态，不是抽取丢了）；顶层 url 取不到时给 url_missing 的原因；controls 默认只列
    前若干条（--full 全列），采集失败给 controls_missing；page_source 只给地址、截断时标出。桌面 evidence 没有这些键，整段不出现。"""
    kind = ev.get("step_kind")
    if kind and kind != "ai":
        stn.add(f"step_kind: {kind}")
    if "url" in ev or "url_missing" in ev:
        if ev.get("url"):
            stn.add(f"url: {ev['url']}")
        elif ev.get("url_missing"):
            stn.add(f"url: null  (url_missing: {ev['url_missing']})")
    if "controls" in ev or "controls_missing" in ev:
        controls = ev.get("controls")
        if isinstance(controls, dict):
            items = controls.get("items") or []
            head = f"controls: items={len(items)}  total={_jv(controls.get('total'))}  truncated={_jv(bool(controls.get('truncated')))}"
            cn = stn.add(head)
            shown = items if full else items[:_CONTROLS_BUDGET]
            for it in shown:
                bits = [f"{k}={it[k]}" for k in ("type", "id", "text", "a11y_id") if it.get(k) not in (None, "")]
                cn.add("  ".join(bits) if bits else "（空项）")
            if len(items) > len(shown):
                cn.add(styled(f"其余 {len(items) - len(shown)} 项已省略（--full 查看）", DIM))
        elif ev.get("controls_missing"):
            stn.add(f"controls: null  (controls_missing: {ev['controls_missing']})")
    if ev.get("page_source"):
        tail = "  (page_source_truncated: true)" if ev.get("page_source_truncated") else ""
        stn.add(styled(f"page_source: {ev['page_source']}{tail}", DIM))


def _add_step(parent: TreeNode, step: dict, *, expand_passed: bool, full: bool, device: bool = False) -> None:
    """一个 step → 树节点：状态行（+ 投票 / 归因 / 时长 / 短路旁注），下挂原因行，展开时再挂证据。"""
    head = f"step {step['index']}  {step['keyword']} {step['text']}"
    if step["record_missing"]:
        parent.add(Text.assemble(head, "  ", styled(_NO_RECORD, "yellow")))
        return
    bits = []
    if step["votes"]:
        bits.append(f"votes {step['votes']['yes']}/{step['votes']['total']}")
    # 归因只在 error 步显示：断言没过的归因恒是「断言未过」、原因行已说清，再打一遍只是噪声
    if step["status"] == "error" and step["error_type"]:
        bits.append(f"({step['error_type']})")
    if step["duration_ms"] is not None:
        bits.append(f"({_ms(step['duration_ms'])})")
    n = _step_note(step["status"], step["shortcircuited"])
    if n:
        bits.append(n)
    if step.get("record_source") == "events":
        bits.append(_FROM_EVENTS)
    stn = parent.add(Text.assemble(head, "  ", status_text(step["status"]), ("  " + "  ".join(bits)) if bits else ""))
    if step["message"]:
        stn.add(f"message: {_one_line(step['message'])}")
    if not explain_step_expands(step, expand_passed=expand_passed):
        return
    ev = step["evidence"]
    if ev is None:
        miss = step["evidence_missing"]
        # 没执行的 step（被短路，或 scope 级 error 后合成的 skipped）不打「无 AI 证据」：状态行的旁注已说明，再说一遍是废话
        if miss and not (miss == "no_ref" and (step["shortcircuited"] or step["status"] == "skipped")):
            if miss == "no_ref" and device and step["status"] in ("failed", "error"):
                # 设备目标上 failed / error 的 step 不论种类都应产 evidence：缺指针是抽取失败，不是「本就不产」
                stn.add(_DEVICE_EVIDENCE_LOST)
            else:
                stn.add(_EVIDENCE_MISSING_TEXT.get(miss, _EVIDENCE_MISSING_TEXT["no_ref"]))
        # 兜底指针：证据缺了，把该 step 的其它产物 ref 列出来，让人还有地方看（ADR 0042 决策四「文本预算」末条）
        for rr in step["report_refs"]:
            stn.add(styled(_ref_line(rr), DIM))
        return
    ref = _evidence_ref(step)
    _add_device_evidence(stn, ev, full=full)  # 设备 evidence 的加键（桌面 evidence 无这些键，整段不出现）
    for act in ev.get("acts") or []:
        _add_act(stn, act, ref=ref, full=full)


def _jv(v) -> str:
    """explain 文本里的标量值按 JSON 写法（null / true / false），与 --json 零翻译。"""
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def _explain_session_lines(sc: dict) -> list[str]:
    """explain 文档里一个 scope 的设备表头与会话摘要（ADR 0051 决策 7、8）。文本 key 一律用 JSON 字段名（ADR 0042 决策四
    「文本 key = JSON 字段名」，agent 读文本再对 --json 零翻译）：device 取代表会话那条、console_url、两个计量键、sessions 逐项带
    origin / release / observed_s；会话与计量取自事件流时另起一行 `sessions_source: events`（与 step 行尾「记录取自事件流」同理，只标补取
    来的）。run 的人读文本（session_lines / device_header_lines）才用中文整句。"""
    lines: list[str] = []
    sessions = sc.get("sessions") or []
    device = representative_device([_SessionView(s) for s in sessions], sc.get("session_id"))
    if device:
        lines.append("device: " + "  ".join(f"{k}={device[k]}" for k in ("platform", "model", "osVersion", "unit") if device.get(k)))
    if sc.get("console_url"):
        lines.append(f"console_url: {sc['console_url']}")
    if "device_observed_s" in sc or "device_observed_missing" in sc:
        lines.append(f"device_observed_s: {_jv(sc.get('device_observed_s'))}  device_observed_missing: {_jv(sc.get('device_observed_missing'))}")
    if sessions:
        lines.append("sessions: " + "、".join(
            f"{s['name']} (origin={s['origin']}, release={_jv(s.get('release'))}, observed_s={_jv(s.get('observed_s'))})" for s in sessions))
    if sc.get("sessions_source") == "events":
        lines.append("sessions_source: events")
    return lines


def render_explain_text(doc: dict, *, expand_passed: bool = False, full: bool = False,
                        unclaimed: "frozenset[str]" = frozenset()) -> str:
    """explain 的人与 agent 可读文本（`explain_to_dict` 的文档渲染为树形摘要，节点文字依 ADR 0042 决策四「文本形态」，树形渲染见 ADR 0047）。

    文本是「一次读进上下文的摘要」而非 evidence 全文转写，故默认带预算（见 `_add_act`）；`--full` 关掉预算。
    `unclaimed` 是运行态里没有认领时刻的 job（没有启动过 worker），它们不打「诊断细节见 worker 日志」（ADR 0042 决策四「记录缺口的两种
    情形」条）：认领时刻在运行态里、不进 explain 的文档，由调用方给出。
    """
    return render_tree(explain_tree(doc, expand_passed=expand_passed, full=full, unclaimed=unclaimed))


def explain_tree(doc: dict, *, expand_passed: bool = False, full: bool = False,
                 unclaimed: "frozenset[str]" = frozenset()) -> TreeNode:
    """explain 文本形态的树（`render_explain_text` 的结构）。"""
    root = TreeNode(Text.assemble(f"run {doc['run_id']}  status=", status_text(doc["status"])))
    for sc in doc["scopes"]:
        sess = f"  session={sc['session_id']}" if sc["session_id"] else ""
        scn = root.add(Text.assemble(f"scope {sc['scope_id']}  engine={sc['engine']}  status=", status_text(sc["status"]), sess))
        for rr in sc["report_refs"]:
            scn.add(styled(_ref_line(rr), DIM))
        # 设备 job 按计量两键判：它们只按目标是否含设备出现（ADR 0051 决策 7）；sessions[] 不能作判据，桌面 job 也可带会话记录（决策 4）
        device = "device_observed_s" in sc or "device_observed_missing" in sc
        for line in _explain_session_lines(sc):  # 设备表头与会话摘要（ADR 0051 决策 7、8），文本 key 用 JSON 字段名
            scn.add(line)
        # 判定行（ADR 0042 决策四）：job 判 error 或 aborted 时总打一行「判定：status (error_type: message)」，与有无 step 记录、
        # 有无 error_type 无关。这两种 job 的说明里带着读者要自己处理的原因与提示（事件流截断的原因与核对提示、未确认停止的会话的
        # 释放提示），有 step 记录时不打判定行就看不到；全部 scenario 都是合成记录的设备 job（如 precheck_failed）也靠它显示原因，
        # 合成 step 上「原因见 job 判定」才落到实处。其余状态的 job 只在一条 step 记录都没有时打（worker 没起来、起来就被终止，或
        # 没有启动过），免得读者在一片「无记录」里找不到原因。has_step_records 是 job 级事实（explain_to_dict 按未筛判定树算），
        # 不在筛后的 steps 上重算。
        if sc["status"] in ("error", "aborted") or not sc["has_step_records"]:
            why = ""
            if sc["error_type"]:
                # 空 message 不留吊着的冒号（与 run_tree 和报告页判法一致）
                why = f"  ({sc['error_type']}: {sc['message']})" if sc["message"] else f"  ({sc['error_type']})"
            elif sc["message"]:
                why = f"  ({sc['message']})"
            scn.add(f"判定：{sc['status']}{why}")
        if not sc["has_step_records"] and not sc.get("recovered_steps") and sc["scope_id"] not in unclaimed:
            # 判定明细与事件流都没给出任何 step 时才指去看日志；没有认领时刻的 job 没有启动过 worker，只给状态与说明（上面的判定行）
            scn.add("诊断细节见 worker 日志")
        if sc["aborted_hint"]:
            scn.add(sc["aborted_hint"])
        for scen in sc["scenarios"]:
            scen_n = scn.add(Text.assemble(f"scenario {scen['scenario_id']}  {scen['name']}  ",
                                           status_text(scen["status"]) if scen["status"]
                                           else styled(_UNFINISHED if scen.get("unfinished") else _NO_RECORD, "yellow")))
            for step in scen["steps"]:
                _add_step(scen_n, step, expand_passed=expand_passed, full=full, device=device)
    return root


# to_dict 已移入 gherkai_core.serialize（单一真理源，cli 与 manifest 共用），从那里 re-export。
__all__ = ["progress_line", "format_event", "render_text", "render_run_state", "render_plan_text", "plan_to_dict", "to_dict",
           "explain_to_dict", "render_explain_text", "explain_step_expands"]
