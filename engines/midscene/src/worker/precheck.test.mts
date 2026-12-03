// 建会话前的自检（ADR 0049 决策 7；0048 决策 3、4；0024 的协议版本）：对称 Nova 的 test_precheck.py，拒绝说明与它读同一份跨语言夹具
// engines/fixtures/worker-refusals.json、逐字相等。运行：node --import tsx --test。
import { test } from "node:test";
import assert from "node:assert";
import * as fs from "node:fs";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import { precheckJob, precheckSchema, precheckTarget, targetLabel, type TargetEntry } from "../lib/precheck.mjs";
import { WORKER_PROTOCOL_VERSION } from "../lib/job-source.mjs";
import { WORKER_TARGETS } from "./run-scope.mjs";

const DEVICE_TARGETS = [{ device: "desktop", ui_kinds: ["web"] }, { device: "android", ui_kinds: ["web", "app"], max_session_s: 8000 }];
// 只声明桌面网页的 worker（如 Nova Act，或不带设备目标的旧版本）：拒绝分支的消息形态与具体 worker 无关，用注入的 targets 测。
const DESKTOP_ONLY_TARGETS = [{ device: "desktop", ui_kinds: ["web"] }];
const FIXTURES = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../../fixtures");
const REFUSALS = JSON.parse(fs.readFileSync(path.join(FIXTURES, "worker-refusals.json"), "utf-8")) as {
  worker_protocol_version: number;
  targets: TargetEntry[];
  job_cases: Array<{ name: string; job: Record<string, unknown>; message: string | null }>;
};

test("桌面 job 对真实 WORKER_TARGETS 通过", () => {
  assert.equal(precheckTarget({ target: { device: "desktop", uiKind: "web" }, timeoutS: 300 }, WORKER_TARGETS), null);
  assert.equal(precheckTarget({ target: { device: "desktop", uiKind: "web" }, timeoutS: null }, WORKER_TARGETS), null);  // 预算为空：协议允许，core 不再产出
});

test("同一个 job 交给两个 worker 得到同一句（跨语言夹具逐条相等）：版本不同只在两边都有值时说，没有记下与不是整数各是一句；先核协议版本、再核 target；缺 target 不当作桌面；各句只陈述事实", () => {
  assert.ok(REFUSALS.job_cases.length > 0);
  for (const c of REFUSALS.job_cases) {
    assert.equal(precheckJob(c.job as Parameters<typeof precheckJob>[0], REFUSALS.targets), c.message, c.name);
  }
});

test("core 的官方事件样本里执行前失败那一条取本 worker 的实际说明（拒绝句改了而样本没跟上时这条失败）", () => {
  const samples = JSON.parse(fs.readFileSync(path.resolve(FIXTURES, "../../core/tests/fixtures/official_worker_events.json"), "utf-8")) as {
    sequences: Array<{ name: string; lines: Array<{ line: string }> }>;
  };
  const seq = samples.sequences.find((s) => s.name === "midscene-device-precheck");
  assert.ok(seq);
  const sampled = JSON.parse(seq.lines[seq.lines.length - 1].line).message;
  const job = { schemaVersion: WORKER_PROTOCOL_VERSION, target: { device: "android", uiKind: "web" }, timeoutS: 99999 };
  assert.equal(sampled, precheckJob(job, WORKER_TARGETS));
});

test("本 worker 的协议版本常量与跨语言 golden、拒绝说明的夹具一致", () => {
  assert.equal(REFUSALS.worker_protocol_version, WORKER_PROTOCOL_VERSION);
  assert.equal(precheckSchema({ schemaVersion: WORKER_PROTOCOL_VERSION }), null);
  const jobs = JSON.parse(fs.readFileSync(path.join(FIXTURES, "job-lines.json"), "utf-8")).jobs as Record<string, any>;
  for (const job of Object.values(jobs)) assert.equal(job.schemaVersion, WORKER_PROTOCOL_VERSION);
});

test("设备 job 被只声明桌面网页的 worker 拒绝，消息是产品语言；本 worker 的真实 targets 接受同一个 job", () => {
  const job = { target: { device: "ios", uiKind: "app" }, timeoutS: 1500 };
  const msg = precheckTarget(job, DESKTOP_ONLY_TARGETS);
  assert.equal(msg, "这个 worker 不支持在 iOS 应用上执行测试（它支持：桌面网页）。请改用支持该目标的引擎。");
  assert.ok(!msg!.includes("ADR") && !msg!.includes("precheck"));
  assert.equal(precheckTarget(job, WORKER_TARGETS), null);
});

test("墙钟预算超过会话上限被拒绝；等于上限、没带预算、桌面无上限都通过", () => {
  const over = precheckTarget({ target: { device: "android", uiKind: "web" }, timeoutS: 9000 }, DEVICE_TARGETS);
  assert.ok(over !== null && over.includes("墙钟预算 9000 秒超过了 Android 网页的会话上限 8000 秒") && over.includes("--default-job-timeout"));
  assert.equal(precheckTarget({ target: { device: "android", uiKind: "web" }, timeoutS: 8000 }, DEVICE_TARGETS), null);
  assert.equal(precheckTarget({ target: { device: "android", uiKind: "web" } }, DEVICE_TARGETS), null);
  assert.equal(precheckTarget({ target: { device: "desktop", uiKind: "web" }, timeoutS: 1e9 }, DEVICE_TARGETS), null);
});

test("设备受支持但界面类型不受支持也被拒绝（与 Nova 侧对称）", () => {
  const msg = precheckTarget({ target: { device: "android", uiKind: "app" } }, [{ device: "android", ui_kinds: ["web"] }]);
  assert.ok(msg !== null && msg.includes("不支持在 Android 应用上"));
});

test("主入口在建会话之前自检：真子进程喂墙钟预算超过会话上限的 android/web job，唯一事件是 scope_done{error, precheck_failed}，退出码 0", async () => {
  const { spawn } = await import("node:child_process");
  const path = await import("node:path");
  const env: Record<string, string> = {};
  for (const k of ["PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "NODE_OPTIONS"]) if (process.env[k] !== undefined) env[k] = process.env[k]!;
  env["AWS_EC2_METADATA_DISABLED"] = "true";
  // 9000 秒（服务商的会话硬上限）大于本 worker 自述的 max_session_s 8880：自检在建会话之前拒绝，不发 scope_started、零会话费用
  const job = { schemaVersion: 2, scope: { id: "dev", name: "dev" }, engine: "midscene", assertionVotes: 1, timeoutS: 9000,
    target: { device: "android", uiKind: "web" }, deviceRequest: null,
    scenarios: [{ id: "d.feature:3", name: "s", steps: [{ index: 0, keyword: "Given", text: "https://x/" }] }] };
  const result = await new Promise<{ code: number | null; out: string; err: string }>((resolve) => {
    const proc = spawn(process.execPath, ["--import", import.meta.resolve("tsx"), path.join(import.meta.dirname, "..", "bin.mts")],
      { env, stdio: ["pipe", "pipe", "pipe"] });
    let out = ""; let err = "";
    proc.stdout.on("data", (d) => { out += d.toString(); });
    proc.stderr.on("data", (d) => { err += d.toString(); });
    proc.on("close", (code) => resolve({ code, out, err }));
    proc.stdin.end(JSON.stringify(job) + "\n");
  });
  assert.equal(result.code, 0, result.err.slice(-800));
  const events = result.out.split("\n").filter((l) => l.startsWith("{") && l.includes('"type"')).map((l) => JSON.parse(l));
  assert.deepEqual(events.map((e) => e.type), ["scope_done"], result.err.slice(-500));
  assert.equal(events[0].status, "error");
  assert.equal(events[0].errorType, "precheck_failed");
  assert.ok(String(events[0].message).includes("超过了 Android 网页的会话上限 8880 秒"), String(events[0].message));
});

test("目标名称与命令行工具同一口径", () => {
  assert.equal(targetLabel("desktop", "web"), "桌面网页");
  assert.equal(targetLabel("android", "app"), "Android 应用");
  assert.equal(targetLabel("ios", "web"), "iOS 网页");
});


test("主入口的版本核对先于读 job 行的任何别的键：缺 schemaVersion 的 job（scenarios 也缺）只得到一条 precheck_failed", async () => {
  const { spawn } = await import("node:child_process");
  const path = await import("node:path");
  const env: Record<string, string> = {};
  for (const k of ["PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "NODE_OPTIONS"]) if (process.env[k] !== undefined) env[k] = process.env[k]!;
  env["AWS_EC2_METADATA_DISABLED"] = "true";
  const job = { scope: { id: "old", name: "old" }, engine: "midscene", assertionVotes: 1 };
  const result = await new Promise<{ code: number | null; out: string; err: string }>((resolve) => {
    const proc = spawn(process.execPath, ["--import", import.meta.resolve("tsx"), path.join(import.meta.dirname, "..", "bin.mts")],
      { env, stdio: ["pipe", "pipe", "pipe"] });
    let out = ""; let err = "";
    proc.stdout.on("data", (d) => { out += d.toString(); });
    proc.stderr.on("data", (d) => { err += d.toString(); });
    proc.on("close", (code) => resolve({ code, out, err }));
    proc.stdin.end(JSON.stringify(job) + "\n");
  });
  assert.equal(result.code, 0, result.err.slice(-800));
  const events = result.out.split("\n").filter((l) => l.startsWith("{") && l.includes('"type"')).map((l) => JSON.parse(l));
  assert.deepEqual(events.map((e) => e.type), ["scope_done"], result.err.slice(-500));
  assert.equal(events[0].scopeId, "old");
  assert.equal(events[0].errorType, "precheck_failed");
  assert.equal(events[0].message, `交给这个 worker 的 job 没有记下 worker 协议版本，这个 worker 是 ${WORKER_PROTOCOL_VERSION}，没有执行这个 job。`);
});
