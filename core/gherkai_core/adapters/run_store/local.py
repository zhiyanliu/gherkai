"""LocalRunStore（ADR 0016 控制面 / 0027 落点对齐）：落 run 的 definition + 运行态，可读回。

三层切分（ADR 0016）：RunStore 存**控制面**——`RunMeta`（definition：run_id/created_at/执行哪些 job，
执行前确定）+ `RunState`（运行态：总 status/各 job status/血缘/点名的标识，执行后产生）。**不存判定明细**
（那是数据面、由 ResultStore 持有，避免与 jobs/*.json 冗余真值）。

**跨文件读取契约（消解"信哪个"困惑）**：
- definition 唯一真值在 run_meta.json。jobs/*.json 内嵌的 job def 是其**自包含副本**——非独立维护的第二真值、
  不会漂移（两处都序列化同一次 plan 产出的同一个 Job 对象，共用 serialize.job_to_dict）。嵌它是为让读者按运行态里的标识取回
  一份明细之后，不再读 run_meta 也能还原它的 job 定义（云端对象存储按键取单份同理）。
- **run 与各 job 的状态以 run_state.json 为准**（ADR 0030 决定三「状态的权威是运行态」条）：退出码、`status` 与 run 的汇总都读它。
  jobs/*.json（数据面 ResultStore）是由执行结果结束的 job 的判定明细，对 scenario、step 与归因负责；每次保存一份、同一个 job 可能
  有多份，用哪一份由 run_state.json 里这个 job 的终态点名（`result_id`，ADR 0030 决定三「点名」条）；由结束写结束的 job 没有明细。

**建 run 经暂存目录与改名**（ADR 0030 决定四，做法在同包 `run_dir`）：create_run 先在报告目录里建暂存目录，在它上面取生命期锁
（ADR 0054 决策三），把 run_meta.json、run_state.json 写进去，写完才原子改名成 run 标识，持锁的描述符交给构造时注入的持有者。
暂存目录里的两个文件没有写序的约束：两个都写完才改名，按标识的读与列举不认以点开头的名字。建 run 不取运行态的短锁，「已存在」
只由改名给出。

**建 run 之后的各写入口在同一把 fcntl 短锁内完成读改写**（ADR 0030 决定三、ADR 0054 决策五）：update_job_state、try_claim_job、
project_state、commit_job_states、end_run 互斥，跨进程与进程内多线程都成立；同一个 run 的各写入方（推进器，即前台执行者或后台推进
进程，与处置方）不靠调用方串行。短锁的锁文件 `.runstate.lock` 在第一次读改写时建出。它与生命期锁是两个对象（目录里的一个
文件、目录本身），互不阻挡。读面（读运行态的两种读法、list_runs、`status`）不持锁，靠原子写看到完整文件。

**读到「不存在」即这个 run 不存在**（ADR 0030 决定四「local 读到『不存在』即这个 run 不存在」条）：读运行定义、版本头与运行态的
各入口直接打开文件，打开得到的「不存在」（FileNotFoundError、NotADirectoryError）读作 None；写入口打开短锁的锁文件时得到「不存在」，
按运行态不存在的做法返回或报错（macOS 上建出锁文件的那次打开在正被删去的目录里可能得到 EINVAL，归类见 `_open_lock_file`）；
list_runs 读某一项的运行态得到「不存在」即略过这一项，读它的版本头得到「不存在」时头部为空、这一项照列（与没有 run_meta.json 的
run 同一读法，ADR 0041 决策七）。不先查是否存在再打开：查与开之间 run 目录可能被删去，那时的「不存在」会被当成
读写记录失败。打开成功之后、写的中途 run 目录被删去，写以 OSError 失败，属于有人删除 run 目录（ADR 0054「边界与已知局限」）。

**名字规则**（`run_dir.is_run_name`）：run 标识即 run 目录的名字，不以点开头、不含路径分隔符、非空、按文件系统编码不超过
255 字节。create_run 拒绝不合规则的标识；按标识读写的各入口收到这样的标识按 run 不存在处理；list_runs 跳过名字不合规则的目录
（含暂存目录与别的隐藏目录）。

**本机专属的入口**（不在 RunStore 端口上，本机目录的形态不漏到端口之外，ADR 0030 决定四）：处置的一方经 `probe_run_dir` 试拿
生命期锁，`settle-runs` 经 `staging_names` 与 `sweep_staging_dir` 清理暂存目录；做法都在 `run_dir`，这里只交出报告目录。

**附加键整体保留**（ADR 0030 决定四「改写运行态时原样保留不认识的部分」条的 local 一项）：run_state.json 里不属于 RunState 模型的
顶层键（`serialize.RUN_STATE_KEYS` 之外，如后台执行标记 `detached`）只在 create_run 时写下，之后每个写入口从锁内读到的文件里原样带回，
不逐个补回；job 条目一级同样，每个写入口按 scope_id 把读到的各条目里不属于模型的键（`serialize.JOB_STATE_KEYS` 之外）带回，同名时以
模型为准。本机没有结束写的 error 变体：它只在 DDB adapter 上（ADR 0030 决定四「error 变体是另一个写入口」条）。

**克制（ADR 0016）**：只忠实持久化已成形的 RunMeta/RunState（复用 serialize），**不发明 serialize 之外的字段**。
仍有意 defer：jobId、恢复执行/部分重新执行的 attempt 维度（ADR 0030「留口子」）——待真实需求逼出再加。
落点与 LocalReportStore 对齐（同 `<root>/<run_id>/`）：run_meta.json + run_state.json（锁文件 `.runstate.lock` 同目录）。
"""
from __future__ import annotations

import os
import stat
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import IO

from gherkai_core.adapters._atomic import atomic_write_json, hit_vanished_dir
from gherkai_core.adapters.run_store import run_dir
from gherkai_core.errors import DefinitionContractError
from gherkai_core.model import (
    TERMINAL_STATUSES,
    DefinitionHeader,
    JobState,
    RunListing,
    RunMeta,
    RunState,
    RunStateRead,
    Status,
)
from gherkai_core.run_status import (
    CommitOutcome,
    RunEnding,
    check_commit_write,
    check_new_run,
    check_running_write,
    commit_applied,
    ending_applied,
    run_status_of,
)
from gherkai_core.serialize import (
    JOB_STATE_KEYS,
    RUN_STATE_KEYS,
    UNREADABLE_RECORD_ERRORS,
    common_run_status,
    definition_from_json,
    definition_schema_version,
    full_run_state,
    listed_status,
    listing_deadline,
    listing_header,
    listing_row,
    run_meta_from_dict,
    run_meta_to_dict,
    run_state_from_dict,
    run_state_read,
    run_state_to_dict,
)
from gherkai_core.wire import UnreadableJsonValue, read_record_json

_STATE_FILE = "run_state.json"
_META_FILE = "run_meta.json"
# 锁一个专用文件、不锁 json 本身：原子写是 tmp 加 rename，锁在被替换掉的 inode 上就护不住下一次读改写
_LOCK_FILE = ".runstate.lock"


def _atomic_write_json(path: Path, obj) -> None:
    """控制面文件（run_meta.json / run_state.json）的原子写。

    并发读者真实存在（ADR 0030 决定三）：写入方在文件锁内写 run_state.json 时，`gherkai status`、`list-runs` 与处置方**无锁**读
    同一文件（读面不持 `.runstate.lock`，只写面互斥）。原子性的实现与其余两面的读者见 `gherkai_core.adapters._atomic`。

    权限收在 0600：控制面只被本机同 uid 的进程消费（推进器、处置方与只读命令），无跨用户/跨容器读需求——
    对外可读的是数据面 jobs/*.json 与报告产物，不是这两个文件。
    """
    atomic_write_json(path, obj, mode=0o600)


class _Rmw(Enum):
    """一次锁内读改写（`LocalRunStore._locked_rmw`）的结果。"""

    WRITTEN = "written"      # 写成
    UNCHANGED = "unchanged"  # 条件不成立，没有写
    ENDED = "ended"          # run 已结束（run 级状态已是终态），没有写
    ABSENT = "absent"        # 运行态不存在，没有写


def _extras(raw: dict) -> dict:
    """run_state.json 顶层里不属于 RunState 模型的键（附加键），原样取出供写回时带上。"""
    return {k: v for k, v in raw.items() if k not in RUN_STATE_KEYS}


def _job_extras(raw: dict) -> dict[str, dict]:
    """run_state.json 各 job 条目里不属于 JobState 模型的键，按 scope_id 取出供写回时带上（ADR 0030 决定四「改写运行态时原样保留
    不认识的部分」条的 local 一项）。只在 `run_state_from_dict` 已解析过同一份原文之后调用：每个条目都是带 scope_id 的对象。"""
    return {entry["scope_id"]: {k: v for k, v in entry.items() if k not in JOB_STATE_KEYS} for entry in raw.get("jobs", [])}


class LocalRunStore:
    """RunStore 的本地文件实现（组合根注入；DDB 实装见同包 `ddb.py`）。

    detached（ADR 0034）：本组合根是否「无状态批量运行的 submit」——True 则 create_run 写出的 run_state.json 带顶层
    `detached: true` 标记。标记是执行环境属性、不进 RunState 模型、只作描述（`list_runs` 在同一次读里取出，ADR 0041 决策七），
    不参与任何判断；之后的写回由「顶层附加键整体保留」承担（处置方与前台的实例不带 detached，它们的写不会丢掉标记，带 detached
    的实例也不会给别的 run 补上标记）。

    lock_holder（ADR 0030 决定四「持锁的描述符交给注入的持有者」条）：create_run 建成之后把持生命期锁的描述符交给它。只有推进
    这个 run 的进程（前台 `run`、本机后台推进进程）构造带持有者的 store；不带持有者的 store 调 create_run 即 RuntimeError，
    只读命令与处置方的 store 因此不能建 run。
    """

    def __init__(self, root: str | Path, *, detached: bool = False,
                 lock_holder: run_dir.LockHolder | None = None) -> None:
        self._root = Path(root)
        self._detached = detached
        self._lock_holder = lock_holder

    def _run_dir(self, run_id: str) -> Path | None:
        """run 标识对应的 run 目录；标识不合名字规则（`run_dir.is_run_name`）即 None，调用方一律按 run 不存在处理。"""
        return self._root / run_id if run_dir.is_run_name(run_id) else None

    def _state_path(self, run_id: str) -> Path | None:
        d = self._run_dir(run_id)
        return None if d is None else d / _STATE_FILE

    def _meta_path(self, run_id: str) -> Path | None:
        d = self._run_dir(run_id)
        return None if d is None else d / _META_FILE

    @staticmethod
    def _open_lock_file(directory: Path) -> IO[str] | None:
        """打开 run 目录下短锁的锁文件（不存在即建出）。run 目录不在、或同名的不是目录（打开得到「不存在」）时返回 None，什么都
        不建；别的打开失败原样抛出。

        macOS 的 APFS 上，以建出文件的方式打开一个正被删去的目录里的文件，得到的可能是 EINVAL 而不是「不存在」；目录已不在时同样
        读作不存在，还在则原样抛出（归类与实测见 `_atomic.hit_vanished_dir`，原子写的各步用同一个）。"""
        try:
            return open(directory / _LOCK_FILE, "w")
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError as e:
            if hit_vanished_dir(e, directory):
                return None
            raise

    @staticmethod
    def _read_definition_text(path: Path | None) -> str | None:
        """直接读 run_meta.json 的文本；path 为 None（标识不合名字规则）或打开得到「不存在」（文件不在、run 目录不在、同名的不是目录）
        时返回 None。内容不是合法的 UTF-8 是读到了内容而解析不了，与不是 JSON 同属定义违约（抛 DefinitionContractError），读端按同一个
        出口说明，不让解码错误的回溯到用户终端；说明是产品语言的一句，解码器的报错原文留在异常链上、不进说明（ADR 0037 决策 7「读的
        一方」的「标准 JSON」条）。别的读取失败原样抛出。"""
        if path is None:
            return None
        try:
            return path.read_text(encoding="utf-8")
        except (FileNotFoundError, NotADirectoryError):
            return None
        except UnicodeDecodeError as e:
            raise DefinitionContractError("definition 不是 UTF-8 编码的文本") from e

    @staticmethod
    def _read_state_text(path: Path) -> str | None:
        """读 run_state.json 的文本；文件不存在（含 run 目录不在、同名的不是目录）返回 None，只有这一种读作不存在。内容不是 UTF-8
        编码的文本时抛 ValueError（属读不出的口径）。调用方经 `_state_json` 解码之后交给公共部分的解析：文件在而内容不是对象（含 JSON
        的 null）是读不出、不是不存在，与 `list_runs` 同一口径。写路径不吞错：读不出就不写，不会把损坏的文件当成「没有附加键」覆盖掉。
        编码不对、不是合法 JSON 与文法合法而读不成的几种的说明都是产品语言的一句：它们经处置与显示整份运行态的命令到使用方终端，解码器与
        解析器的报错原文留在异常链上、不进说明。"""
        try:
            return path.read_text(encoding="utf-8")
        except (FileNotFoundError, NotADirectoryError):
            return None
        except UnicodeDecodeError as e:
            raise ValueError("运行态不是 UTF-8 编码的文本") from e

    @staticmethod
    def _state_json(text: str):
        """run_state.json 的文本 → 解码出的 JSON 值，按标准 JSON 读（`wire.read_record_json`，ADR 0037 决策 7「读的一方」的「标准 JSON」
        条）。读不成时抛 ValueError（说明的写法见 `_read_state_text`）：文法不对或有 NaN 一类字面量的说不是合法的 JSON；文法合法而读不成的
        三种（读成无穷的数字、不成对的代理项、超出可读范围的整数）照实说是哪一种。读改写、两种读法与列举都经这里，同一份文件得出同一个结论。"""
        try:
            return read_record_json(text)
        except UnreadableJsonValue as e:
            raise ValueError(f"运行态里{e}") from e
        except ValueError as e:
            raise ValueError("运行态不是合法的 JSON") from e

    @staticmethod
    def _write_state(path: Path, state: RunState, extras: dict, job_extras: dict[str, dict] | None = None) -> None:
        """写回 run_state.json：顶层与每个 job 条目都是附加键在前、模型键在后（同名时模型键为准；附加键本来就不与模型键同名）。
        job_extras 是按 scope_id 取出的各条目的附加键（`_job_extras`），运行态里没有的 scope_id 不写回。建 run 时写进暂存目录，此后只在
        持短锁时调用。"""
        d = run_state_to_dict(state)
        if job_extras:
            d["jobs"] = [{**job_extras.get(entry["scope_id"], {}), **entry} for entry in d["jobs"]]
        _atomic_write_json(path, {**extras, **d})

    # ---- 本机专属：试拿生命期锁与清理暂存目录（不在 RunStore 端口上，做法在 run_dir） ----

    @contextmanager
    def probe_run_dir(self, run_id: str) -> Iterator[run_dir.RunDirProbe]:
        """处置的一方试拿这个 run 的生命期锁（`run_dir.probe_run_dir`）：以只读方式打开 run 目录、对这次打开做边界检查、过了才不阻塞
        地试拿，拿到的锁持有到块结束。标识不合名字规则与打开得到「不存在」都抛 `run_dir.RunDirGone`；别的打开失败原样抛出 OSError。"""
        d = self._run_dir(run_id)
        if d is None:
            raise run_dir.RunDirGone(run_id)
        with run_dir.probe_run_dir(d) as probe:
            yield probe

    def staging_names(self) -> list[str]:
        """报告目录里暂存目录形态的名字，按名字升序（`run_dir.staging_names`）。"""
        return run_dir.staging_names(self._root)

    def sweep_staging_dir(self, name: str, *, dry_run: bool) -> run_dir.StagingSweep | None:
        """按协议清理报告目录里名为 name 的暂存目录（`run_dir.sweep_staging_dir`）；None 表示它已不是暂存目录、不列出。"""
        return run_dir.sweep_staging_dir(self._root, name, dry_run=dry_run)

    # ---- 写入口：建 run 经暂存目录与改名，之后的各写入口在文件锁内读改写 ----

    def _locked_rmw(self, run_id: str, mutate) -> _Rmw:
        """在 run_state.json 上做跨进程原子读改写：持文件锁 → 读原文 → 判断 run 是否已结束 → mutate(state) → (新 state | None) → 写回。

        run 是否已结束只看公共部分读出的 run 级状态（`serialize.common_run_status`，各写入口共用这一处判断，ADR 0054 决策六末条）：已是
        终态即返回 `ENDED`、不解析其余部分、不调 mutate、文件原样不动；公共部分读不出抛它的 `CommonPartUnreadable`。未结束的才按本格式
        完整解析（与 `load_run_state` 同一处），解析不了照常抛出，交给 mutate 的运行态因而总是未结束的。

        返回 `WRITTEN` 表示写成；`UNCHANGED` 表示 mutate 返回 None（条件不成立），不写；`ABSENT` 表示运行态不存在（含标识不合名字规则、
        打开锁文件时 run 目录已不在），不写。各写入口按自己的返回值翻译这几种结果，update_job_state 与 commit_job_states 把 `ABSENT`
        翻成 FileNotFoundError。写回时带上读到的附加键：顶层的与各 job 条目一级的（按 scope_id），所以每个写入口都不丢别的写方写下、本
        版本不认识的键。锁文件在这里第一次用到时建出（建 run 不取这把锁）；run 目录在而运行态不在时（这个目录不是 run）锁文件同样建出，
        运行态不写。"""
        import fcntl

        path = self._state_path(run_id)
        if path is None:
            return _Rmw.ABSENT
        lf = self._open_lock_file(path.parent)
        if lf is None:
            return _Rmw.ABSENT  # 直接打开、不先查：查与开之间 run 目录可能被删去
        with lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            try:
                text = self._read_state_text(path)
                if text is None:
                    return _Rmw.ABSENT
                raw = self._state_json(text)
                if common_run_status(raw, cloud=False) in TERMINAL_STATUSES:
                    return _Rmw.ENDED
                new_state = mutate(run_state_from_dict(raw))
                if new_state is None:
                    return _Rmw.UNCHANGED
                self._write_state(path, new_state, _extras(raw), _job_extras(raw))
                return _Rmw.WRITTEN
            finally:
                fcntl.flock(lf, fcntl.LOCK_UN)

    def create_run(self, meta: RunMeta, initial_state: RunState) -> None:
        """run 开始：写 definition（run_meta.json）+ 初始运行态（run_state.json），只在以 run 标识命名的位置还没有非空目录时成立
        （ADR 0054 决策五、ADR 0030 决定四）。

        次序：没有 job 的运行定义即 ValueError（`run_status.check_new_run`）；没有注入持有者即 RuntimeError（编程错误）；run 标识
        不合名字规则即 ValueError。三者都什么都不建。之后经 `run_dir.create_run_dir`：边界检查，在暂存目录上取锁，把两个文件写进
        暂存目录，原子改名成 run 标识，描述符交给持有者。后台执行标记只在这里写下。

        失败的类型（调用方据它分别说明）：报告目录不合要求 `run_dir.RunDirRejected`；取锁出错 `run_dir.LifetimeLockUnavailable`
        （OSError 的子类）；暂存目录连续被占用 `run_dir.StagingContended`；目标已是非空目录 `errors.RunAlreadyExists`，什么都没改；其余
        OSError（写两个文件失败，与 run 同名的位置被文件、符号链接或挂载点占着，建报告目录失败，建暂存目录或打开它失败）是写记录失败，原样抛出，不是
        `RunAlreadyExists`。"""
        check_new_run(meta)  # 没有 job 的运行定义不建（先于建目录，不留空目录）
        if self._lock_holder is None:
            raise RuntimeError("这个 LocalRunStore 没有注入锁的持有者，不能建 run：只有推进 run 的进程构造带持有者的 store")
        if not run_dir.is_run_name(meta.run_id):
            raise ValueError(f"run 标识 {meta.run_id!r} 不能用作本机 run 目录的名字：不能为空、不能以点开头、不能含路径分隔符、"
                             f"按文件系统编码不能超过 {run_dir.RUN_NAME_MAX_BYTES} 字节")
        extras = {"detached": True} if self._detached else {}

        def write(staging: Path) -> None:
            _atomic_write_json(staging / _META_FILE, run_meta_to_dict(meta))
            self._write_state(staging / _STATE_FILE, initial_state, extras)
        run_dir.create_run_dir(self._root, meta.run_id, write, holder=self._lock_holder)

    def update_job_state(self, run_id: str, job_state: JobState) -> bool:
        """执行中的写（语义见 RunStore port）：按 scope_id 整项替换单个 job 条目里属于模型的键，条目的附加键由读改写带回（见
        `_locked_rmw`）。run_state.json 不存在则报错（须先 create_run）；
        写入的不是 running、带点名的标识或带 job 级说明，即抛 ValueError（`run_status.check_running_write`），文件不被改动。

        锁内读到 run 已结束（`_locked_rmw` 按 run 级状态判断）、这个 job 不在 Map 里或已是终态时都不写：run 到终态之后不再接受任何写
        （ADR 0054 决策五），不臆造 job，终态只写一次（ADR 0031 决定一·补）。写成时 run 状态按锁内读到的整份运行态经取法算出（ADR 0031
        决定三），与 job 在同一次读改写里写下（ADR 0034 机制三「run 级状态只进不退」条③）。读改写在文件锁内，与别的写入口互斥：已落下的
        终态不会被一次读在终态之前的写改回 running（ADR 0054 决策五）。
        返回 run 在这次写时是否仍未结束：判据取锁内读到的 run 状态，与写在同一次读改写里（ADR 0054 决策五）；job 不在 Map 里或已是终态
        而没有写时同样按它给出。"""
        check_running_write(job_state)

        def mutate(state: RunState) -> RunState | None:
            current = state.jobs.get(job_state.scope_id)
            if current is None or current.status in TERMINAL_STATUSES:
                return None  # 不在运行态里的 job 不臆造；已结束的 job 不被执行中的写改写
            jobs = {**state.jobs, job_state.scope_id: job_state}  # Map 定位：各 scope 互不干扰
            # run 状态按取法写下；其余字段原样保留（含 run 级 message 与认领计数）
            return replace(state, status=run_status_of(js.status for js in jobs.values()), jobs=jobs)
        outcome = self._locked_rmw(run_id, mutate)
        if outcome is _Rmw.ABSENT:
            raise FileNotFoundError(f"update_job_state：run_state 不存在（须先 create_run）：{run_id}")
        return outcome is not _Rmw.ENDED

    def load_run_meta(self, run_id: str) -> RunMeta | None:
        """读回 definition（RunMeta）；不存在（含标识不合名字规则、打开时 run 目录已不在）返回 None。记录格式版本不是本读端的抛
        `UnsupportedDefinitionSchema`；内容不是合法的 UTF-8、不是 JSON 对象或形态不对是定义违约。"""
        text = self._read_definition_text(self._meta_path(run_id))
        return None if text is None else run_meta_from_dict(definition_from_json(text))

    def peek_definition_header(self, run_id: str) -> DefinitionHeader | None:
        """提交记录的头：记录格式版本、写出版本与运行期限，读一次 run_meta.json（语义见 RunStore port，ADR 0037 决策 7）；
        run_meta.json 不存在（含标识不合名字规则、打开时 run 目录已不在）返回 None。内容不是合法的 UTF-8、不是 JSON 对象、记录格式版本
        不是整数抛 DefinitionContractError；写出版本原样返回、类型不核。"""
        text = self._read_definition_text(self._meta_path(run_id))
        if text is None:
            return None
        d = definition_from_json(text)
        version, writer = definition_schema_version(d), d.get("cli_version")
        return DefinitionHeader(version, writer, listing_deadline((version, writer), d.get("deadline_at")))

    def load_run_state(self, run_id: str) -> RunState | None:
        """读回运行态（RunState），先过公共部分的解析、再完整解析（语义见 RunStore port，判据在 `serialize.full_run_state`）；文件不存在
        （含标识不合名字规则）返回 None，文件在而内容不是对象（含 JSON 的 null）是读不出、照常抛出。"""
        path = self._state_path(run_id)
        text = None if path is None else self._read_state_text(path)
        return None if text is None else full_run_state(self._state_json(text), cloud=False, parse=run_state_from_dict)

    def load_run_state_unless_finished(self, run_id: str) -> RunStateRead | None:
        """读一次 run_state.json，先按公共部分判断是否已结束（语义见 RunStore port，判据在 `serialize.run_state_read`，完整解析与
        `load_run_state` 同一处）。文件不存在（含标识不合名字规则）返回 None；编码不对、JSON 损坏是公共部分读不出，以结果表示；读取本身的
        失败（OSError）照常抛出。"""
        path = self._state_path(run_id)
        if path is None:
            return None
        try:
            text = self._read_state_text(path)
            raw = None if text is None else self._state_json(text)
        except UNREADABLE_RECORD_ERRORS as e:  # 编码不对、JSON 损坏：与 load_run_state 对同一份文件抛出的是同一个异常
            return RunStateRead(status=None, error=e)
        return None if text is None else run_state_read(raw, cloud=False, parse=run_state_from_dict)

    def list_runs(self, statuses: Sequence[Status], *, limit: int | None) -> list[RunListing]:
        """列举（语义见 RunStore port；本机做法见 ADR 0041 决策七「本机实现」）：列报告落点下的子目录（目录名即 run_id），逐个读
        run_state.json、按运行态的公共部分读出 run 级状态（`serialize.listed_status`），按它归入所请求的状态；每个状态按 run_id 降序
        逐条读提交记录的头、按头里的记录格式解析这一行（`serialize.listing_row`），`limit` 给出时凑满 `limit` 条可读的 run 即停。

        名字不合名字规则的（以点开头，含建 run 用的暂存目录与别的隐藏目录）先于读文件跳过：暂存目录在改名成 run 标识之前里面已有
        运行态。没有 run_state.json 的目录跳过（不是 run 目录）。公共部分读不出的（JSON 损坏、编码不对、run 级状态读不出，或未结束而
        jobs 的形态或某个 job 的状态读不出）没有状态可归，不论请求了哪些状态都读头、列出，不占名额。run 级状态读得出而这一行显示不了
        的照常归入它的状态、不占名额，只有在凑满名额之前读到的才列出；排在第 `limit` 条可读的 run 之后的不读头、不列出（先读头、再定
        是否可读：一行可不可读取决于头里的格式）。报告落点目录不存在时返回空列表（落点在第一次落盘时才建立，区分「目录不存在」与
        「目录下没有 run」是调用方的事）；目录、条目或文件不可读一类 OSError 原样抛出，只有列出之后被删掉的条目跳过（读它的任一步得到
        「不存在」）。不建索引文件：运行态的真值只在各 run 目录里。提交记录的头与运行期限同一次读出（`_listing_head`）。
        """
        wanted = list(dict.fromkeys(statuses))
        if limit is not None and limit < 1:
            raise ValueError(f"limit 须为正整数或 None，现为 {limit!r}")
        try:
            entries = list(self._root.iterdir())
        except FileNotFoundError:
            return []
        by_status: dict[Status, list[tuple[str, object]]] = {s: [] for s in wanted}
        stateless: list[tuple[str, object]] = []
        for entry in entries:
            if not run_dir.is_run_name(entry.name):
                continue
            # 显式 stat 判目录、不用 Path.is_dir：Python 3.14 起 is_dir 把任何 OSError 都读作「不是目录」，权限错误会被吞成
            # 「目录下没有 run」。只有列出之后被删掉的条目（含目标不存在的符号链接）跳过
            try:
                mode = entry.stat().st_mode
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(mode):
                continue
            try:
                raw = (entry / _STATE_FILE).read_bytes()
            except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
                continue  # 不在（含列出之后整个目录被删去、或换成了文件），或同名的不是文件：不是 run 目录
            try:
                d = self._state_json(raw.decode("utf-8"))  # 解码放在这里：编码不对也是内容损坏，不是访问失败
            except UNREADABLE_RECORD_ERRORS:  # JSON 损坏（含按标准 JSON 读不成）、编码不对：公共部分同样读不出
                d = None
            status = listed_status(d, cloud=False)
            if status is None:
                stateless.append((entry.name, d))
            elif status in by_status:
                by_status[status].append((entry.name, d))
        rows = [self._listing(run_id, d, None) for run_id, d in stateless]
        for status, bucket in by_status.items():
            bucket.sort(key=lambda row: row[0], reverse=True)
            readable = 0
            for run_id, d in bucket:
                if limit is not None and readable >= limit:
                    break  # 已凑满：之后的不读头、不列出
                row = self._listing(run_id, d, status)
                rows.append(row)
                readable += row.state is not None
        rows.sort(key=lambda row: row.run_id, reverse=True)
        return rows

    def _listing(self, run_id: str, d, status: Status | None) -> RunListing:
        """读这一行的头，再按头里的记录格式解析它（`serialize.listing_row`；完整解析与 `load_run_state` 同一处）。"""
        header, deadline = self._listing_head(run_id)
        return listing_row(run_id, d, status, header, deadline, cloud=False, parse=run_state_from_dict)

    def _listing_head(self, run_id: str) -> tuple[tuple[int, str | None] | None, datetime | None]:
        """列举用的头部读取：经 `peek_definition_header` 读一次 run_meta.json，头部的两项经 `serialize.listing_header` 取出，运行期限取
        同一次读出的那一项。文件不在（含列出之后 run 目录被删去）与内容解析不了（编码不对、JSON 损坏、不是对象、记录格式版本不是整数）两项
        都读作 None，访问失败（OSError）照常抛出——权限一类问题不吞成「版本未知」（ADR 0041 决策七「写出版本的标记」）。"""
        try:
            head = self.peek_definition_header(run_id)
        except UNREADABLE_RECORD_ERRORS:
            return None, None
        if head is None:
            return None, None
        return listing_header(head.schema_version, head.cli_version), head.deadline_at

    def preflight(self) -> None:
        """探活 no-op（`ports.Preflight`，不在端口上，ADR 0030 决定七）：本地文件后端无「表不存在」问题，目录随写随建。"""

    # ---- 条件写（ADR 0034 机制三/四、ADR 0054 决策五）：同样走 _locked_rmw，cloud DDB 用条件表达式复刻同一语义 ----

    def try_claim_job(self, run_id: str, scope_id: str, *, claimed_at: str | None = None) -> bool:
        """CAS：仅当 jobs[scope_id] 当前 PENDING 且 run 未收尾才置 RUNNING（机制四）；随写 claimed_at（timeout 起算点）。

        同一次锁内写回把 run 级置为 RUNNING 并把认领计数加一（ADR 0034 机制三「run 级状态只进不退」条①）：
        run 已收尾后不再接受新认领（`_locked_rmw` 按 run 级状态判断），条件不成立（job 不存在、已非 pending、run 已收尾）一律返回
        False、不写。HWM 不变。"""
        def mutate(state: RunState):
            js = state.jobs.get(scope_id)
            if js is None or js.status != Status.PENDING:
                return None  # 不存在 / 已非 pending（已被别人认领或已运行）→ 不改
            jobs = dict(state.jobs)
            jobs[scope_id] = replace(js, status=Status.RUNNING, claimed_at=claimed_at)  # 会话与 job 级说明原样保留
            # 其余字段原样保留（含 run 级 message），与 DDB 只 SET jobs.#sid、顶层 status 与认领计数对拍
            return replace(state, status=Status.RUNNING, jobs=jobs, claim_count=state.claim_count + 1)
        return self._locked_rmw(run_id, mutate) is _Rmw.WRITTEN

    def project_state(self, run_id: str, state: RunState) -> bool:
        """投影写（语义见 RunStore port）：在文件锁内一次读改写。传入 HWM 小于库中 HWM（机制三①，挡 stale 覆盖）或库中 run 已结束时
        （`_locked_rmw` 按 run 级状态判断）不写；否则只写 HWM、各 job 态，以及按下段规则写 run 状态，传入的 run 级 status、started_at、
        ended_at、message、认领计数不用，库中值原样保留（与 DDB 只 SET HWM、job 属性与 run 状态对拍）。

        **job 态不越过 running**：投影里已有结果的 job 按 running 写，它的终态只由终态写记下（ADR 0034 机制三「② 的 job 级半边落地
        形态」段）。各 job 态与库中现态按生命周期序逐 job 单调合并（机制三②的 job 级半边）：task_exited 走独立键空间、不带数值 seq，
        「被 scope_done 触发」与「被 task_exited 触发」的投影可携带相同 HWM，① 挡不住 stale 实例把已推进的 job 改回旧态（并发实例对
        某 scope 视图旧、对另一 scope 视图新时 HWM 相等）。逐 job 取较推进者：库中已是终态的 job 不被改动（终态只写一次，ADR 0031
        决定一·补），running 不被 pending 覆盖（防已认领的 job 被改回 pending 而重复启动，机制四）。

        **run 状态只写 running、不写终态**（ADR 0034 机制三「投影写的 run 状态按 0031 决定三的取法给出」段，并见 ADR 0030 决定三）：
        这次写把某个 job 写成 running（库中这个 job 是 pending 或 running）时 run 状态随之写成 running，否则保留库中的 run 状态。与 DDB
        在把 job 写成 running 的那次逐 job 写里同时写 run 状态对拍。不按取法对整份 jobs 重算：零个 job 时取法给出 passed，投影会写下
        没有结束时刻的终态；run 的终态只随记下最后一个 job 终态的写或结束写写下。"""
        from gherkai_core.project import _lifecycle_rank

        def mutate(cur: RunState):
            cur_hwm = cur.high_water_mark or 0
            new_hwm = state.high_water_mark or 0
            if new_hwm < cur_hwm:
                return None  # stale：读到的事件比库中记录的少，不写（机制三①）
            # 逐 job 与库中现态取较推进者，写下的 job 态不越过 running；库中已是终态的不改，同为 running 时取本次投影的值
            # （ADR 0034 机制三「② 的 job 级半边落地形态」段）
            jobs: dict[str, JobState] = dict(cur.jobs)  # 从库中现态出发：投影没带的 job 原样保留
            wrote_running = False
            for sid, js in state.jobs.items():
                cur_js = cur.jobs.get(sid)
                if cur_js is None:
                    continue  # definition 外的 scope（不该发生：project 只给出 meta.jobs 的键）：不臆造，与 DDB 的 CCF 跳过对拍
                target = Status.RUNNING if js.status in TERMINAL_STATUSES else js.status  # 投影不越过 running
                if _lifecycle_rank(cur_js.status) > _lifecycle_rank(target):
                    continue  # 库中已结束或更推进（已认领）：保留库中值，不回退
                # 血缘与认领时刻不丢：投影缺的字段回填库中值（claimed_at 只由 try_claim_job 写下、事件推演不出，正常经 project 的
                # baseline 带回，这里为没带 baseline 的投影兜底）。job 级说明只由结束写写下，投影不带它，库中值原样保留
                jobs[sid] = replace(
                    cur_js, status=target,
                    session_id=js.session_id or cur_js.session_id,
                    claimed_at=js.claimed_at or cur_js.claimed_at)
                wrote_running = wrote_running or target == Status.RUNNING
            # run 状态只随把 job 写成 running 的这次写写成 running，否则保留库中值（此处必为 pending 或 running）
            status = Status.RUNNING if wrote_running else cur.status
            # 只写 HWM、run 状态与 jobs，其余字段（started_at、ended_at、message、认领计数）保留库中值，与 DDB 只 SET 这几项对拍；
            # HWM 为 None 时按 0 落库，同 DDB
            return replace(cur, status=status, jobs=jobs, high_water_mark=new_hwm)
        return self._locked_rmw(run_id, mutate) is _Rmw.WRITTEN

    # ---- run 的状态只由 job 的终态算出（ADR 0031 决定三）：两个写入口的作用由 run_status 给出，这里只负责锁与落盘 ----

    def commit_job_states(self, run_id: str, job_states: Sequence[JobState], *, ended_at: str) -> CommitOutcome:
        """带结果的 job 终态写（语义见 RunStore port）：先核不依赖运行态的参数（`run_status.check_commit_write`），再持文件锁读运行态：
        run 已结束（`_locked_rmw` 按 run 级状态判断）返回 ALREADY_ENDED、不写；否则按 `run_status.commit_applied` 算出这次写的作用与结果，
        写成时原子写回。判断用的是锁内读到的整份运行态（ADR 0034 机制三②），同一把锁挡住别的写入口插在读与写之间。运行态不存在抛
        FileNotFoundError；参数不合要求时抛 ValueError，文件不被改动。"""
        job_states = tuple(job_states)
        check_commit_write(job_states)
        outcome: list[CommitOutcome] = []

        def mutate(state: RunState) -> RunState | None:
            new_state, result = commit_applied(state, job_states, ended_at=ended_at)
            outcome.append(result)
            return new_state
        written = self._locked_rmw(run_id, mutate)
        if written is _Rmw.ABSENT:
            raise FileNotFoundError(f"commit_job_states：run_state 不存在（须先 create_run）：{run_id}")
        return CommitOutcome.ALREADY_ENDED if written is _Rmw.ENDED else outcome[0]

    def end_run(self, run_id: str, ending: RunEnding, *, ended_at: str) -> bool:
        """结束写（语义见 RunStore port）：持文件锁读运行态，按 `run_status.ending_applied` 算出要写下的运行态，成立时原子写回。
        run 已结束（`_locked_rmw` 按 run 级状态判断，其余部分解析得了解析不了都一样）、条件不成立（不结束执行中 job 的来路，即
        `ending.ends_running_jobs` 为 False，遇到 running 的 job）、运行态不存在，都返回 False、不写。"""
        return self._locked_rmw(run_id, lambda state: ending_applied(state, ending, ended_at=ended_at)) is _Rmw.WRITTEN
