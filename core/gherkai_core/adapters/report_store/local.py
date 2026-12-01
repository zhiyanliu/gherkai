"""LocalReportStore（ADR 0027）：把一次 run 的报告产物归集成本地一份自包含目录。

产出 <report_root>/<run_id>/{manifest.json, index.html}：
- manifest.json 是薄信封（schema_version/run_id/created_at）+ report_index（扁平投影，便于 CI/WebUI 遍历）。
  **不内嵌 result 真值副本**——靠 run_id 软引用那次 run：状态在 RunStore 的运行态里，scenario 与 step 的判定明细在 ResultStore
  里、由运行态点名（report 是纯派生视图、可删、可从记录重建、永不作判定源；ADR 0027「manifest.json 形态」与「职责边界」段，
  ADR 0016「三层切分」）。
- index.html 是最小人可导航入口：每条报告产物一行链接（引擎原生产物 + gherkai 自有 schema 的 step 级 evidence），点开看**原样**文件。
  摘要与判定明细树取 write 收到的 RunResult（由记录组装：状态取运行态，有判定明细的 job 附上明细）。

不透明搬运（ADR 0027）：对 ReportRef 只「算一个链接」，绝不解析/重写/抽内容、不按 kind 分支。
href 是 core 自算的导航链接（不受不透明铁律约束，铁律圈的是 ref）：local 按 ref 取回的本机路径分支——落在 run 树内的是相对
run 目录、按 URL 规则做百分号编码的路径（目录可整体搬走、链接不断），落在树外的是 resolve() 之后的路径经百分号编码的 file:// 绝对
地址，带 scheme 的（s3://、https://…）原样等于 ref；以 `file://` 开头或不带 scheme、却取不回本机绝对路径的（`file://[`、
`file://host/x`、相对的裸路径、空串）生成不了链接，href 为 null，入口页按文本显示这条引用（ADR 0027「href 相对化」节）；ref 永远
原样保留、不改写。
（产物拷贝式 materialize 已否决——见 ADR 0027「被拒方案」；自包含由 href 相对化零成本达成。）

无重型依赖：index.html 纯 Python 字符串拼装 + html.escape，单文件、零外链 JS/CSS
（对齐 core 薄编排层定位）。
"""
from __future__ import annotations

import html
import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Callable
from urllib.parse import quote_from_bytes

from gherkai_core.device_session import console_url, device_label, representative_device
from gherkai_core.adapters._atomic import atomic_write_json, atomic_write_text
from gherkai_core.model import ReportRef, ResourceUri, RunResult
from gherkai_core.project import claimed_without_detail, is_device_job

SCHEMA_VERSION = 1

# 执行中被结束写结束的设备 job 在报告里那一行的说明（ADR 0051 决策 7）：报告在 run 结束时生成一次、不重写，也不读事件。那时这个 job 在用的
# 会话（有的话）还没有确认停止，它的关闭事件要等 worker 被停下、收尾时才写入；获取设备期间被替换的会话在此之前已经关闭，但报告不读事件，
# 同样没有它们的记录。所以 job 的占用时长只能之后经 explain 从事件流取。两个后端都成立的说法：本机执行进程已退出时，在用会话的关闭事件
# 不会落进事件库，explain 对这个会话只能给出未确认停止与核对提示，所以这里不承诺 explain 一定给出占用时长，只指向它与设备控制台。
DEVICE_METERING_NOT_RECORDED = ("这个 job 在执行中被结束，会话是否已停止与设备占用时长都没有记录：可以用 gherkai explain 查看它的会话，"
                                "未确认停止的会话可能仍在计费，请到设备控制台核对")


def _report_refs_in_index_order(result: RunResult) -> Iterator[tuple[str, str | None, int | None, str, ReportRef]]:
    """result 里各 job 判定明细树上的全部 ReportRef，按 report_index 的次序给出 (scope_id, scenario_id, step_index, engine, ref)。
    report_index 的投影与入口页取回引用原文（生成不了链接的那几条按文本显示）共用这一次遍历，两处的序号因此一致。"""
    for jr in result.details:
        for rr in jr.report_refs:  # scope 级（Midscene report / Nova session summary / 设备 device_session）
            yield jr.scope_id, None, None, jr.engine, rr
        for sr in jr.scenarios:
            for rr in sr.report_refs:  # scenario 级（当前引擎均不填，留作扩展）
                yield jr.scope_id, sr.scenario_id, None, jr.engine, rr
            for st in sr.steps:
                for rr in st.report_refs:  # step 级（Nova trajectory 与两引擎的 evidence）
                    yield jr.scope_id, sr.scenario_id, st.index, jr.engine, rr


def collect_report_index(result: RunResult, *, make_href: Callable[[ReportRef], str | None]) -> list[dict]:
    """遍历 result 里各 job 的判定明细树，把每个 ReportRef 投影成一条扁平 index 项（三级，ADR 0027）——**local/s3 共享的单一真理源**。
    由结束写结束的 job 没有判定明细，也就没有产物。

    粒度由 scenario_id/step_index 是否为 None 表达：都为 None 即 scope 级；仅 step_index 为 None 即 scenario 级；
    两者都非 None 即 step 级（Nova trajectory、两引擎 evidence；同 scenario 多条靠 step_index 区分）。
    遍历顺序（按运行定义的次序，每 job：scope 级 report_refs → 各 scenario 级 → 各 step 级）两 adapter 必须一致，故抽此共享函数。

    href（导航链接）由 make_href(rr) 回调注入：Local 按取回的本机路径分支（树内是编码之后的相对路径，树外是 resolve() 之后编码的
    file:// 绝对地址，带 scheme 的等于 ref，见 `_relative_href`）；S3 版等于 ref（`identity_href`）。两者生成不了链接时都给 None，
    写进 manifest 是 null，与 scenario_id、step_index 的缺值同一种写法；入口页对这一条按文本显示引用原文。
    **注意**：投影只产 href（导航用），不产 ref——原始 ref 的权威落盘处是 jobs/*.json（ResultStore 判定真值）
    与内存 RunResult，manifest（派生视图）不留 ref（无人读 + href 相对后 ref 会成绝对泄漏，ADR 0027）。
    """
    return [{
        "scope_id": scope_id,
        "scenario_id": scenario_id,
        "step_index": step_index,  # 为 None 即 scope/scenario 级；非 None 即 step 级（同 scenario 多条 step 级产物靠它区分）
        "engine": engine,
        "kind": rr.kind,
        "href": make_href(rr),    # 导航用链接（Local 相对化；S3 等于 ref；生成不了链接时为 None）；原始 ref 不进 manifest
        "label": rr.label,
    } for scope_id, scenario_id, step_index, engine, rr in _report_refs_in_index_order(result)]


class LocalReportStore:
    """ReportStore 的本地文件实现（组合根注入；S3 版只换落点/链接前缀）。"""

    def __init__(self, report_root: str | Path) -> None:
        self._root = Path(report_root)

    def write(self, run_id: str, result: RunResult, *, created_at: str = "") -> ResourceUri:
        """归集出 <root>/<run_id>/{manifest.json, index.html}，返回 index.html 的 file:// ResourceUri。

        返回 file:// URI（而非裸 Path）以对齐 ReportStore 契约：与 S3 adapter（同包 `s3.py`）的 s3:// 返回结构相同（ADR 0027）。
        resolve() 成绝对路径再 as_uri()——as_uri 要求绝对路径，而 cli 默认 report_dir 是相对的（"reports"）。
        """
        run_dir = self._root / run_id
        run_dir.mkdir(parents=True, exist_ok=True)

        # 扁平投影 report_index：从 result 树一次遍历（result 已含全部 report_refs，不逐条 append）。
        # href 把 run 树内的本机产物相对化（目录可整体搬走、链接不断，ADR 0027）；不拷贝产物。
        index_entries = self._collect(result, run_dir)

        # manifest 是**纯派生导航视图**（ADR 0027）：不内嵌 result 真值副本——靠 run_id 软引用那次 run。
        # 运行态与身份由 RunStore（local 的 run_meta.json + run_state.json 或 DynamoDBRunStore 的两 item）持有，run 与各 job 的状态以
        # 运行态为准；scenario 与 step 的判定明细由 ResultStore（local 的 jobs/ 或 S3ResultStore 里同样布局的键）持有，每个 job 用哪一份
        # 由运行态点名（ADR 0016「三层切分」；ADR 0030 决定三「点名」条与「状态的权威是运行态」条）。所以 RunReport 是纯派生品（可删、
        # 可从记录重建、永不作判定源），没有真值冗余与一致性风险。CI 要判定，用 run_id 读运行态（`status --json`）。
        manifest = {
            "schema_version": SCHEMA_VERSION,
            "run_id": run_id,        # 软引用那次 run（运行态与被点名的判定明细都按此 id 取）
            "created_at": created_at,
            "report_index": index_entries,
        }
        # 两个文件都**原子写**（tmp+rename，见 `gherkai_core.adapters._atomic`）：报告写在 run 级终态写成之后，读到终态的
        # 人/CI 会立刻来读——非原子写会让读者撞上 truncate 窗口、读到空 manifest / 空白页。
        atomic_write_json(run_dir / "manifest.json", manifest)

        # index.html 摘要直接用内存 result（不从 manifest 取——manifest 已不含 result）
        index_path = run_dir / "index.html"
        atomic_write_text(index_path, render_index_html(manifest, result))
        return ResourceUri(index_path.resolve().as_uri())

    def preflight(self) -> None:
        """探活 no-op（`ports.Preflight`，不在端口上，ADR 0030 决定七）：本地文件后端无「桶不存在」问题，目录随写随建。"""

    def _collect(self, result: RunResult, run_dir: Path) -> list[dict]:
        """遍历 result 树投影 report_index（复用共享 collect_report_index）。

        make_href（`_relative_href`）：落在 run 树内的本地产物给相对 index.html 所在 run_dir 的路径（编码之后，目录可整体搬走、链接
        不断）；落在树外的给 resolve() 之后编码的 file:// 绝对地址（该条不可移植）；带 scheme 的（s3/https…）给 ref 本身；生成
        不了链接的给 None。ref 全程不改写（不透明铁律圈的是 ref、不是 href，ADR 0027）。（S3ReportStore 传 `identity_href`：href
        等于 ref，见 s3.py。）

        run_dir.resolve() 循环外算一次（run 期间不变）——避免逐 ref 重复同一系统调用。
        """
        resolved_run_dir = run_dir.resolve()
        return collect_report_index(result, make_href=lambda rr: _relative_href(rr.ref, resolved_run_dir))


def _relative_href(ref: str, resolved_run_dir: Path) -> str | None:
    """一条 ref 的导航链接（ADR 0027「href 相对化」节）。**只按 scheme 分支、绝不按 kind 分支**：

    - 取不回本机路径（`local_path_from_uri` 返回 None）：带 scheme 的（s3、https、`FILE:` 这类不是 worker 写法的…）原样返回 ref；
      以 `file://` 开头或不带 scheme 的（`file://[`、`file://host/x`、`file://rel`、相对的裸路径、空串）返回 None，生成不了链接。
      后一类的链接只能由取回的本机路径生成（ADR 0027「href 相对化」节「只按 scheme 分支」条），取不回时把 ref 原样当作链接，浏览器
      打开的是另一个位置（相对的串按入口页所在目录解析，`file://host/x` 指向别的主机），或解析不出、点开回到入口页自身。
    - 取回的路径 resolve() 之后落在 run_dir 树内：返回相对 run_dir（index.html 所在目录）的 POSIX 路径，按文件系统编码取字节、除 `/`
      之外按 URL 的规则做百分号编码。路径里的 `#`、`?`、`%` 与第一段里的 `:` 因此不改变链接指向的文件（浏览器会把第一段里的 `:`
      当作 scheme 的结尾）。两侧都 resolve：防 macOS /tmp↔/private/tmp 等 symlink 让 relative_to 误判成树外（resolved_run_dir
      已由调用方 resolve）。
    - 落在树外（worker 没有收到落点的环境变量，产物落进了 SDK 的临时目录）：返回 resolve() 之后的路径的 `Path.as_uri()`，即百分号
      编码之后的 file:// 绝对地址（该条不可移植）。用 resolve() 之后的路径，是因为读取（`compose.read_resource`）由文件系统先跟随
      符号链接、再处理 `..`，而 URL 先按字面消去 `..`：取回的路径里有「符号链接/..」时，用原样的路径生成的链接指向另一个文件。
    - resolve() 抛 ValueError、OSError（路径里有 NUL 等）：返回取回的路径的 `Path.as_uri()`。取回的路径恒为绝对路径，as_uri 不会因
      相对路径抛错。

    不抛错的范围：能按 UTF-8 编码的字符串都得到一条链接或 None（ADR 0027「解析不出的 `ref` 不抛错」条）；进到这里的 ref 都已过协议
    核对，字符串能按 UTF-8 编码由它保证（ADR 0024「事件的读法」条第 13 项）。解释器解码非 UTF-8 字节时留下的代理码元（U+DC80 到
    U+DCFF）在树内与树外两支里都按原来的字节编码，同样得到链接。别的代理码元（如 U+D800）在 resolve 与 as_uri 里编码失败、抛
    UnicodeEncodeError，这里不另行接住：带着它的 ref 按 UTF-8 写进判定明细与报告时同样失败。
    """
    local = local_path_from_uri(ref)
    if local is None:
        return None if _linked_by_local_path(ref) else ref
    try:
        resolved = local.resolve()
    except (ValueError, OSError):
        return local.as_uri()
    try:
        rel = resolved.relative_to(resolved_run_dir)
    except ValueError:
        return resolved.as_uri()
    return quote_from_bytes(os.fsencode(rel.as_posix()), safe="/")


def identity_href(ref: str) -> str | None:
    """云端报告的导航链接（`S3ReportStore` 用，ADR 0027「href 相对化」节 cloud 一条）：等于 ref；生成不了链接的判据与本机同一条
    （同一个 ref 在两种后端的报告里同样按文本显示）：以 `file://` 开头或不带 scheme、却取不回本机绝对路径的 ref（`file://[`、相对的
    裸路径、空串）返回 None。"""
    if local_path_from_uri(ref) is None and _linked_by_local_path(ref):
        return None
    return ref


# URI 的 scheme（RFC 3986 第 3.1 节：字母开头，之后是字母、数字、`+`、`-`、`.`，以冒号结束）
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")


def _linked_by_local_path(ref: str) -> bool:
    """ref 的链接只能由取回的本机路径生成：以 worker 写本机产物的 `file://` 开头，或不带 scheme（裸路径，ADR 0027「href 相对化」节
    「只按 scheme 分支」条）。带 scheme 的（`s3:`、`https:`，以及不是这种写法的 `FILE:`、`file:/x`，与 `local_path_from_uri` 的认定
    一致）不在其内，链接等于 ref。"""
    return ref.startswith(_FILE_PREFIX) or _SCHEME.match(ref) is None


# worker 写本机产物引用的开头，之后原样接本机的绝对路径（ADR 0024「事件的读法」条第 8 项）
_FILE_PREFIX = "file://"


def local_path_from_uri(ref: str) -> Path | None:
    """ref 指向本机文件时返回取回的路径，否则返回 None；只做字符串运算，对任何字符串都不抛错。

    **公开小工具**（本模块 href 相对化之外的第二个消费者：`compose.read_resource` 读自有 schema 的产物，ADR 0042 决策四「数据来源」
    段）——从 ref 取回本机路径的写法只此一份，别处不另写。对 ReportRef 的不透明搬运铁律（ADR 0027）不受影响：本函数只算路径、不读
    内容、不按 kind 分支。

    只认 worker 的写法（ADR 0024「事件的读法」条第 8 项）：两个 worker 都把 `file://` 与原样的本机路径直接相接，路径里可以有 `#`、
    `?`、`%` 一类字符，所以精确小写的 `file://` 开头去掉、余下原样当作路径，不按 URI 拆分与解码；没有这个开头的串原样当作路径。协议
    只核 ref 是字符串，它不一定是合法的 URI。两种写法取回的路径都须是绝对路径，不以 `/` 开头的返回 None：`file://host/x`、
    `file://localhost/x`、`file://rel`、相对的裸路径、空串不当作本机文件，不对本进程的当前目录解析——worker 的当前目录与读引用的一方
    不同，解析出的会是别的文件。别的 scheme（`s3://`、`https://`、`FILE://`…）以字母开头，也由这一条返回 None。

    core 自己产出、给人点开的地址（如 `LocalReportStore.write` 的返回值）用 `Path.as_uri()` 做了百分号编码，不是这种写法，也不经本函数
    读回。
    """
    path = ref[len(_FILE_PREFIX):] if ref.startswith(_FILE_PREFIX) else ref
    return Path(path) if path.startswith("/") else None


# ---- index.html 渲染（纯字符串，无模板引擎；按 kind 不分支，只回显）----

# 终态判定色 + core 派生态/前置态色（ADR 0031 touch point）：每态各配可区分的视觉，否则新态全走兜底灰
# #57606a，aborted（severity 最高、最该被看）会与 error/兜底混淆。
_STATUS_COLOR = {
    "passed": "#1a7f37",   # 绿
    "failed": "#cf222e",   # 红
    "error": "#9a6700",    # 琥珀
    "skipped": "#8c959f",  # 弱化灰（没执行、最该被无视；须与兜底 #57606a 可分）
    "aborted": "#8250df",  # 紫（有现场、最该被看；与 error 琥珀 + 兜底灰都可区分）
    "pending": "#0969da",  # 蓝（进行中前置态；当前到不了 report，为未来 RunState 视图兜底）
    "running": "#0969da",  # 蓝（进行中）
}


def _fmt_ms(ms: float | None) -> str:
    return f"{ms / 1000:.1f}s" if ms is not None else "?"


def _reason_html(error_type: str | None, message: str | None) -> str:
    """渲染一行的「原因」片段——job 行与 step 行共用同一份，**别再造第三种样式**。

    两分支口径同 render_text（有分类 → err 红字带分类 `error_type: message`；无分类 → 中性 note；空 message
    两侧规则一致——只显分类、不留吊着的冒号，`gherkai_cli.render` 的 job 行与此处一致）；
    被中止的 job（aborted）error_type 恒 None、原因只在明细的 message，由结束写结束的 job（skipped / aborted）没有明细、原因是运行态
    里的 job 级说明，都没有分类 → 用中性 note 色显出来，不复用 err 红（ADR 0031 决定一，及决定三「结束写」小节（说明按来路取）；
    ADR 0031 决定二：颜色跟 status 走，别把未运行染成出错）。step 级失败原因原文
    （ADR 0042 决策三）走同一函数，故两处样式不再靠人肉同步（曾各抄一份、空 message 的处置已分叉过）。
    """
    esc = html.escape
    if error_type:
        tail = f": {esc(message)}" if message else ""  # message 空 → 只显分类，不留吊着的冒号
        return f' <span class="err">{esc(error_type)}{tail}</span>'
    if message:
        return f' <span class="note">{esc(message)}</span>'
    return ""


def _ref_html(href: str | None, anchor: str, raw_ref: str) -> str:
    """产物列表里一条的链接部分：有链接时是指向 href 的 `<a>`；生成不了链接时（href 为 None）按文本显示锚文本与引用原文。"""
    esc = html.escape
    if href is not None:
        return f'<a href="{esc(href)}">{esc(anchor)}</a>'
    if raw_ref == "":
        return f'{esc(anchor)} <span class="note">（引用为空，没有生成链接）</span>'
    return f'{esc(anchor)} <code>{esc(raw_ref)}</code> <span class="note">（不是本机文件的绝对路径，没有生成链接）</span>'


def render_index_html(manifest: dict, result: RunResult) -> str:
    """渲染入口页——**local/s3 共享的渲染真理源**（公开名：同包 `s3.py` 是第二个消费者，两 adapter 出一致的入口页）。

    manifest 提供 run_id/created_at/report_index；result（write 收到的 RunResult，由记录组装）提供状态、判定明细与摘要。

    两块内容（ADR 0027「index.html 形态」）：
    ① 判定明细（job→scenario→step，status/时长/sessionId）——从 result 渲染，让纯确定性 run（无原生产物）也一眼看懂结果（本页只是
       人看视图，状态以运行态为准）。各 job 与 run 的状态取运行态；有判定明细的 job 按运行定义的次序在前、各有一棵树；由结束写结束的
       job 没有判定明细，按运行定义的次序排在后面，只显示运行态里的状态与 job 级说明。run 级说明在顶部摘要里。
    ② 报告产物导航——report_index 的扁平投影，链接指向引擎原样产物与 gherkai 自有的 step 级 evidence（本页对二者都只
       链接、不解析内容；evidence 的解引用只在 CLI explain，ADR 0042 决策五）。
    """
    esc = html.escape
    run_id = manifest["run_id"]
    status = result.status.value
    color = _STATUS_COLOR.get(status, "#57606a")
    detailed = [o for o in result.jobs if o.detail is not None]  # 有判定明细的 job，按运行定义的次序
    without_detail = [o for o in result.jobs if o.detail is None]  # 由结束写结束的 job

    # 判定明细树 ↔ 原生产物列表的**结构关联**（锚点双向链接）：产物列表是平铺的，但判定明细树有 job→scenario→
    # step 层级；用锚点把每条产物和它所属的树节点互相链上，读者点 📎 从树跳到产物、点 ↑ 从产物跳回树节点。
    # 关联键是产物挂载层级的 (scope_id, scenario_id, step_index) 三元组（None 表该级为止，对齐 report_index 投影）。
    # node_anchor：把三元组编成 html-safe 的稳定 id（不含任意 UTF-8——scope_id 可能是中文/带 : 的路径，直接进
    # id/#fragment 容易出问题，故用层级前缀 + 在 report_index 里的序号，纯 ASCII、稳定、两边一致）。
    def _node_anchor(scope_id: str, scenario_id, step_index) -> str:
        # 用该节点在有明细的 job 里的位置编号（job i / scenario j / step k），纯 ASCII、确定性、树与列表共用同一算法。
        ji = _job_pos.get(scope_id)
        if ji is None:
            return ""
        if scenario_id is None:
            return f"node-j{ji}"
        si = _scen_pos.get((scope_id, scenario_id))
        if si is None:
            return ""
        if step_index is None:
            return f"node-j{ji}-s{si}"
        return f"node-j{ji}-s{si}-t{step_index}"

    _job_pos = {o.scope_id: i for i, o in enumerate(detailed)}
    _scen_pos: dict[tuple, int] = {}
    for o in detailed:
        for j, sr in enumerate(o.detail.scenarios):
            _scen_pos[(o.scope_id, sr.scenario_id)] = j

    # 每个树节点挂了哪些产物（按 report_index 序号）：树里据此渲染 📎（可多个）链到列表锚点 ref-{seq}。
    _node_refs: dict[str, list[int]] = {}
    for seq, e in enumerate(manifest["report_index"]):
        a = _node_anchor(e["scope_id"], e.get("scenario_id"), e.get("step_index"))
        if a:
            _node_refs.setdefault(a, []).append(seq)

    def _paperclips(anchor: str) -> str:
        # 树节点行尾的 📎 角标：链到该节点在产物列表里的条目（多个产物 → 📎×N，链到首个）。
        seqs = _node_refs.get(anchor)
        if not seqs:
            return ""
        n = f"×{len(seqs)}" if len(seqs) > 1 else ""
        return f' <a class="clip" href="#ref-{seqs[0]}" title="{len(seqs)} 个报告产物">📎{n}</a>'

    dur_s = _fmt_ms(result.duration_ms)
    cost_bits = []
    if result.total_tokens is not None:
        cost_bits.append(f"{result.total_tokens} tokens")
    if result.total_time_worked_s is not None:
        cost_bits.append(f"{result.total_time_worked_s:.1f}s agent-time")
    cost = " · ".join(cost_bits) if cost_bits else "—"

    # ① 判定明细：job → scenario → step 树（job 的状态取运行态，树取判定明细）
    def _dot(st: str) -> str:
        return f'<span class="dot" style="background:{_STATUS_COLOR.get(st, "#57606a")}"></span>'

    job_blocks = []
    for o in detailed:
        jr = o.detail
        state_word = o.state.status.value  # job 的状态取运行态
        jbits = []
        if jr.total_tokens is not None:
            jbits.append(f"{jr.total_tokens} tokens")
        if jr.total_time_worked_s is not None:
            jbits.append(f"{jr.total_time_worked_s:.1f}s agent-time")
        meta_bits = [f"{esc(jr.engine)}", f"墙钟 {_fmt_ms(jr.duration_ms)}"]
        if jbits:
            meta_bits.append(" · ".join(jbits))
        if jr.session_id:
            meta_bits.append(f"会话 <code>{esc(jr.session_id)}</code>")
        # 设备描述与控制台链接（ADR 0051 决策 8）：由代表会话的 session_opened.device 与会话 ARN 派生，与 cli 侧同一份辅助函数
        label = device_label(representative_device(jr.sessions, jr.session_id))
        if label:
            meta_bits.append(f"设备 {esc(label)}")
        url = console_url(jr.session_id)
        if url:
            meta_bits.append(f'<a href="{esc(url)}">设备控制台</a>')
        # 会话摘要（ADR 0051 决策 4、7）：设备 job 给占用时长与缺计量会话数；未确认停止的会话按名列出，结果未知的创建尝试单独标出——
        # 后两类桌面 job 也可能有（桌面 worker 同样发会话事件），占用时长只按计量键是否有值给出
        if jr.device_observed_s is not None or jr.device_observed_missing is not None:
            missing = jr.device_observed_missing or 0
            meta_bits.append(f"设备占用 {_fmt_ms((jr.device_observed_s or 0.0) * 1000.0)}"
                             + (f"（另有 {missing} 个会话缺计量）" if missing else ""))
        unconfirmed = [s.name for s in jr.sessions if not s.confirmed and s.origin != "attempted"]
        attempted = [s.name for s in jr.sessions if s.origin == "attempted"]
        if unconfirmed:
            meta_bits.append("未确认停止的会话 " + "、".join(f"<code>{esc(n)}</code>" for n in unconfirmed))
        if attempted:
            meta_bits.append("结果未知的创建尝试 " + "、".join(f"<code>{esc(n)}</code>" for n in attempted))
        err = _reason_html(jr.error_type, jr.message)

        scen_blocks = []
        for sr in jr.scenarios:
            step_rows = []
            for st in sr.steps:
                # total>1 才显投票 tally（1/1 无抖动意义，不显，避免噪声）
                votes = (
                    f' <span class="votes">{st.votes.yes}/{st.votes.total} 票</span>'
                    if st.votes and st.votes.total > 1 else ""
                )
                serr = _reason_html(st.error_type, st.message)
                # 连锁失败旁注（ADR 0031 决定六）：被 scope 内短路的 step（shortcircuited=True，status=skipped）——
                # 上游 error 后 worker 跳过了它、没在损坏环境上运行。读 shortcircuited 正交布尔（比旧的"按 status 顺序猜"
                # 精确）；不改判定/severity（守纯 reducer 红线）。
                # 下面这句与 cli 文本渲染的旁注措辞相同（那边提成了 `gherkai_cli.render._SHORTCIRCUIT_NOTE`；
                # core 不能 import cli，故跨包不共享常量）——改一处要改两处，由 cli 侧的
                # test_index_html_shortcircuit_note_matches_cli_wording 逐字锁定（那边两包都 import 得到）。
                # scope 级 error 后合成的 skipped（shortcircuited=False，ADR 0051 决策 4）另一句；两句字面量都与 cli 侧逐字相同。
                taint = (
                    ' <span class="taint">⚠ 因前置 step error 被跳过（未执行）</span>'
                    if st.shortcircuited else (
                        ' <span class="taint">未执行（scope 级错误，原因见 job 判定）</span>'
                        if st.status.value == "skipped" else ""))
                st_anchor = _node_anchor(jr.scope_id, sr.scenario_id, st.index)
                step_rows.append(
                    f'<li id="{st_anchor}">{_dot(st.status.value)}<span class="stp">step[{st.index}]</span> '
                    f'{esc(st.status.value)} <span class="t">{_fmt_ms(st.duration_ms)}</span>'
                    f'{votes}{serr}{taint}{_paperclips(st_anchor)}</li>'
                )
            steps_html = ("<ul class=\"steps\">" + "".join(step_rows) + "</ul>") if step_rows else ""
            sc_anchor = _node_anchor(jr.scope_id, sr.scenario_id, None)
            scen_blocks.append(
                f'<li id="{sc_anchor}">{_dot(sr.status.value)}<span class="scn">{esc(sr.scenario_id)}</span> '
                f'{esc(sr.status.value)} <span class="t">{_fmt_ms(sr.duration_ms)}</span>'
                f'{_paperclips(sc_anchor)}{steps_html}</li>'
            )
        scen_html = ("<ul class=\"scns\">" + "".join(scen_blocks) + "</ul>") if scen_blocks else ""
        job_anchor = _node_anchor(jr.scope_id, None, None)
        job_blocks.append(
            f'<div class="job" id="{job_anchor}">'
            f'<div class="jobhd">{_dot(state_word)}'
            f'<code>{esc(jr.scope_id)}</code> <b>{esc(state_word)}</b>{err}{_paperclips(job_anchor)}'
            f'<div class="jobmeta">{" · ".join(meta_bits)}</div></div>'
            f'{scen_html}</div>'
        )
    # 由结束写结束的 job：没有执行结果、没有判定明细，排在有明细的之后、按运行定义的次序。每个一行：圆点按运行态的状态上色、写状态词，
    # 原因是运行态里的 job 级说明（说明按结束写的来路取），没有明细树、也没有产物（ADR 0027「index.html 形态」）。执行中被结束的设备
    # job 另写一句设备占用时长没有记录（ADR 0051 决策 7）；没有启动过的 job 没有会话，不写。报告不读事件。
    def _metering_note(o) -> str:
        if not (claimed_without_detail(o.state) and is_device_job(o.job)):
            return ""
        return f'<div class="jobmeta">{esc(DEVICE_METERING_NOT_RECORDED)}</div>'

    job_blocks.extend(
        f'<div class="job"><div class="jobhd">{_dot(o.state.status.value)}<code>{esc(o.scope_id)}</code> '
        f'<b>{esc(o.state.status.value)}</b>{_reason_html(None, o.state.message)}{_metering_note(o)}</div></div>'
        for o in without_detail
    )
    jobs_html = "\n".join(job_blocks) if job_blocks else '<p class="empty">本次 run 无 job。</p>'
    jobs_heading = f"判定明细（{len(detailed)} job）"
    if without_detail:
        jobs_heading = f"判定明细（{len(detailed)} job，另有 {len(without_detail)} job 没有判定明细）"
    # run 级说明：结束的原因（由结束写写下），放在摘要里紧跟总状态
    message_html = f'\n  <div>说明: {esc(result.message)}</div>' if result.message else ""

    # ② 报告产物导航（report_index 扁平投影）——每条带 id=ref-{seq} 锚点 + ↑ 链回判定明细树里所属节点，
    # 与树节点行尾的 📎 构成双向关联：读者一眼知道这个产物属于哪个 job/scenario/step（结构由树表达，见上）。圆点按运行态的状态上色。
    job_status = {o.scope_id: o.state.status.value for o in result.jobs}
    # 引用原文按 report_index 的次序取（同一次遍历）：生成不了链接的那几条按文本显示它（ADR 0027「解析不出的 ref 不抛错」条）
    raw_refs = [rr.ref for *_, rr in _report_refs_in_index_order(result)]
    rows = []
    for seq, e in enumerate(manifest["report_index"]):
        anchor = e.get("label") or e["kind"]
        scen = f" · {esc(e['scenario_id'])}" if e.get("scenario_id") else ""
        # step 级产物：拼 step[N]，否则同 scenario 多条 step 级产物在导航里无法区分
        step = f" · step[{e['step_index']}]" if e.get("step_index") is not None else ""
        # ↑ 回链：跳到判定明细树里该产物所属的节点（scope/scenario/step 级各自的锚点）
        node = _node_anchor(e["scope_id"], e.get("scenario_id"), e.get("step_index"))
        backlink = f' <a class="uplink" href="#{node}" title="定位到判定明细">↑</a>' if node else ""
        rows.append(
            f'<li id="ref-{seq}">{_dot(job_status.get(e["scope_id"], ""))}'
            f'<code>{esc(e["scope_id"])}{scen}{step}</code>{backlink} '
            f'<span class="eng">{esc(e.get("engine") or "")}</span> '
            f'<span class="kind">[{esc(e["kind"])}]</span> '
            f'{_ref_html(e["href"], anchor, raw_refs[seq])}</li>'
        )
    if rows:
        refs_body = "<ul class=\"refs\">\n" + "\n".join(rows) + "\n</ul>"
    else:
        refs_body = '<p class="empty">本次 run 无报告产物（纯确定性步骤既不产引擎报告、也不产 AI 步骤证据；判定明细见上）。</p>'

    return f"""<!doctype html>
<html lang="zh"><head><meta charset="utf-8">
<title>运行报告 {esc(run_id)}</title>
<style>
  body {{ font: 14px/1.5 -apple-system, system-ui, sans-serif; margin: 2rem; color: #1f2328; }}
  h1 {{ font-size: 1.2rem; }}
  h2 {{ font-size: 1rem; margin: 1.4rem 0 .5rem; }}
  .summary {{ padding: .6rem .9rem; border-left: 4px solid {color}; background: #f6f8fa; margin: 1rem 0; }}
  .status {{ font-weight: 700; color: {color}; text-transform: uppercase; }}
  .job {{ margin: .8rem 0; padding: .5rem .8rem; border: 1px solid #e1e4e8; border-radius: 6px; }}
  .jobhd b {{ text-transform: uppercase; font-size: .85em; }}
  .jobmeta {{ color: #57606a; font-size: .85em; margin: .2rem 0 .3rem 1.1rem; }}
  ul.scns, ul.steps {{ list-style: none; padding-left: 1.1rem; margin: .2rem 0; }}
  ul.steps {{ padding-left: 1.6rem; }}
  ul.scns li, ul.steps li {{ padding: .15rem 0; }}
  .scn {{ color: #1f2328; }}
  .stp {{ color: #57606a; }}
  .t {{ color: #8c959f; font-size: .85em; }}
  .votes {{ color: #0969da; font-size: .85em; }}
  .err {{ color: #cf222e; font-size: .85em; }}
  .note {{ color: #57606a; font-size: .85em; }}
  .taint {{ color: #9a6700; font-size: .85em; }}
  ul.refs {{ list-style: none; padding: 0; }}
  ul.refs li {{ padding: .35rem 0; border-bottom: 1px solid #eee; }}
  .dot {{ display: inline-block; width: .6rem; height: .6rem; border-radius: 50%; margin-right: .5rem; vertical-align: middle; }}
  .eng {{ color: #57606a; }}
  .kind {{ color: #8250df; font-size: .85em; }}
  code {{ background: #eff1f3; padding: .1rem .3rem; border-radius: 4px; }}
  .empty {{ color: #57606a; }}
  /* 判定明细树 ↔ 产物列表的双向关联：📎（树→产物）、↑（产物→树），点击平滑滚动 + 高亮落点 */
  .clip, .uplink {{ text-decoration: none; font-size: .85em; }}
  .clip {{ color: #8250df; }}
  .uplink {{ color: #57606a; }}
  html {{ scroll-behavior: smooth; }}
  :target {{ background: #fff8c5; border-radius: 4px; box-shadow: 0 0 0 4px #fff8c5; }}
</style></head>
<body>
<h1>运行报告</h1>
<div class="summary">
  <div>run_id: <code>{esc(run_id)}</code></div>
  <div>总状态: <span class="status">{esc(status)}</span> · 墙钟 {esc(dur_s)} · 成本 {esc(cost)}</div>{message_html}
</div>
<h2>{esc(jobs_heading)}</h2>
{jobs_html}
<h2>报告产物（{len(manifest["report_index"])}）——引擎原生产物 + 每个 AI 步骤的证据</h2>
{refs_body}
</body></html>
"""
