#!/usr/bin/env python
"""worker 端到端实际运行验证 harness（ADR 0024 worker↔core 协议 / 终止契约 / 0029 act 边界提前上传；跨引擎）。

**这是 opt-in 手动端到端验证脚本，不进 pytest 默认套件**——它真 spawn worker、真喂 job（stdin）、真收
事件流（EVENTS_FD）、真开 AgentCore 会话、真写 S3（**产生真实 AWS 费用、需网络/凭证、单次 ~1-2min**）。它补的是
单测的 mock 覆盖不到、只能真实运行的那层（对齐 CLAUDE.md「绿≠对」）：真 greenlet / 真会话 / 真进程退出码 /
真事件流字节 / 真中断丢失量。纯逻辑回归仍由各引擎单测覆盖（Nova engines/novaact/tests/test_*.py、Midscene engines/midscene/src/worker/*.test.mts、core/tests/ 等）。

**中断只是能力之一**（--interrupt）：--interrupt none 的 baseline 可验「事件流端到端正常 + 三通道分离 +
零行为变化」（如 worker I/O 边缘重构后的回归）；--interrupt <时机> 才验中断韧性。

复现 SubprocessEngine adapter 的 spawn 环境（自建 events pipe + EVENTS_FD、注入产物落点 env + S3 上传 env；
组合根拥有的 worker env——GHERKAI_STEPS_DIR / GHERKAI_NO_ARTIFACTS / GHERKAI_EXTRA_HTTP_HEADERS / GHERKAI_SESSION_WARMUP_URL /
RUN_ID——先经 scrubbed_environ 显式清除，其中 GHERKAI_STEPS_DIR 按 --steps-dir、RUN_ID 按 --run-id 显式注回（与 adapter 两步写法相同），其余三键保持清空。
与 adapter 有两处不同：不注入 GHERKAI_PARENT_PID，宿主没有残留同名变量时 worker 不启用所属进程核验；不另开进程组，
SIGTERM 与 SIGKILL 兜底只发给 worker 进程本身，终端的 Ctrl-C 也会送到 worker。因此「父进程消失视同停止信号」与本机 CLI 的使用方中断
这两条路径不在本 harness 的验证范围内），起真 worker 运行一个 scope，按事件时机外部 SIGTERM 命中中断点，中断后快照：
  - 盘上有什么（NOVA_LOGS_DIR / MIDSCENE_RUN_DIR 递归）
  - S3 有什么（list prefix）
  - 差集（盘有 S3 无）即 **Fargate 容器盘销毁时会丢的**（subprocess 下留本地盘、非真丢）
并测 grace 秒数（SIGTERM→worker 退出实测耗时）、检测 worker 是否 hung（SIGKILL 兜底）。

用法（需 AWS 凭证 + region us-east-1）：
  # 从仓库根运行：
  HARNESS_S3_BUCKET=<你的可写桶> uv run python tools/e2e_harness.py \\
      --engine novaact --feature wikipedia_assertions --interrupt scope_end --run-id verify-1
  # --interrupt: connect(建连中) / act(act 执行到一半) / between(step 边界) / scenario(第一个 scenario 完成后、
  #              下一 scenario 运行中——验 scenario 边界 log 提前上传，需多 scenario feature) / scope_end(flush 前) /
  #              none(baseline 不中断)
  # --steps-dir: 使用方确定性 step 目录（ADR 0037 决策 4），也可经环境变量 HARNESS_STEPS_DIR 给；不给则显式清空，
  #              宿主 export 的 GHERKAI_STEPS_DIR 不生效（与 adapter 同：组合根拥有的键先经 scrubbed_environ 清除，
  #              清单以 gherkai_runtime.compose 的 _COMPOSE_OWNED_WORKER_ENV 为准）；其余 GHERKAI_* 照常继承，
  #              如 GHERKAI_WORKER_<ENGINE>_CMD 仍决定启动哪个 worker，宿主残留的 GHERKAI_PARENT_PID 会原样传给 worker。
  # 桶经环境变量 HARNESS_S3_BUCKET 传（勿硬编码；运行结束后自行清理桶内 <prefix>）。

历史：中断丢失预演、Nova 中断模型改造验证、提前上传验证都用它（实测结论/量级已内联 ADR 0024 终止契约 / 0029 安全点提前上传 / 0032 中断丢失量级）。
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent  # 只用来算 features/ 等仓库内路径；两个包都由 workspace venv 提供

from gherkai_core.scope import plan, PlanConfig, FeatureSource  # noqa: E402
from gherkai_core.wire import job_to_line  # noqa: E402
from gherkai_runtime.compose import scrubbed_environ  # noqa: E402  与 adapter 同一起手式（公开接缝）

BUCKET = os.environ.get("HARNESS_S3_BUCKET")  # 可写桶，经 env 传（勿硬编码账号相关值）
_TMP = Path("/tmp") / "harness-runs"  # 系统临时目录（CLAUDE.md 工作方式「tools/ 是复用工具库」条）


def build_job(feature: str, engine: str, votes: int):
    """复用真实 plan 链路生成 job（不手搓 JSON，防 schema 漂移）。

    取**匹配 `--engine` 的第一个 job** 作靶子（回退 jobs[0]）——否则混引擎 feature（如 engine_routing 用
    @engine: tag 把 scenario 分到不同引擎）下 jobs[0] 可能是另一引擎的 job，会拿它喂错引擎的 worker（worker
    不看 engine tag、照样运行，但语义错乱）。单引擎 feature 下 jobs 全同引擎、此选择就是 jobs[0]，行为不变。
    """
    txt = (REPO / "features" / f"{feature}.feature").read_text(encoding="utf-8")
    fs = FeatureSource(uri=f"features/{feature}.feature", text=txt)
    jobs = plan([fs], PlanConfig(default_engine=engine, default_assertion_votes=votes))
    return next((j for j in jobs if j.engine == engine), jobs[0])


def worker_cmd(engine: str) -> tuple[list[str], str | None]:
    """worker 拉起命令走 `gherkai_runtime.compose.resolve_worker_cmd` 的定位链（ADR 0037 决策 3）——与 CLI 同一真源，
    不再按仓库布局拼路径（曾直指 engines/*/.venv 与 worker/ 脚本，包化后全部失效）。miss → WorkerNotFoundError 带安装指引。
    dev 下 midscene 用 env GHERKAI_WORKER_MIDSCENE_CMD 指向本仓库 `node engines/midscene/dist/bin.mjs`。"""
    from importlib.metadata import PackageNotFoundError, version

    from gherkai_runtime.compose import resolve_worker_cmd  # noqa: E402  harness 与 CLI 同 venv

    try:  # 定位链第四级取命令行工具自己的发行版本（与 CLI 同一取法）；没有装成包时取不到，第四级跳过
        cli_version = version("gherkai")
    except PackageNotFoundError:
        cli_version = None
    wc = resolve_worker_cmd(engine, version=cli_version)
    return list(wc.cmd), wc.cwd


def snapshot_disk(run_dir: Path) -> list[tuple[str, int]]:
    out = []
    if run_dir.exists():
        for f in sorted(run_dir.rglob("*")):
            if f.is_file():
                out.append((str(f.relative_to(run_dir)), f.stat().st_size))
    return out


def snapshot_s3(prefix: str) -> list[tuple[str, int]]:
    import boto3
    s3 = boto3.client("s3", region_name="us-east-1")
    out, token = [], None
    while True:
        kw = {"Bucket": BUCKET, "Prefix": prefix}
        if token:
            kw["ContinuationToken"] = token
        resp = s3.list_objects_v2(**kw)
        for o in resp.get("Contents", []):
            rel = o["Key"][len(prefix):] if o["Key"].startswith(prefix) else o["Key"]
            out.append((rel, o["Size"]))
        if resp.get("IsTruncated"):
            token = resp["NextContinuationToken"]
        else:
            break
    return sorted(out)


def run(engine: str, feature: str, votes: int, interrupt: str, run_id: str, grace_cap: float,
        steps_dir: str | None = None):
    from gherkai_runtime.names import ARTIFACT_SUBDIR  # 子目录名单点（与三宿主同名，ADR 0029）——harness 的产物目录由此与生产布局同名
    if not BUCKET:
        sys.exit("错误：需经环境变量 HARNESS_S3_BUCKET 提供可写 S3 桶")
    job = build_job(feature, engine, votes)
    cmd, cwd = worker_cmd(engine)

    run_dir = _TMP / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    if engine == "novaact":
        artifact_dir, local_key = run_dir / ARTIFACT_SUBDIR["novaact"], "NOVA_LOGS_DIR"
    else:
        artifact_dir, local_key = run_dir / ARTIFACT_SUBDIR["midscene"], "MIDSCENE_RUN_DIR"
    artifact_dir.mkdir(parents=True, exist_ok=True)
    prefix = f"harness/{run_id}/"

    events_r, events_w = os.pipe()
    env = {**scrubbed_environ(), local_key: str(artifact_dir),
           "ARTIFACT_S3_BUCKET": BUCKET, "ARTIFACT_S3_PREFIX": prefix,
           "EVENTS_FD": str(events_w), "AWS_REGION": "us-east-1"}
    # steps 目录与 `compose.build_engines` 写法相同的两步：`scrubbed_environ` 已显式清掉宿主继承值，这里按参数显式注回
    # 绝对路径。只有清除没有注回的话，「使用方 steps 目录在真 worker 下被加载」这条就验不了，而且是静默验不了
    # （加载失败 worker 会降级成 AI step，看不出差别）。
    if steps_dir:
        resolved_steps = Path(steps_dir).expanduser().resolve()
        if not resolved_steps.is_dir():
            sys.exit(f"错误：--steps-dir 指向的目录不存在：{resolved_steps}")
        env["GHERKAI_STEPS_DIR"] = str(resolved_steps)
    # 本 run 的 id 同样两步：`scrubbed_environ` 清掉宿主值，这里按 --run-id 注回（ADR 0024「run_id + scope_id 注入 worker」条）。
    # 两个 worker 用它编码会话名的 run 段（ADR 0051 决策 3、4），缺了它在建会话前即以 1 退出。
    env["RUN_ID"] = run_id

    # 回显注入后的 steps 目录（未给时打 None，表示已显式清空）：操作者一眼看出宿主 export 没有越过参数。
    print(f"[harness] engine={engine} feature={feature} interrupt={interrupt} run_id={run_id} "
          f"steps_dir={env.get('GHERKAI_STEPS_DIR')}", flush=True)
    print(f"[harness] scope={job.scope_id} scenarios={len(job.scenarios)} "
          f"steps={sum(len(s.steps) for s in job.scenarios)}", flush=True)

    proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8", bufsize=1,
                            pass_fds=(events_w,))
    os.close(events_w)

    def log_pump(stream, tag):
        for line in stream:
            print(f"[worker {tag}] {line.rstrip()}", flush=True)

    # 先起 pump、再写 stdin：与 `SubprocessEngine.run_scope` 同序（理由见该 adapter 同处注释——大 job 写 stdin
    # 阻塞 × worker 读 stdin 前先吐 stdout 噪声，即父子互锁）。这一顺序须与 adapter 相同（harness 与 adapter 的 spawn 环境
    # 有两处已知不同，见模块 docstring，均不涉及这一顺序），顺序分叉会让这里运行得出的中断/丢失结论不可迁移到生产路径。
    threading.Thread(target=log_pump, args=(proc.stdout, "out"), daemon=True).start()
    threading.Thread(target=log_pump, args=(proc.stderr, "err"), daemon=True).start()

    proc.stdin.write(job_to_line(job) + "\n")
    proc.stdin.flush()
    proc.stdin.close()

    # t0 是事件/grace 相对时刻的基线，固定在「job 写完」这一刻（别跟着 pump 上移，否则实测时刻与历史报告不可比）
    events, t0 = [], time.monotonic()
    kill_sent = {"t": None, "phase": None}
    hung = {"v": False}
    lock = threading.Lock()

    def _watchdog():
        deadline = kill_sent["t"] + grace_cap
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return
            time.sleep(0.2)
        if proc.poll() is None:
            hung["v"] = True
            print(f"[harness] !!! worker HUNG > grace_cap={grace_cap}s — SIGKILL backstop", flush=True)
            proc.kill()

    def do_kill(phase):
        with lock:
            if kill_sent["t"] is not None:
                return
            if proc.poll() is not None:
                # Popen.send_signal 对已退出的子进程是静默 no-op：不记账，否则 kill_phase 非空却没真投递 → 假阳性样本
                print("[harness] 中断时机到点但 worker 已退出，未发 SIGTERM（无效样本）", flush=True)
                return
            kill_sent["t"], kill_sent["phase"] = time.monotonic(), phase
        print(f"[harness] >>> SIGTERM sent at phase={phase} (t={kill_sent['t']-t0:.2f}s)", flush=True)
        proc.send_signal(signal.SIGTERM)
        threading.Thread(target=_watchdog, daemon=True).start()

    if interrupt == "connect":
        threading.Timer(2.0, lambda: do_kill("connect")
                        if not any(e[1].get("type") == "scope_started" for e in events) else None).start()

    n_scen = len(job.scenarios)
    step_started = step_done = scen_done = 0
    events_fd = os.fdopen(events_r, "r", encoding="utf-8")
    for line in events_fd:
        line = line.removesuffix("\n")
        try:
            ev = json.loads(line)
        except json.JSONDecodeError as e:
            # 产品在这样的一行处截断事件流、停掉这个 job（空行与只有空白的行同样）；这里只把它报出来、照常往下读
            print(f"[harness] 事件行解析不出（产品会停掉这个 job、记为 error）：{e}: {line[:120]!r}", flush=True)
            continue
        events.append((time.monotonic() - t0, ev))
        et = ev.get("type")
        print(f"[harness] event t={time.monotonic()-t0:.2f}s {et}", flush=True)
        if et == "step_started":
            step_started += 1
            if interrupt == "act" and step_started == 1:
                threading.Timer(3.0, lambda: do_kill("act_midway")).start()
        elif et == "step_done":
            step_done += 1
            if interrupt == "between" and step_done == 1:
                do_kill("between_steps")
        elif et == "scenario_done":
            scen_done += 1
            # scenario 边界提前上传的验证时机（ADR 0029「第四级」，Midscene 单引擎）：第一个 scenario 完成后延迟 kill——
            # 让 scenario1 的 snapshotLogs 在其 scenario_done 后执行完毕（log 进 S3）、scenario2 起来，SIGTERM 落在
            # scenario2 运行中。验证：S3 应已有 scenario1 期间的 log（对照单 scenario scope_end 中断 S3 log=0）。
            # 需所选 job（匹配 --engine 的第一个 job，见 build_job）有 >1 scenario——即**多 scenario 归一个 @scope 的 feature**
            # （如 concurrency_and_scope 的 @scope:browse）；无 @scope tag 的 scenario 各自独立成单 scenario scope（ADR 0025）、
            # 所选 job 只含 1 个 scenario、此时机不触发（退化成 baseline、无效样本）。选 feature 前用 gherkai_core.scope.plan
            # 确认匹配本引擎的第一个 job 的 scenario 数。
            if interrupt == "scenario" and scen_done == 1 and n_scen > 1:
                threading.Timer(3.0, lambda: do_kill("after_scenario1")).start()
            if interrupt == "scope_end" and scen_done == n_scen:
                do_kill("scope_end")

    proc.wait()
    grace_s = (time.monotonic() - kill_sent["t"]) if kill_sent["t"] else None

    time.sleep(1.0)  # S3 list 最终一致
    disk = snapshot_disk(artifact_dir)
    s3 = snapshot_s3(prefix)
    art_prefix = artifact_dir.name + "/"
    disk_as_s3 = {art_prefix + n for n, _ in disk}
    s3_names = {n for n, _ in s3}
    lost = sorted(disk_as_s3 - s3_names)  # 盘有 S3 无 → Fargate 会丢

    # 样本有效性（防假阳性）：`n_lost=0` 只在**确实产生过可丢的产物**时才有意义。若盘和 S3 都空——中断落得
    # 太早（产物还没写盘、S3 也没提前上传），此时 n_lost=0 是「没东西可丢」而非「提前上传救回了」，**不构成有效的
    # 丢失/提前上传测量样本**。判据：盘或 S3 上有产物才算有效样本（实测中遇到过：Midscene act 时机中断太早、盘空、
    # n_lost=0 曾被误读成提前上传生效，实为无效样本）。
    produced = bool(disk) or bool(s3)
    # 第二类无效样本：**选了中断时机、但该时机根本没触发**（一路退化成 baseline）。两条已知路径：
    #   · --interrupt scenario 撞上单 scenario scope（n_scen=1，见上 scenario_done 分支的条件）；
    #   · --interrupt connect 的 2s 定时器发现 scope_started 已到（建连快于 2s）。
    # 此时 n_lost=0 与提前上传无关，报告里只有 kill_phase=null 一个线索——别让它躺着靠人眼捞。
    interrupted = kill_sent["t"] is not None
    sample_valid = produced and (interrupt == "none" or interrupted)
    if not produced:
        note = "无效样本：中断过早，盘与 S3 均无产物，n_lost=0 是『没东西可丢』非『提前上传救回』——换更晚的中断时机重新运行"
    elif interrupt != "none" and not interrupted:
        note = (f"无效样本：选了 --interrupt {interrupt} 但该时机未触发（未发 SIGTERM、全程退化为 baseline），"
                "n_lost=0 不构成提前上传证据——换时机，或换『多 scenario 归一个 @scope』的 feature 重新运行")
    elif len(lost) == 0:
        note = "有效样本：产生了产物且 n_lost=0 → 提前上传/正常上传真救回（非假阳性）"
    else:
        note = f"有效样本：丢失 {len(lost)} 文件 / {sum(sz for n, sz in disk if art_prefix + n in set(lost))} 字节"

    report = {
        "engine": engine, "feature": feature, "interrupt": interrupt, "run_id": run_id,
        "exit_code": proc.returncode, "grace_s": round(grace_s, 3) if grace_s else None,
        "hung": hung["v"], "kill_phase": kill_sent["phase"],
        "counts": {"step_started": step_started, "step_done": step_done,
                   "scenario_done": scen_done, "n_scenarios": n_scen},
        "scope_done_emitted": any(e[1].get("type") == "scope_done" for e in events),
        "disk_files": disk, "s3_files": s3,
        "lost_on_fargate": lost, "n_lost": len(lost),
        "bytes_lost": sum(sz for n, sz in disk if art_prefix + n in set(lost)),
        "sample_valid": sample_valid, "sample_note": note,
    }
    print("=== HARNESS_REPORT_JSON ===", flush=True)
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    if not sample_valid:
        print(f"[harness] ⚠️ {note}", flush=True)
    return report


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="worker 端到端实际运行验证 harness（opt-in、产生真实 AWS 费用；中断只是能力之一）")
    ap.add_argument("--engine", choices=["novaact", "midscene"], default="novaact")
    ap.add_argument("--feature", default="wikipedia_assertions")
    ap.add_argument("--votes", type=int, default=1, choices=range(1, 6))
    ap.add_argument("--interrupt", choices=["connect", "act", "between", "scenario", "scope_end", "none"],
                    default="none")
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--grace-cap", type=float, default=30.0)
    ap.add_argument("--steps-dir", default=os.environ.get("HARNESS_STEPS_DIR"),
                    help="使用方确定性 step 目录（缺省取环境变量 HARNESS_STEPS_DIR；不给则 worker 一侧无使用方 step）")
    a = ap.parse_args()
    run(a.engine, a.feature, a.votes, a.interrupt, a.run_id, a.grace_cap, a.steps_dir)
