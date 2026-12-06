// ArtifactUploader 单测（ADR 0029 第一期，对称 Nova 的 test_artifact_upload.py）：
// 整目录上传 + 删本地 + reportRef 报 s3://，无落点 env 时 no-op 报 file://。mock S3 client（不连真 AWS）。
// 运行：node --import tsx --test worker/artifact-upload.test.ts（已接入 npm test 的 worker/*.test.ts）。
//
// 重点护 ADR 0029：key 镜像 run 树、ref 逐字一致、两级时机（reportRef 实时传不删 / flush 传剩余+全成功删整目录）、
// 整目录传不按文件挑（抗 SDK 升级）、失败护栏（reportRef 抛 / 剩余吞但不删目录）、no-op 报 file://。
import { test } from "node:test";
import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { ArtifactUploader, DEVICE_SESSION_BASENAME, QUEUE_GENERIC_NOUN, queuedFileNoun } from "../lib/artifact-upload.mjs";
import { DEVICE_SESSION_FILE } from "../device/device-session.mjs";

// 塞 mock S3 client（记录 send 的 key；failKeys 里的 key 抛错），绕过真 aws-sdk。返回纯 key 数组（老测试直接
// deepEqual 用）。send 的第二参 options（含 abortSignal）另记到 client.sendOpts 上，供超时 plumbing 断言读
// （uploadOne 给 send 传 { abortSignal: AbortSignal.timeout(...) }，mock 曾丢弃第二参 → 漏传也照绿，绿≠对 CLAUDE.md）。
function withMockClient(u: ArtifactUploader, opts: { failKeys?: string[] } = {}): string[] {
  const keys: string[] = [];
  const sendOpts: any[] = [];
  const inputs: any[] = [];
  (u as any).client = {
    sendOpts,  // 新测试经 (u as any).client.sendOpts 读第二参，不污染返回的 keys 数组（deepEqual 友好）
    inputs,    // 同理：整个 PutObject input（ContentType 断言用）另记，keys 仍是纯 key 数组
    send: async (cmd: any, options?: any) => {
      keys.push(cmd.input.Key);
      inputs.push(cmd.input);
      sendOpts.push(options);
      if ((opts.failKeys ?? []).includes(cmd.input.Key)) throw new Error("s3 fail");
      return {};
    },
  };
  return keys;
}

function tmproot(): string {
  return fs.mkdtempSync(path.join(os.tmpdir(), "artup-"));
}

// ---- no-op（无 ARTIFACT_S3_BUCKET）：报 file://、不上传、不删、flush 是 no-op ----
test("no-op reports file:// and does not touch local", async () => {
  const root = tmproot();
  const f = path.join(root, "midscene-run", "report", "x.html");
  fs.mkdirSync(path.dirname(f), { recursive: true });
  fs.writeFileSync(f, "html");
  delete process.env.ARTIFACT_S3_BUCKET;
  const u = ArtifactUploader.fromEnv();
  assert.equal(u.enabled, false);
  assert.equal(await u.toReportRef(f), `file://${f}`);  // 裸拼 file://（与 Nova 对称、保旧行为）
  await u.flushAndCleanup(path.join(root, "midscene-run"), () => false);
  assert.ok(fs.existsSync(f));  // no-op 不碰本地
});

// ---- toReportRef：实时传（不删）、key 镜像 run 树、ref 逐字一致 ----
test("toReportRef uploads realtime, key mirrors tree, ref matches key, no delete", async () => {
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid");
  const rep = path.join(runDir, "midscene-run", "report");
  fs.mkdirSync(rep, { recursive: true });
  const f = path.join(rep, "x.html");
  fs.writeFileSync(f, "html");
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const keys = withMockClient(u);
  const ref = await u.toReportRef(f);
  const expectedKey = "reports/rid/midscene-run/report/x.html";
  assert.deepEqual(keys, [expectedKey]);            // 实时传、key 镜像 run 树
  assert.equal(ref, `s3://bkt/${expectedKey}`);     // ref 与 key 逐字一致（0029 主验）
  assert.ok(fs.existsSync(f));                       // 实时传**不删**（留到 flush）
});

// ---- flushAndCleanup：传剩余（跳过已传）+ 全成功删整目录（整目录传、不按文件挑）----
test("flush uploads rest, skips uploaded, deletes whole dir", async () => {
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid");
  const msDir = path.join(runDir, "midscene-run");
  const rep = path.join(msDir, "report");
  fs.mkdirSync(rep, { recursive: true });
  const html = path.join(rep, "x.html"); fs.writeFileSync(html, "html");   // reportRef 文件（实时传）
  const logDir = path.join(msDir, "log"); fs.mkdirSync(logDir);
  const log = path.join(logDir, "ai-call.log"); fs.writeFileSync(log, "log");  // 剩余（flush 传，非产物也传）
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const keys = withMockClient(u);
  await u.toReportRef(html);           // 实时传 html
  await u.flushAndCleanup(msDir, () => false);
  // html 只传一次（实时；flush 跳过）；log 由 flush 传（整目录、不按文件挑）
  assert.equal(keys.filter((k) => k.endsWith("report/x.html")).length, 1);
  assert.ok(keys.includes("reports/rid/midscene-run/log/ai-call.log"));
  assert.ok(!fs.existsSync(msDir));  // 全成功 → 整目录删（本地零残留，含 log/）
});

// ---- 幂等：已成功传的文件再调 toReportRef → 不重传（对称 Nova，ADR 0029 幂等去重）----
test("toReportRef idempotent, no re-upload", async () => {
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid");
  const rep = path.join(runDir, "midscene-run", "report");
  fs.mkdirSync(rep, { recursive: true });
  const f = path.join(rep, "x.html");
  fs.writeFileSync(f, "html");
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const keys = withMockClient(u);
  const ref1 = await u.toReportRef(f);  // 首次真传
  const ref2 = await u.toReportRef(f);  // 再调：幂等短路
  assert.equal(ref1, ref2);
  assert.equal(keys.length, 1, "已传文件再调不应重复 upload");
});

// ---- reportRef 实时传失败 → 抛（可观测），本地不删 ----
test("toReportRef upload failure raises and keeps local", async () => {
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid");
  const f = path.join(runDir, "midscene-run", "report", "x.html");
  fs.mkdirSync(path.dirname(f), { recursive: true });
  fs.writeFileSync(f, "html");
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  withMockClient(u, { failKeys: ["reports/rid/midscene-run/report/x.html"] });
  await assert.rejects(() => u.toReportRef(f), /s3 fail/);
  assert.ok(fs.existsSync(f));  // 失败不删
});

// ---- 剩余 flush 失败 → 吞掉，但整目录不删（护栏：产物不丢）----
test("flush failure swallowed but dir kept", async () => {
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid");
  const msDir = path.join(runDir, "midscene-run");
  const rep = path.join(msDir, "report");
  fs.mkdirSync(rep, { recursive: true });
  const html = path.join(rep, "x.html"); fs.writeFileSync(html, "html");
  const logDir = path.join(msDir, "log"); fs.mkdirSync(logDir);
  const log = path.join(logDir, "ai.log"); fs.writeFileSync(log, "log");
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  withMockClient(u, { failKeys: ["reports/rid/midscene-run/log/ai.log"] });  // 剩余 log 上传失败
  await u.toReportRef(html);            // 实时传 html（成功）
  await u.flushAndCleanup(msDir, () => false);        // 传 log 失败 → 吞掉、不抛
  assert.ok(fs.existsSync(msDir));       // 整目录保留（产物不丢）
  assert.ok(fs.existsSync(html) && fs.existsSync(log));
});

// ---- 进入终结之后 flush 让位（ADR 0051 决策 5「进入终结之后主流程让位」）：stopRequested 在每个文件之前、单个文件失败后的重试之前与
// 删目录之前读；已在途的那个文件照常传完 ----
function flushTree(names: string[]): { runDir: string; msDir: string; files: string[] } {
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid");
  const msDir = path.join(runDir, "midscene-run");
  const logDir = path.join(msDir, "log");
  fs.mkdirSync(logDir, { recursive: true });
  const files = names.map((n) => { const f = path.join(logDir, n); fs.writeFileSync(f, n); return f; });
  return { runDir, msDir, files };
}

test("flush：第一个文件在途时进入终结 → 它照常传完，不再发起下一个文件，目录不删", async () => {
  const { runDir, msDir, files } = flushTree(["a.log", "b.log", "c.log"]);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  let stop = false;
  const keys: string[] = [];
  (u as any).client = { send: async (cmd: any) => { keys.push(cmd.input.Key); stop = true; return {}; } };  // 第一个上传期间进入终结
  await u.flushAndCleanup(msDir, () => stop);
  assert.equal(keys.length, 1, `进入终结之后不再发起下一个文件，实际发起 ${keys.length} 个`);
  assert.ok(fs.existsSync(msDir) && files.every((f) => fs.existsSync(f)), "进入终结之后不删运行目录，产物留在本地");
});

test("flush：单个文件首传失败、失败期间进入终结 → 不再重试（重试之前读终结标志）", async () => {
  const { runDir, msDir } = flushTree(["a.log"]);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  let stop = false;
  let sends = 0;
  (u as any).client = { send: async () => { sends++; stop = true; throw new Error("s3 fail"); } };
  await u.flushAndCleanup(msDir, () => stop);
  assert.equal(sends, 1, "首传失败之后已进入终结：不发起那次重试");
  assert.ok(fs.existsSync(msDir));
});

test("flush：最后一个文件在途时进入终结 → 全部上传成功也不删目录", async () => {
  const { runDir, msDir, files } = flushTree(["a.log", "b.log"]);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  let stop = false;
  const keys: string[] = [];
  (u as any).client = { send: async (cmd: any) => { keys.push(cmd.input.Key); if (keys.length === 2) stop = true; return {}; } };
  await u.flushAndCleanup(msDir, () => stop);
  assert.equal(keys.length, 2, "两个文件都已发起并传完");
  assert.ok(fs.existsSync(msDir) && files.every((f) => fs.existsSync(f)), "收尾序列还要读这个目录：不删");
});

test("后台队列不读终结标志：单个文件失败照常重试一次（停止路径的排空等的就是这条队列）", async () => {
  const { runDir, files } = flushTree(["shot.png"]);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  let sends = 0;
  (u as any).client = { send: async () => { sends++; if (sends === 1) throw new Error("s3 fail"); return {}; } };
  u.logFn = () => {};
  u.enqueue(files);
  assert.equal(await u.drain(1000), true);
  assert.equal(sends, 2, "首传失败后重试一次");
});

// ---- fromEnv：读注入 env，runDir 取 MIDSCENE_RUN_DIR 的父级 ----
test("fromEnv enabled when bucket set, runDir = MIDSCENE_RUN_DIR parent", () => {
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid", "midscene-run");
  process.env.ARTIFACT_S3_BUCKET = "bkt";
  process.env.ARTIFACT_S3_PREFIX = "reports/rid/";
  process.env.MIDSCENE_RUN_DIR = runDir;
  const u = ArtifactUploader.fromEnv();
  assert.equal(u.enabled, true);
  assert.equal((u as any).bucket, "bkt");
  assert.equal((u as any).runDir, path.dirname(runDir));  // run 树根即 MIDSCENE_RUN_DIR 的父级
  delete process.env.ARTIFACT_S3_BUCKET;
  delete process.env.ARTIFACT_S3_PREFIX;
  delete process.env.MIDSCENE_RUN_DIR;
});


// ---- snapshotReport（act 边界提前上传，ADR 0029）：overwrite 同 key、不记 uploaded、不删目录 ----
test("snapshotReport overwrites same key, does not touch uploaded ledger", async () => {
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid");
  const rep = path.join(runDir, "midscene-run", "report");
  fs.mkdirSync(rep, { recursive: true });
  const f = path.join(rep, "report.html");
  fs.writeFileSync(f, "html-v1");
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const keys = withMockClient(u);
  const K = "reports/rid/midscene-run/report/report.html";
  // 连传 3 次（模拟每 step_done 提前上传增量增长的 report）→ 同 key overwrite 3 次
  await u.snapshotReport(f);
  await u.snapshotReport(f);
  await u.snapshotReport(f);
  assert.deepEqual(keys, [K, K, K]);  // 绕幂等守卫、同 key overwrite（非短路）
  // 不记 uploaded → 随后 toReportRef 仍真传权威终版（第 4 次同 key）、且返回 s3:// ref
  const ref = await u.toReportRef(f);
  assert.equal(ref, `s3://bkt/${K}`);
  assert.equal(keys.length, 4, "snapshot 不记 uploaded → toReportRef 不被短路、仍传一次");
});

test("snapshotReport keeps dir (never rmSync)", async () => {
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid");
  const msDir = path.join(runDir, "midscene-run");
  const rep = path.join(msDir, "report");
  fs.mkdirSync(rep, { recursive: true });
  const f = path.join(rep, "report.html"); fs.writeFileSync(f, "html");
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  withMockClient(u);
  await u.snapshotReport(f);
  assert.ok(fs.existsSync(msDir));  // 提前上传绝不删目录（不误删在写的 report）
  assert.ok(fs.existsSync(f));
});

test("snapshotReport no-op when not enabled", async () => {
  const root = tmproot();
  const f = path.join(root, "report.html"); fs.writeFileSync(f, "html");
  delete process.env.ARTIFACT_S3_BUCKET;
  const u = ArtifactUploader.fromEnv();  // 无 bucket → no-op
  assert.equal(u.enabled, false);
  const keys = withMockClient(u);
  await u.snapshotReport(f);  // 不上传、不抛
  assert.deepEqual(keys, []);
});

test("snapshotReport raises on upload failure (worker swallows)", async () => {
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid");
  const rep = path.join(runDir, "midscene-run", "report");
  fs.mkdirSync(rep, { recursive: true });
  const f = path.join(rep, "report.html"); fs.writeFileSync(f, "html");
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  withMockClient(u, { failKeys: ["reports/rid/midscene-run/report/report.html"] });
  await assert.rejects(() => u.snapshotReport(f), /s3 fail/);  // 原样抛（lib 纯净、交 worker 吞）
});


// ---- snapshotLogs（scenario 边界提前上传 log，ADR 0029 上传时机第四级）：多文件 + mtime 去重 + 总预算 + 逐文件吞失败 ----
// 建一个 log 目录、塞若干 .log 文件，给定 mtime。返回 { logDir, mk(name, content, mtimeSec) }。
function mkLogDir(): { logDir: string; runDir: string; mk: (name: string, content: string, mtimeSec: number) => string } {
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid");
  const logDir = path.join(runDir, "midscene-run", "log");
  fs.mkdirSync(logDir, { recursive: true });
  const mk = (name: string, content: string, mtimeSec: number) => {
    const p = path.join(logDir, name);
    fs.writeFileSync(p, content);
    fs.utimesSync(p, mtimeSec, mtimeSec);
    return p;
  };
  return { logDir, runDir, mk };
}

test("snapshotLogs uploads all log files, keys mirror tree, overwrites same key (bypass uploaded)", async () => {
  const { logDir, runDir, mk } = mkLogDir();
  mk("ai-call.log", "a", 1000);
  mk("planning.log", "b", 1000);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const keys = withMockClient(u);
  const seen = new Map<string, number>();
  await u.snapshotLogs(logDir, seen, 5000, () => false);
  assert.deepEqual(
    keys.sort(),
    ["reports/rid/midscene-run/log/ai-call.log", "reports/rid/midscene-run/log/planning.log"],
  );
  // 不记 uploaded → scope 末 flush 仍会传（这里验 uploaded 账本没被污染）
  assert.equal((u as any).uploaded.size, 0, "snapshotLogs 不记 uploaded");
  // 目录仍在（绝不 rmSync）
  assert.ok(fs.existsSync(logDir));
});

test("snapshotLogs mtime 去重：未变文件不重传，变了才重传", async () => {
  const { logDir, runDir, mk } = mkLogDir();
  const p = mk("ai-call.log", "v1", 1000);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const keys = withMockClient(u);
  const seen = new Map<string, number>();
  await u.snapshotLogs(logDir, seen, 5000, () => false);       // 首次传
  await u.snapshotLogs(logDir, seen, 5000, () => false);       // mtime 未变 → 跳过
  assert.equal(keys.length, 1, "第二次 mtime 未变 → 去重跳过");
  // log 增长（append）+ mtime 变 → 重传
  fs.writeFileSync(p, "v1-and-more");
  fs.utimesSync(p, 2000, 2000);
  await u.snapshotLogs(logDir, seen, 5000, () => false);
  assert.equal(keys.length, 2, "mtime 变 → 重传一次（overwrite 同 key）");
  assert.ok(keys.every((k) => k === "reports/rid/midscene-run/log/ai-call.log"));
});

test("snapshotLogs 逐文件吞失败：某 log 传失败不饿死其余、失败的不记 seen（下轮重试）", async () => {
  const { logDir, runDir, mk } = mkLogDir();
  mk("good.log", "g", 1000);
  mk("bad.log", "b", 1000);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const keys = withMockClient(u, { failKeys: ["reports/rid/midscene-run/log/bad.log"] });
  const seen = new Map<string, number>();
  await u.snapshotLogs(logDir, seen, 5000, () => false);  // bad 抛、good 照传（不整体抛）
  assert.ok(keys.includes("reports/rid/midscene-run/log/good.log"), "good 照传");
  assert.ok(keys.includes("reports/rid/midscene-run/log/bad.log"), "bad 尝试过");
  // good 记 seen、bad 没记 → 下轮 good 跳过、bad 重试
  const before = keys.length;
  await u.snapshotLogs(logDir, seen, 5000, () => false);
  const retried = keys.slice(before);
  assert.deepEqual(retried, ["reports/rid/midscene-run/log/bad.log"], "下轮只重试失败的 bad，good 已 seen 跳过");
});

test("snapshotLogs 总墙钟预算：budgetMs=0 → 一个都不传", async () => {
  const { logDir, runDir, mk } = mkLogDir();
  mk("a.log", "a", 1000);
  mk("b.log", "b", 1000);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const keys = withMockClient(u);
  const seen = new Map<string, number>();
  await u.snapshotLogs(logDir, seen, 0, () => false);  // 预算 0 → 循环首行即超 deadline、break
  assert.equal(keys.length, 0, "budgetMs=0 → 放弃全部（best-effort）");
});

test("snapshotLogs：第一个文件在途时进入终结 → 不再发起下一个文件（ADR 0051 决策 5「进入终结之后主流程让位」）", async () => {
  const { logDir, runDir, mk } = mkLogDir();
  for (const n of ["a.log", "b.log", "c.log"]) mk(n, n, 1000);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  let stop = false;
  const keys: string[] = [];
  (u as any).client = { send: async (cmd: any) => { keys.push(cmd.input.Key); stop = true; return {}; } };
  const seen = new Map<string, number>();
  await u.snapshotLogs(logDir, seen, 5000, () => stop);
  assert.equal(keys.length, 1, `进入终结之后不再发起下一个文件，实际发起 ${keys.length} 个`);
  assert.equal(seen.size, 1, "已在途的那个照常传完、记 seen");
});

test("snapshotLogs no-op when not enabled / log 目录不存在", async () => {
  // no-op：无 bucket
  delete process.env.ARTIFACT_S3_BUCKET;
  const u1 = ArtifactUploader.fromEnv();
  const keys1 = withMockClient(u1);
  await u1.snapshotLogs("/nonexistent/log", new Map(), 5000, () => false);
  assert.deepEqual(keys1, []);
  // enabled 但 log 目录不存在 → 直接返回、不抛
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid");
  const u2 = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const keys2 = withMockClient(u2);
  await u2.snapshotLogs(path.join(runDir, "midscene-run", "log"), new Map(), 5000, () => false);
  assert.deepEqual(keys2, [], "log 目录不存在 → no-op");
});

// ---- 上传超时 plumbing（ADR 0029「上传必须套超时」）：uploadOne 给 send 传 AbortSignal，防漏传/写错照绿 ----
test("uploadOne passes an AbortSignal to send (退出时间有界 plumbing)", async () => {
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid");
  const rep = path.join(runDir, "midscene-run", "report");
  fs.mkdirSync(rep, { recursive: true });
  const f = path.join(rep, "report.html"); fs.writeFileSync(f, "html");
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  withMockClient(u);
  await u.snapshotReport(f);  // 任一走 uploadOne 的路径
  // send 第二参必须含 abortSignal（AbortSignal.timeout 造的），且发起时未 aborted——锁住超时 plumbing 不被误删。
  const opts = (u as any).client.sendOpts[0];
  assert.ok(opts && opts.abortSignal, "send 第二参须含 abortSignal（uploadOne 的超时封顶）");
  assert.equal(opts.abortSignal.aborted, false, "发起上传时 signal 未 aborted");
  assert.equal(typeof opts.abortSignal.addEventListener, "function", "是真 AbortSignal");
});

// ---- budget 中间态（退化网络护栏实际工作点）：传了 k 个后墙钟超预算 → break，只传部分、未传的不进 seen ----
test("snapshotLogs 预算中途耗尽：传部分后 break，未传的仍可下轮重试", async () => {
  const { logDir, runDir, mk } = mkLogDir();
  for (const n of ["a.log", "b.log", "c.log"]) mk(n, n, 1000);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  // mock send：每次消耗预算——第 1 个成功后就把墙钟推过 deadline（用可控延迟模拟，不靠真时钟）。
  // 这里用「传满 1 个就让后续 Date.now 越界」不易注入，改测更本质的因果：budgetMs 极小 + 每次 send 真耗时。
  let sent = 0;
  (u as any).client = {
    send: async () => {
      sent++;
      // 阻塞一小段真实时间，使循环顶 Date.now() 在若干次后越过 deadline（deadline 检查在循环顶、uploadOne 前）。
      await new Promise((r) => setTimeout(r, 40));
      return {};
    },
  };
  const seen = new Map<string, number>();
  await u.snapshotLogs(logDir, seen, 50, () => false);  // 预算 50ms、每次 send 40ms → 传 1~2 个后循环顶越界 break
  assert.ok(sent >= 1 && sent < 3, `预算中途耗尽应传部分（1~2 个）、非全部，实传 ${sent}`);
  assert.equal(seen.size, sent, "只有真传成功的记 seen，未传的不进 seen（下轮/scope 末 flush 可重试）");
});

test("半注入（有桶缺 MIDSCENE_RUN_DIR）→ 装配矛盾 fail-loud（ADR 0033：静默 no-op 产物必丢）", () => {
  const saved = { b: process.env.ARTIFACT_S3_BUCKET, d: process.env.MIDSCENE_RUN_DIR };
  try {
    process.env.ARTIFACT_S3_BUCKET = "b";
    delete process.env.MIDSCENE_RUN_DIR;
    assert.throws(() => ArtifactUploader.fromEnv(), /MIDSCENE_RUN_DIR/);
  } finally {
    for (const [k, v] of [["ARTIFACT_S3_BUCKET", saved.b], ["MIDSCENE_RUN_DIR", saved.d]] as const) {
      if (v === undefined) delete process.env[k]; else process.env[k] = v;
    }
  }
});


// ---- refFor（「只算 ref 不上传」，ADR 0042 决策一）：与 toReportRef 的 ref 逐字一致、不碰网络、不记账本 ----
test("refFor: ref 与 toReportRef 逐字一致，但不上传、不记 uploaded", async () => {
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid");
  const shots = path.join(runDir, "midscene-run", "report", "screenshots");
  fs.mkdirSync(shots, { recursive: true });
  const img = path.join(shots, "abc.jpeg"); fs.writeFileSync(img, "jpegbytes");
  const img2 = path.join(shots, "def.jpeg"); fs.writeFileSync(img2, "jpegbytes2");  // 只 refFor、从不 toReportRef
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const keys = withMockClient(u);
  const ref = u.refFor(img);
  const ref2 = u.refFor(img2);
  assert.deepEqual(keys, [], "只算 ref → 零 PutObject（截图字节交 scope 末整目录 flush）");
  assert.equal((u as any).uploaded.size, 0, "不记 uploaded → flush 仍会传它");
  // 逐字一致（evidence 里写的 URI 与将来 flush 上去的对象必须同一个 key，否则 URI 悬空）
  assert.equal(ref, await u.toReportRef(img));
  assert.equal(ref, "s3://bkt/reports/rid/midscene-run/report/screenshots/abc.jpeg");
  // 只算过 ref、没被实时传的截图，字节由 scope 末 flush 兜上去（ADR 0042 决策一「上传时机分两类」）——
  // 否则 evidence 里的 URI 悬空。abc.jpeg 已被 toReportRef 实时传过，flush 按幂等守卫跳过它、不重传。
  await u.flushAndCleanup(path.join(runDir, "midscene-run"), () => false);
  assert.deepEqual(keys, [
    "reports/rid/midscene-run/report/screenshots/abc.jpeg",
    "reports/rid/midscene-run/report/screenshots/def.jpeg",
  ]);
  assert.equal(ref2, "s3://bkt/reports/rid/midscene-run/report/screenshots/def.jpeg");
});

test("refFor: no-op（未注入落点）→ 与 toReportRef 同样报 file://", async () => {
  const root = tmproot();
  const f = path.join(root, "shot.jpeg"); fs.writeFileSync(f, "x");
  delete process.env.ARTIFACT_S3_BUCKET;
  const u = ArtifactUploader.fromEnv();
  assert.equal(u.refFor(f), `file://${f}`);
  assert.equal(u.refFor(f), await u.toReportRef(f));
});

test("refFor: 文件还没落盘也能算（key 是确定性纯路径计算）", () => {
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid");
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const notYet = path.join(runDir, "midscene-run", "report", "screenshots", "later.jpeg");
  assert.equal(u.refFor(notYet), "s3://bkt/reports/rid/midscene-run/report/screenshots/later.jpeg");
});

// ---- 后缀 → Content-Type（ADR 0042 决策一）：evidence 的 .json 与截图 .jpeg/.jpg/.png 必须带对的类型 ----
// 漏映射的表现是浏览器直开变**下载**而非渲染（S3 落 binary/octet-stream），且单测若只看 key 照绿。
test("ContentType: .json / .jpeg / .jpg / .png / .html 各按其类型，未知后缀不带", async () => {
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid");
  const dir = path.join(runDir, "midscene-run", "report");
  fs.mkdirSync(dir, { recursive: true });
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  withMockClient(u);
  const cases: Array<[string, string | undefined]> = [
    ["evidence.json", "application/json"],
    ["a.jpeg", "image/jpeg"],
    ["b.jpg", "image/jpeg"],
    ["c.png", "image/png"],
    ["r.html", "text/html; charset=utf-8"],
    ["d.PNG", "image/png"],          // 后缀大小写不敏感
    ["x.execution.json", "application/json"],
    ["e.log", undefined],            // 无映射 → 不带 ContentType（保旧行为）
  ];
  for (const [name] of cases) fs.writeFileSync(path.join(dir, name), "bytes");
  for (const [name] of cases) await u.snapshotReport(path.join(dir, name));
  const inputs = (u as any).client.inputs as any[];
  assert.deepEqual(inputs.map((i) => i.ContentType), cases.map(([, ct]) => ct));
});

// 设备目标的原始控件树文件（ADR 0051 决策 8，evidence 的 page_source 指向它）是 .xml：不带类型时浏览器直开同样变下载。
test("ContentType: 原始控件树 .xml 为 application/xml（与 Nova 上传器同规则），大小写不敏感", async () => {
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid");
  const dir = path.join(runDir, "midscene-run", "evidence", "sc", "step-0");
  fs.mkdirSync(dir, { recursive: true });
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  withMockClient(u);
  for (const name of ["page-source.xml", "PAGE.XML"]) {
    fs.writeFileSync(path.join(dir, name), "<hierarchy/>");
    await u.snapshotReport(path.join(dir, name));
  }
  const inputs = (u as any).client.inputs as any[];
  assert.deepEqual(inputs.map((i) => i.ContentType), ["application/xml", "application/xml"]);
});

// ---- 后台上传队列（enqueue / drain，ADR 0042 决策一「上传时机分两类」）----
// 重点护：key 与 refFor 逐字一致（evidence 里写的 URI 与真上去的对象同一个 key，否则永久 404）、
// FIFO 顺序不重叠、成功记账让 flush 跳过（不双传）、失败重试一次后记一行放弃、排空有界、no-op 即返。

// 建一个 <runDir>/midscene-run/report/screenshots 目录，塞若干截图文件。返回 { runDir, msDir, shot(name) }。
function mkShots(names: string[]): { runDir: string; msDir: string; files: string[] } {
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid");
  const msDir = path.join(runDir, "midscene-run");
  const shots = path.join(msDir, "report", "screenshots");
  fs.mkdirSync(shots, { recursive: true });
  const files = names.map((n) => {
    const p = path.join(shots, n);
    fs.writeFileSync(p, "jpegbytes-" + n);
    return p;
  });
  return { runDir, msDir, files };
}

test("enqueue: 后台传的 key 与 refFor 逐字一致（evidence 里的 URI 不悬空）", async () => {
  const { runDir, files } = mkShots(["a.jpeg", "b.png"]);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const keys = withMockClient(u);
  const refs = files.map((f) => u.refFor(f));       // evidence.json 里写下的 URI（先算）
  u.enqueue(files);                                  // step_done emit 之后交队列（后传字节）
  assert.deepEqual(keys, [], "enqueue 同步返回、不在调用线上传（判定不等字节）");
  assert.equal(await u.drain(5000), true);
  assert.deepEqual(keys, [
    "reports/rid/midscene-run/report/screenshots/a.jpeg",
    "reports/rid/midscene-run/report/screenshots/b.png",
  ], "FIFO：按入队顺序传");
  assert.deepEqual(refs, keys.map((k) => `s3://bkt/${k}`), "URI 与真上去的 key 逐字一致");
});

test("enqueue: 单条链顺序传、永不重叠（退化网络下不并发挤爆）", async () => {
  const { runDir, files } = mkShots(["a.jpeg", "b.jpeg", "c.jpeg"]);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  let inFlight = 0;
  let maxInFlight = 0;
  const done: string[] = [];
  (u as any).client = {
    send: async (cmd: any) => {
      inFlight++;
      maxInFlight = Math.max(maxInFlight, inFlight);
      await new Promise((r) => setTimeout(r, 10));
      inFlight--;
      done.push(cmd.input.Key);
      return {};
    },
  };
  u.enqueue(files);
  assert.equal(await u.drain(5000), true);
  assert.equal(maxInFlight, 1, "同时最多一个在途（单线程 FIFO）");
  assert.deepEqual(done.map((k) => path.basename(k)), ["a.jpeg", "b.jpeg", "c.jpeg"]);
});

test("enqueue: 传成功记账 → scope 末 flush 跳过它，同一 key 不双传", async () => {
  const { runDir, msDir, files } = mkShots(["a.jpeg"]);
  const log = path.join(msDir, "log"); fs.mkdirSync(log);
  fs.writeFileSync(path.join(log, "ai.log"), "log");   // flush 该传的漏网文件
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const keys = withMockClient(u);
  u.enqueue(files);
  await u.drain(5000);
  await u.flushAndCleanup(msDir, () => false);
  const shotKey = "reports/rid/midscene-run/report/screenshots/a.jpeg";
  assert.equal(keys.filter((k) => k === shotKey).length, 1, "队列已传的截图 flush 不重传");
  assert.ok(keys.includes("reports/rid/midscene-run/log/ai.log"), "漏网的仍由 flush 传");
  assert.ok(!fs.existsSync(msDir), "全成功（队列+flush）→ 整目录删");
});

test("enqueue: 已被 toReportRef 实时传过的文件再入队 → 跳过、零 PutObject", async () => {
  const { runDir, files } = mkShots(["a.jpeg"]);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const keys = withMockClient(u);
  await u.toReportRef(files[0]);   // 实时传过（记 uploaded）
  u.enqueue(files);
  await u.drain(5000);
  assert.equal(keys.length, 1, "队列按已传集合短路，不重复 PutObject");
});

test("enqueue: 上传失败重试一次；再失败 → 一行日志放弃，不记账（flush 还有一次机会）", async () => {
  const { runDir, msDir, files } = mkShots(["a.jpeg"]);
  const shotKey = "reports/rid/midscene-run/report/screenshots/a.jpeg";
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const keys = withMockClient(u, { failKeys: [shotKey] });
  const logs: string[] = [];
  (u as any).logFn = (m: string) => logs.push(m);
  u.enqueue(files);
  assert.equal(await u.drain(5000), true, "失败也算排空（链不 reject）");
  assert.deepEqual(keys, [shotKey, shotKey], "首传 + 重试一次，共两次");
  assert.equal(logs.length, 1, "放弃时只记一行");
  assert.ok(logs[0].startsWith("worker: 证据截图上传失败（"), logs[0]);
  assert.equal((u as any).uploaded.size, 0, "没传成功 → 不记账，flush 仍会再试");
  // flush 兜底：还会再试（且它自己也重试一次）
  await u.flushAndCleanup(msDir, () => false);
  assert.equal(keys.filter((k) => k === shotKey).length, 4, "flush 又试两次（首传+重试）");
  assert.ok(fs.existsSync(msDir), "始终没传成 → 整目录保留（产物不丢）");
});

test("enqueue: 队列里一项失败不饿死后续项（链不被 reject 毁掉）", async () => {
  const { runDir, files } = mkShots(["bad.jpeg", "good.jpeg"]);
  const badKey = "reports/rid/midscene-run/report/screenshots/bad.jpeg";
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const keys = withMockClient(u, { failKeys: [badKey] });
  (u as any).logFn = () => {};
  u.enqueue(files);
  assert.equal(await u.drain(5000), true);
  assert.ok(keys.includes("reports/rid/midscene-run/report/screenshots/good.jpeg"), "后一项照传");
});

test("drain: 队列空闲 → 立即 true", async () => {
  const { runDir } = mkShots([]);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  withMockClient(u);
  assert.equal(await u.drain(0), true, "什么都没入队 → 无须等");
});

test("drain: 有一项挂过预算 → false（有界，不拖住退出）", async () => {
  const { runDir, files } = mkShots(["a.jpeg", "b.jpeg"]);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  let released: (() => void) | undefined;
  const keys: string[] = [];
  (u as any).client = {
    send: async (cmd: any) => {
      keys.push(cmd.input.Key);
      await new Promise<void>((r) => { released = r; });  // 挂住（模拟退化网络下的 PutObject）
      return {};
    },
  };
  u.enqueue(files);
  const t0 = Date.now();
  assert.equal(await u.drain(30), false, "预算内没排空 → false（调用方记一行放弃）");
  assert.ok(Date.now() - t0 < 5000, "drain 真的有界返回，不等在途上传结束");
  assert.equal(keys.length, 1, "链是顺序的：第二项还没起");
  released?.();  // 放掉在途那项，别把测试进程的事件循环吊住
  await u.drain(5000);
});

test("drain / enqueue: no-op（未注入落点）→ 入队不碰盘、排空立即 true", async () => {
  const root = tmproot();
  const f = path.join(root, "shot.jpeg"); fs.writeFileSync(f, "x");
  delete process.env.ARTIFACT_S3_BUCKET;
  const u = ArtifactUploader.fromEnv();
  assert.equal(u.enabled, false);
  const keys = withMockClient(u);
  u.enqueue([f]);                              // 不抛、不入链
  assert.equal(await u.drain(0), true);
  assert.deepEqual(keys, []);
});

test("enqueue: 绝不抛（调用点在已成的判定之后的主流程上）", async () => {
  const { runDir } = mkShots([]);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  withMockClient(u);
  (u as any).logFn = () => {};
  assert.doesNotThrow(() => u.enqueue([]));
  assert.doesNotThrow(() => u.enqueue([undefined as any, 42 as any]));  // 算不出路径的项跳过、不抛
  // 文件不存在（SDK 没落盘 / 已被清）→ 上传时 readFileSync 抛，仍只是队列内部失败，不冒到调用方
  assert.doesNotThrow(() => u.enqueue([path.join(runDir, "midscene-run", "report", "screenshots", "nope.jpeg")]));
  assert.equal(await u.drain(5000), true);
});

// ---- 设备目标的两类新产物（ADR 0051 决策 8）：复用既有的两种上传时机，不新增上传时机 ----
// device-session.json 是 scope 级诊断，作普通产物链接挂 scope_done：经 toReportRef 即时上传拿 ref（与报告页同一时机）；
// 原始控件树是 evidence 引用的独立文件：URI 经 refFor 算出写进 evidence.json，字节在 step_done 之后交后台队列。
// 两者都落在产物落点根（MIDSCENE_RUN_DIR）之下，scope 末的整目录 flush 照样覆盖到，已传过的跳过。

test("device-session.json：toReportRef 即时上传、key 镜像 run 树、按 JSON 类型上传，scope 末 flush 不重传", async () => {
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid");
  const msDir = path.join(runDir, "midscene-run");
  fs.mkdirSync(msDir, { recursive: true });
  const diag = path.join(msDir, "device-session.json");
  fs.writeFileSync(diag, JSON.stringify({ web_context: "provided", candidates: 1 }));
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const keys = withMockClient(u);
  const ref = await u.toReportRef(diag);
  const key = "reports/rid/midscene-run/device-session.json";
  assert.equal(ref, `s3://bkt/${key}`, "scope_done 的 reportRefs 带的就是这条 ref");
  assert.deepEqual(keys, [key], "即时上传（链接随 scope_done 发出时对象已在）");
  assert.equal((u as any).client.inputs[0].ContentType, "application/json");
  await u.flushAndCleanup(msDir, () => false);
  assert.equal(keys.filter((k) => k === key).length, 1, "flush 按已传集合跳过");
  assert.ok(!fs.existsSync(msDir), "全成功 → 整目录删");
});

test("device-session.json：本机后端（未注入落点）报 file://、不上传", async () => {
  const root = tmproot();
  const diag = path.join(root, "midscene-run", "device-session.json");
  fs.mkdirSync(path.dirname(diag), { recursive: true });
  fs.writeFileSync(diag, "{}");
  delete process.env.ARTIFACT_S3_BUCKET;
  const u = ArtifactUploader.fromEnv();
  assert.equal(await u.toReportRef(diag), `file://${diag}`);
  assert.ok(fs.existsSync(diag));
});

test("原始控件树：refFor 先算 URI，enqueue 后台传到同一 key，在整目录 flush 的根下、flush 不重传", async () => {
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid");
  const msDir = path.join(runDir, "midscene-run");
  const pageSource = path.join(msDir, "device", "page-source-0.xml");
  fs.mkdirSync(path.dirname(pageSource), { recursive: true });
  fs.writeFileSync(pageSource, "<hierarchy/>");
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const keys = withMockClient(u);
  const ref = u.refFor(pageSource);                     // 写进 evidence.json 的 page_source
  assert.deepEqual(keys, [], "refFor 只算 URI、不上传");
  u.enqueue([pageSource]);                              // step_done emit 之后与截图一起入队
  assert.equal(await u.drain(5000), true);
  const key = "reports/rid/midscene-run/device/page-source-0.xml";
  assert.deepEqual(keys, [key]);
  assert.equal(ref, `s3://bkt/${key}`, "evidence 里的 URI 与真上去的 key 逐字一致");
  await u.flushAndCleanup(msDir, () => false);
  assert.equal(keys.filter((k) => k === key).length, 1, "队列已传的 flush 不重传");
  assert.ok(!fs.existsSync(msDir));
});

// ---- 后台队列日志的名词（ADR 0039 面一「两引擎措辞一致」）：按文件真实类型取，截图与 Nova 同名，认不出与混排用泛称 ----

test("queuedFileNoun：截图、原始控件树、设备诊断文件各用自己的名称，其余用泛称；设备诊断文件名与设备模块同值", () => {
  assert.equal(DEVICE_SESSION_BASENAME, DEVICE_SESSION_FILE, "两处文件名漂移就会把设备诊断文件说成泛称");
  assert.equal(queuedFileNoun("/r/midscene-run/report/screenshots/a.jpeg"), "证据截图");
  assert.equal(queuedFileNoun("/r/midscene-run/report/screenshots/a.JPG"), "证据截图");
  assert.equal(queuedFileNoun("/r/midscene-run/report/screenshots/a.png"), "证据截图");
  assert.equal(queuedFileNoun("/r/midscene-run/device/s/page-source/step-0001.xml"), "原始控件树");
  assert.equal(queuedFileNoun(`/r/midscene-run/device/s/${DEVICE_SESSION_FILE}`), "设备诊断文件");
  assert.equal(queuedFileNoun("/r/midscene-run/device/s/other.json"), QUEUE_GENERIC_NOUN, "按文件名精确认，别的 .json 不算");
  assert.equal(queuedFileNoun("/r/midscene-run/log/ai.log"), QUEUE_GENERIC_NOUN);
});

test("enqueue：上传失败那行按文件类型取名词（原始控件树、设备诊断文件不再说成截图）", async () => {
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid");
  const devDir = path.join(runDir, "midscene-run", "device", "s");
  fs.mkdirSync(path.join(devDir, "page-source"), { recursive: true });
  const xml = path.join(devDir, "page-source", "step-0001.xml");
  const diag = path.join(devDir, DEVICE_SESSION_FILE);
  fs.writeFileSync(xml, "<hierarchy/>");
  fs.writeFileSync(diag, "{}");
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  withMockClient(u, { failKeys: [
    "reports/rid/midscene-run/device/s/page-source/step-0001.xml",
    `reports/rid/midscene-run/device/s/${DEVICE_SESSION_FILE}`,
  ] });
  const logs: string[] = [];
  (u as any).logFn = (m: string) => logs.push(m);
  u.enqueue([xml, diag]);
  assert.equal(await u.drain(5000), true);
  assert.equal(logs.length, 2, logs.join("\n"));
  assert.ok(logs[0].startsWith("worker: 原始控件树上传失败（") && logs[0].includes("step-0001.xml"), logs[0]);
  assert.ok(logs[1].startsWith("worker: 设备诊断文件上传失败（") && logs[1].includes(DEVICE_SESSION_FILE), logs[1]);
  assert.ok(logs.every((l) => !l.includes("截图")), "不把别的文件说成截图");
  assert.equal(u.pendingNoun(), QUEUE_GENERIC_NOUN, "全部落定（含失败）之后不再有未落定项");
  assert.equal((u as any).pendingByNoun.size, 0);
});

test("pendingNoun：只剩截图时用「证据截图」（与 Nova 同名），截图与设备诊断文件混排时用泛称，落定即减", async () => {
  const { runDir, msDir, files } = mkShots(["a.jpeg", "b.jpeg"]);
  const diag = path.join(msDir, "device", "s", DEVICE_SESSION_FILE);
  fs.mkdirSync(path.dirname(diag), { recursive: true });
  fs.writeFileSync(diag, "{}");
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const gates: (() => void)[] = [];
  (u as any).client = { send: async () => { await new Promise<void>((r) => { gates.push(r); }); return {}; } };
  const release = async () => { while (gates.length === 0) await new Promise((r) => setTimeout(r, 1)); gates.shift()!(); };
  u.enqueue(files);
  assert.equal(await u.drain(10), false);
  assert.equal(u.pendingNoun(), "证据截图", "桌面目标的队列只有截图");
  u.enqueue([diag]);
  assert.equal(u.pendingNoun(), QUEUE_GENERIC_NOUN, "几类混在一起用泛称");
  await release();  // a.jpeg 落定
  await release();  // b.jpeg 落定
  while (gates.length === 0) await new Promise((r) => setTimeout(r, 1));  // 设备诊断文件开始上传，即 b.jpeg 已落定
  assert.equal(u.pendingNoun(), "设备诊断文件", "截图都落定之后只剩设备诊断文件");
  await release();
  assert.equal(await u.drain(5000), true);
  assert.equal((u as any).pendingByNoun.size, 0, "全部落定 → 计数清空");
});
