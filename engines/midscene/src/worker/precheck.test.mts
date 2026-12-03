// 建会话前的自检（ADR 0049 决策 7；0048 决策 3、4）：对称 Nova 的 test_precheck.py。运行：node --import tsx --test。
import { test } from "node:test";
import assert from "node:assert";
import * as fs from "node:fs";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import { precheckJob, precheckSchema, precheckTarget, targetLabel } from "../lib/precheck.mjs";
import { WORKER_PROTOCOL_VERSION } from "../lib/job-source.mjs";
import { WORKER_TARGETS } from "./run-scope.mjs";

const DEVICE_TARGETS = [{ device: "desktop", ui_kinds: ["web"] }, { device: "android", ui_kinds: ["web", "app"], max_session_s: 8000 }];
// 只声明桌面网页的 worker（如 Nova Act，或不带设备目标的旧版本）：拒绝分支的消息形态与具体 worker 无关，用注入的 targets 测。
const DESKTOP_ONLY_TARGETS = [{ device: "desktop", ui_kinds: ["web"] }];

test("桌面 job 对真实 WORKER_TARGETS 通过；缺 target 不再当桌面、按版本不一致拒绝", () => {
  assert.equal(precheckTarget({ target: { device: "desktop", uiKind: "web" }, timeoutS: 300 }, WORKER_TARGETS), null);
  assert.equal(precheckTarget({ target: { device: "desktop", uiKind: "web" }, timeoutS: null }, WORKER_TARGETS), null);  // 预算为空：协议允许，core 不再产出
  const msg = precheckTarget({}, WORKER_TARGETS);
  assert.ok(msg !== null && msg.includes("没有带测试目标") && msg.includes("同一版本"));
});

test("job 行的协议版本先于目标核对（ADR 0024）：不等于本 worker 认的（含缺键）即拒绝；本 worker 认的值与跨语言 golden 一致", () => {
  assert.equal(precheckSchema({ schemaVersion: WORKER_PROTOCOL_VERSION }), null);
  assert.ok(precheckSchema({})!.includes("缺失"));
  assert.notEqual(precheckSchema({ schemaVersion: WORKER_PROTOCOL_VERSION + 0.5 }), null);  // 非整数不算版本号
  assert.ok(precheckSchema({ schemaVersion: 1 })!.includes("格式版本是 1"));  // 1 不是任何发行的 worker 协议版本（1.4 的能力自述把它用作自己的格式号，1.4 的 job 行没有这个键）
  assert.notEqual(precheckTarget({ target: [] as unknown as { device: string; uiKind: string } }, WORKER_TARGETS), null);  // 数组不算对象
  assert.ok(precheckSchema({ schemaVersion: WORKER_PROTOCOL_VERSION + 1 })!.includes(`格式版本是 ${WORKER_PROTOCOL_VERSION + 1}`));
  assert.ok(precheckJob({ schemaVersion: WORKER_PROTOCOL_VERSION + 1, target: { device: "ios", uiKind: "app" } }, WORKER_TARGETS)!.includes("格式版本"));
  assert.equal(precheckJob({ schemaVersion: WORKER_PROTOCOL_VERSION, target: { device: "desktop", uiKind: "web" }, timeoutS: null }, WORKER_TARGETS), null);
  const file = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../../fixtures/job-lines.json");
  const jobs = JSON.parse(fs.readFileSync(file, "utf-8")).jobs as Record<string, any>;
  for (const job of Object.values(jobs)) assert.equal(job.schemaVersion, WORKER_PROTOCOL_VERSION);
});

test("设备 job 被只声明桌面网页的 worker 拒绝，消息是产品语言；本 worker 的真实 targets 接受同一个 job", () => {
  const job = { target: { device: "ios", uiKind: "app" }, timeoutS: 1500 };
  const msg = precheckTarget(job, DESKTOP_ONLY_TARGETS);
  assert.equal(msg, "这个 worker 不支持在 iOS 应用上执行测试（它支持：桌面网页）。请改用支持该目标的引擎，或使用与命令行工具同版本的 worker 镜像。");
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
  assert.ok(String(events[0].message).includes("格式版本是 缺失"));
});
