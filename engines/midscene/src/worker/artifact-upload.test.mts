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
import { isDeepStrictEqual } from "node:util";
import { ArtifactUploader, DEVICE_SESSION_BASENAME, queuedFileNoun } from "../lib/artifact-upload.mjs";
import { DEVICE_SESSION_FILE } from "../device/device-session.mjs";
import { readText } from "../../testing/worker-exit.mjs";

/** 上传器经替身发出的调用记录，按发生的先后记下，供整份比对：keys 是每次 send 的 Key，inputs 是每次 PutObject 的整份入参，sendOpts 是每次
 *  send 的第二参（uploadOne 在这里交超时信号），logs 是日志回调收到的行。 */
interface Calls {
  keys: string[];
  inputs: any[];
  sendOpts: any[];
  logs: string[];
}

/** 给上传器装上两处替身并返回调用记录：S3 客户端换成进程内的假客户端（不连真 AWS），日志回调换成记下收到的每一行（缺省出口写进程的
 *  标准错误，用例看不到）。每次 send 先记下 Key、整份入参与第二参，再定这一次的结果：给出 onSend 时由它定（挂住、抛错或成功，可以读已记下
 *  的调用），否则 failKeys 里的 Key 抛出「s3 fail」、其余成功。 */
function withFakes(u: ArtifactUploader, opts: { failKeys?: string[]; onSend?: (key: string) => Promise<void> } = {}): Calls {
  const calls: Calls = { keys: [], inputs: [], sendOpts: [], logs: [] };
  (u as any).client = {
    send: async (cmd: any, options?: any) => {
      calls.keys.push(cmd.input.Key);
      calls.inputs.push(cmd.input);
      calls.sendOpts.push(options);
      if (opts.onSend !== undefined) await opts.onSend(cmd.input.Key);
      else if ((opts.failKeys ?? []).includes(cmd.input.Key)) throw new Error("s3 fail");
      return {};
    },
  };
  u.logFn = (m: string) => { calls.logs.push(m); };
  return calls;
}

function tmproot(): string {
  return fs.mkdtempSync(path.join(os.tmpdir(), "artup-"));
}

// 测试替身的 send 抛出的那个错误原样到达调用方：确切类型与整句
function s3Fail(e: unknown): true {
  assert.deepStrictEqual({ type: (e as object).constructor, message: (e as Error).message }, { type: Error, message: "s3 fail" });
  return true;
}

/** dir 之下的整棵树：相对路径（POSIX 分隔符）到文件内容的对照，目录记为以 / 结尾的键、值为 null；dir 不存在时为 null。被测代码删掉、
 *  多写或改动的任何一个文件都显出来。 */
function treeOf(dir: string): Record<string, string | null> | null {
  if (!fs.existsSync(dir)) return null;
  const tree: Record<string, string | null> = {};
  for (const rel of (fs.readdirSync(dir, { recursive: true }) as string[]).sort()) {
    const abs = path.join(dir, rel);
    const key = rel.split(path.sep).join("/");
    if (fs.statSync(abs).isDirectory()) tree[`${key}/`] = null; else tree[key] = readText(abs);
  }
  return tree;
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
  const { keys, logs } = withFakes(u);
  const ref = await u.toReportRef(f);
  await u.flushAndCleanup(path.join(root, "midscene-run"), () => false);
  // ref 裸拼 file://（与 Nova 对称）；no-op 不上传、不记日志、不碰本地
  assert.deepStrictEqual({ ref, keys, logs, tree: treeOf(root) }, {
    ref: `file://${f}`, keys: [], logs: [],
    tree: { "midscene-run/": null, "midscene-run/report/": null, "midscene-run/report/x.html": "html" },
  });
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
  const { keys, logs } = withFakes(u);
  const ref = await u.toReportRef(f);
  const expectedKey = "reports/rid/midscene-run/report/x.html";
  // 实时传、key 镜像 run 树；ref 与 key 逐字一致（0029 主验）；实时传**不删**（留到 flush）
  assert.deepStrictEqual({ keys, ref, logs, tree: treeOf(rep) }, {
    keys: [expectedKey], ref: `s3://bkt/${expectedKey}`, logs: [], tree: { "x.html": "html" },
  });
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
  const { keys, logs } = withFakes(u);
  await u.toReportRef(html);           // 实时传 html
  await u.flushAndCleanup(msDir, () => false);
  // html 只传一次（实时；flush 跳过）；log 由 flush 传（整目录、不按文件挑）；全部成功之后删掉整个目录（本地零残留，含 log/），不记日志
  assert.deepStrictEqual({ keys, logs, tree: treeOf(runDir) }, {
    keys: ["reports/rid/midscene-run/report/x.html", "reports/rid/midscene-run/log/ai-call.log"], logs: [], tree: {},
  });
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
  const { keys, logs } = withFakes(u);
  const ref1 = await u.toReportRef(f);  // 首次真传
  const ref2 = await u.toReportRef(f);  // 再调：幂等短路，同一条 ref、不重复 upload
  assert.deepStrictEqual({ ref1, ref2, keys, logs }, {
    ref1: "s3://bkt/reports/rid/midscene-run/report/x.html", ref2: "s3://bkt/reports/rid/midscene-run/report/x.html",
    keys: ["reports/rid/midscene-run/report/x.html"], logs: [],
  });
});

// ---- reportRef 实时传失败 → 抛（可观测），本地不删 ----
test("toReportRef upload failure raises and keeps local", async () => {
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid");
  const f = path.join(runDir, "midscene-run", "report", "x.html");
  fs.mkdirSync(path.dirname(f), { recursive: true });
  fs.writeFileSync(f, "html");
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const { keys, logs } = withFakes(u, { failKeys: ["reports/rid/midscene-run/report/x.html"] });
  await assert.rejects(() => u.toReportRef(f), s3Fail);
  // 失败即抛、只传一次（重试归调用方），本类不替调用方记日志；失败不删
  assert.deepStrictEqual({ keys, logs, tree: treeOf(path.dirname(f)) }, {
    keys: ["reports/rid/midscene-run/report/x.html"], logs: [], tree: { "x.html": "html" },
  });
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
  const { keys, logs } = withFakes(u, { failKeys: ["reports/rid/midscene-run/log/ai.log"] });  // 剩余 log 上传失败
  await u.toReportRef(html);            // 实时传 html（成功）
  await u.flushAndCleanup(msDir, () => false);        // 传 log 失败 → 吞掉、不抛
  // log 首传加一次重试；flush 的失败吞掉、不记日志；整目录保留（产物不丢）
  assert.deepStrictEqual({ keys, logs, tree: treeOf(msDir) }, {
    keys: ["reports/rid/midscene-run/report/x.html", "reports/rid/midscene-run/log/ai.log", "reports/rid/midscene-run/log/ai.log"],
    logs: [],
    tree: { "log/": null, "log/ai.log": "log", "report/": null, "report/x.html": "html" },
  });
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
  const { runDir, msDir } = flushTree(["a.log", "b.log", "c.log"]);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  let stop = false;
  const { keys, logs } = withFakes(u, { onSend: async () => { stop = true; } });  // 第一个上传期间进入终结
  await u.flushAndCleanup(msDir, () => stop);
  // 进入终结之后不再发起下一个文件；不删运行目录，产物原样留在本地
  assert.deepStrictEqual({ keys, logs, tree: treeOf(msDir) }, {
    keys: ["reports/rid/midscene-run/log/a.log"], logs: [],
    tree: { "log/": null, "log/a.log": "a.log", "log/b.log": "b.log", "log/c.log": "c.log" },
  });
});

test("flush：单个文件首传失败、失败期间进入终结 → 不再重试（重试之前读终结标志）", async () => {
  const { runDir, msDir } = flushTree(["a.log"]);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  let stop = false;
  const { keys, logs } = withFakes(u, { onSend: async () => { stop = true; throw new Error("s3 fail"); } });
  await u.flushAndCleanup(msDir, () => stop);
  // 首传失败之后已进入终结：不发起那次重试，目录与文件原样留下
  assert.deepStrictEqual({ keys, logs, tree: treeOf(msDir) }, {
    keys: ["reports/rid/midscene-run/log/a.log"], logs: [], tree: { "log/": null, "log/a.log": "a.log" },
  });
});

test("flush：最后一个文件在途时进入终结 → 全部上传成功也不删目录", async () => {
  const { runDir, msDir } = flushTree(["a.log", "b.log"]);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  let stop = false;
  const calls: Calls = withFakes(u, { onSend: async () => { if (calls.keys.length === 2) stop = true; } });
  await u.flushAndCleanup(msDir, () => stop);
  // 两个文件都已发起并传完；收尾序列还要读这个目录：不删
  assert.deepStrictEqual({ keys: calls.keys, logs: calls.logs, tree: treeOf(msDir) }, {
    keys: ["reports/rid/midscene-run/log/a.log", "reports/rid/midscene-run/log/b.log"], logs: [],
    tree: { "log/": null, "log/a.log": "a.log", "log/b.log": "b.log" },
  });
});

test("后台队列不读终结标志：单个文件失败照常重试一次（停止路径的排空等的就是这条队列）", async () => {
  const { runDir, files } = flushTree(["shot.png"]);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const calls: Calls = withFakes(u, { onSend: async () => { if (calls.keys.length === 1) throw new Error("s3 fail"); } });
  const { keys, logs } = calls;
  u.enqueue(files);
  const drained = await u.drain(1000);
  // 首传失败后重试一次、重试成功，不记失败的那一行
  assert.deepStrictEqual({ drained, keys, logs }, {
    drained: true, keys: ["reports/rid/midscene-run/log/shot.png", "reports/rid/midscene-run/log/shot.png"], logs: [],
  });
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
  const { keys, logs } = withFakes(u);
  const K = "reports/rid/midscene-run/report/report.html";
  // 连传 3 次（模拟每 step_done 提前上传增量增长的 report）→ 同 key overwrite 3 次
  await u.snapshotReport(f);
  await u.snapshotReport(f);
  await u.snapshotReport(f);
  assert.deepEqual(keys, [K, K, K]);  // 绕幂等守卫、同 key overwrite（非短路）
  // 不记 uploaded → 随后 toReportRef 仍真传权威终版（第 4 次同 key）、且返回 s3:// ref
  const ref = await u.toReportRef(f);
  assert.deepStrictEqual({ ref, keys, logs }, { ref: `s3://bkt/${K}`, keys: [K, K, K, K], logs: [] }, "snapshot 不记 uploaded → toReportRef 不被短路、仍传一次");
});

test("snapshotReport keeps dir (never rmSync)", async () => {
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid");
  const msDir = path.join(runDir, "midscene-run");
  const rep = path.join(msDir, "report");
  fs.mkdirSync(rep, { recursive: true });
  const f = path.join(rep, "report.html"); fs.writeFileSync(f, "html");
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const { keys, logs } = withFakes(u);
  await u.snapshotReport(f);
  // 传一次；提前上传绝不删目录（不误删在写的 report）
  assert.deepStrictEqual({ keys, logs, tree: treeOf(msDir) }, {
    keys: ["reports/rid/midscene-run/report/report.html"], logs: [], tree: { "report/": null, "report/report.html": "html" },
  });
});

test("snapshotReport no-op when not enabled", async () => {
  const root = tmproot();
  const f = path.join(root, "report.html"); fs.writeFileSync(f, "html");
  delete process.env.ARTIFACT_S3_BUCKET;
  const u = ArtifactUploader.fromEnv();  // 无 bucket → no-op
  assert.equal(u.enabled, false);
  const { keys, logs } = withFakes(u);
  await u.snapshotReport(f);  // 不上传、不抛
  assert.deepStrictEqual({ keys, logs }, { keys: [], logs: [] });
});

test("snapshotReport raises on upload failure (worker swallows)", async () => {
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid");
  const rep = path.join(runDir, "midscene-run", "report");
  fs.mkdirSync(rep, { recursive: true });
  const f = path.join(rep, "report.html"); fs.writeFileSync(f, "html");
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const { keys, logs } = withFakes(u, { failKeys: ["reports/rid/midscene-run/report/report.html"] });
  await assert.rejects(() => u.snapshotReport(f), s3Fail);  // 原样抛（lib 纯净、交 worker 吞）
  // 只传一次、不重试（重试归调用方），也不替调用方记日志
  assert.deepStrictEqual({ keys, logs }, { keys: ["reports/rid/midscene-run/report/report.html"], logs: [] });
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
  const { keys, logs } = withFakes(u);
  const seen = new Map<string, number>();
  await u.snapshotLogs(logDir, seen, 5000, () => false);
  // 目录按文件名的次序列举，两个文件各传一次、按 mtime（1000 秒）记进 seen；不记 uploaded，所以 scope 末 flush 仍会传（uploaded 账本
  // 没被污染）；目录仍在（绝不 rmSync）
  assert.deepStrictEqual({ keys, logs, seen: [...seen], uploaded: [...(u as any).uploaded], tree: treeOf(logDir) }, {
    keys: ["reports/rid/midscene-run/log/ai-call.log", "reports/rid/midscene-run/log/planning.log"],
    logs: [],
    seen: [[path.join(logDir, "ai-call.log"), 1_000_000], [path.join(logDir, "planning.log"), 1_000_000]],
    uploaded: [],
    tree: { "ai-call.log": "a", "planning.log": "b" },
  });
});

test("snapshotLogs mtime 去重：未变文件不重传，变了才重传", async () => {
  const { logDir, runDir, mk } = mkLogDir();
  const p = mk("ai-call.log", "v1", 1000);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const { keys, logs } = withFakes(u);
  const seen = new Map<string, number>();
  await u.snapshotLogs(logDir, seen, 5000, () => false);       // 首次传
  await u.snapshotLogs(logDir, seen, 5000, () => false);       // mtime 未变 → 跳过
  const unchanged = { keys: [...keys], seen: [...seen] };
  // log 增长（append）+ mtime 变 → 重传
  fs.writeFileSync(p, "v1-and-more");
  fs.utimesSync(p, 2000, 2000);
  await u.snapshotLogs(logDir, seen, 5000, () => false);
  // 第二次 mtime 未变，去重跳过；mtime 变了重传一次（overwrite 同 key），seen 随之记新的 mtime
  const K = "reports/rid/midscene-run/log/ai-call.log";
  assert.deepStrictEqual({ unchanged, changed: { keys, seen: [...seen] }, logs }, {
    unchanged: { keys: [K], seen: [[p, 1_000_000]] }, changed: { keys: [K, K], seen: [[p, 2_000_000]] }, logs: [],
  });
});

test("snapshotLogs 逐文件吞失败：某 log 传失败不饿死其余、失败的不记 seen（下轮重试）", async () => {
  const { logDir, runDir, mk } = mkLogDir();
  mk("good.log", "g", 1000);
  mk("bad.log", "b", 1000);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const { keys, logs } = withFakes(u, { failKeys: ["reports/rid/midscene-run/log/bad.log"] });
  const seen = new Map<string, number>();
  await u.snapshotLogs(logDir, seen, 5000, () => false);  // bad 抛、good 照传（不整体抛）
  const first = { keys: [...keys], seen: [...seen] };
  // good 记 seen、bad 没记 → 下轮 good 跳过、bad 重试
  await u.snapshotLogs(logDir, seen, 5000, () => false);
  // 目录按文件名的次序列举：bad.log 在 good.log 之前；失败逐文件吞掉、不记日志
  const good: [string, number] = [path.join(logDir, "good.log"), 1_000_000];
  assert.deepStrictEqual({ first, all: { keys, seen: [...seen] }, logs }, {
    first: { keys: ["reports/rid/midscene-run/log/bad.log", "reports/rid/midscene-run/log/good.log"], seen: [good] },
    all: {
      keys: ["reports/rid/midscene-run/log/bad.log", "reports/rid/midscene-run/log/good.log", "reports/rid/midscene-run/log/bad.log"],
      seen: [good],
    },
    logs: [],
  }, "下轮只重试失败的 bad，good 已 seen 跳过");
});

test("snapshotLogs 总墙钟预算：budgetMs=0 → 一个都不传", async () => {
  const { logDir, runDir, mk } = mkLogDir();
  mk("a.log", "a", 1000);
  mk("b.log", "b", 1000);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const { keys, logs } = withFakes(u);
  const seen = new Map<string, number>();
  await u.snapshotLogs(logDir, seen, 0, () => false);  // 预算 0 → 循环首行即超 deadline、break
  assert.deepStrictEqual({ keys, logs, seen: [...seen] }, { keys: [], logs: [], seen: [] }, "budgetMs=0 → 放弃全部（best-effort）");
});

test("snapshotLogs：第一个文件在途时进入终结 → 不再发起下一个文件（ADR 0051 决策 5「进入终结之后主流程让位」）", async () => {
  const { logDir, runDir, mk } = mkLogDir();
  for (const n of ["a.log", "b.log", "c.log"]) mk(n, n, 1000);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  let stop = false;
  const { keys, logs } = withFakes(u, { onSend: async () => { stop = true; } });
  const seen = new Map<string, number>();
  await u.snapshotLogs(logDir, seen, 5000, () => stop);
  // 进入终结之后不再发起下一个文件；已在途的那个照常传完、按它的 mtime（1000 秒）记进 seen
  assert.deepStrictEqual({ keys, logs, seen: [...seen] }, {
    keys: ["reports/rid/midscene-run/log/a.log"], logs: [], seen: [[path.join(logDir, "a.log"), 1_000_000]],
  });
});

test("snapshotLogs no-op when not enabled / log 目录不存在", async () => {
  // no-op：无 bucket
  delete process.env.ARTIFACT_S3_BUCKET;
  const u1 = ArtifactUploader.fromEnv();
  const calls1 = withFakes(u1);
  const seen1 = new Map<string, number>();
  await u1.snapshotLogs("/nonexistent/log", seen1, 5000, () => false);
  // enabled 但 log 目录不存在 → 直接返回、不抛
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid");
  const u2 = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const calls2 = withFakes(u2);
  const seen2 = new Map<string, number>();
  await u2.snapshotLogs(path.join(runDir, "midscene-run", "log"), seen2, 5000, () => false);
  // 两种情形都不上传、不记日志、不动 seen
  assert.deepStrictEqual(
    [{ keys: calls1.keys, logs: calls1.logs, seen: [...seen1] }, { keys: calls2.keys, logs: calls2.logs, seen: [...seen2] }],
    [{ keys: [], logs: [], seen: [] }, { keys: [], logs: [], seen: [] }],
  );
});

// ---- 上传超时 plumbing（ADR 0029「上传必须套超时」）：uploadOne 给 send 传 AbortSignal，防漏传/写错照绿 ----
test("uploadOne passes an AbortSignal to send (退出时间有界 plumbing)", async () => {
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid");
  const rep = path.join(runDir, "midscene-run", "report");
  fs.mkdirSync(rep, { recursive: true });
  const f = path.join(rep, "report.html"); fs.writeFileSync(f, "html");
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const { keys, sendOpts, logs } = withFakes(u);
  await u.snapshotReport(f);  // 任一走 uploadOne 的路径
  // send 第二参恰是 { abortSignal }（AbortSignal.timeout 造的），且发起时未 aborted——锁住超时 plumbing 不被误删。信号是运行时造的
  // 对象、带着自己的定时器，与字面量比不了，按要素比：参数的键、信号的确切类型与是否已中止
  assert.deepStrictEqual({
    keys, logs, sendOpts: sendOpts.map((o) => ({ keys: Object.keys(o), type: o.abortSignal.constructor, aborted: o.abortSignal.aborted })),
  }, {
    keys: ["reports/rid/midscene-run/report/report.html"], logs: [], sendOpts: [{ keys: ["abortSignal"], type: AbortSignal, aborted: false }],
  });
});

// ---- budget 中间态（退化网络护栏实际工作点）：传了 k 个后墙钟超预算 → break，只传部分、未传的不进 seen ----
test("snapshotLogs 预算中途耗尽：传部分后 break，未传的仍可下轮重试", async () => {
  const { logDir, runDir, mk } = mkLogDir();
  for (const n of ["a.log", "b.log", "c.log"]) mk(n, n, 1000);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  // budgetMs 极小、每次 send 阻塞一小段真实时间，使循环顶 Date.now() 在若干次后越过 deadline（deadline 检查在循环顶、uploadOne 前）
  const { keys, logs } = withFakes(u, { onSend: () => new Promise((r) => setTimeout(r, 40)) });
  const seen = new Map<string, number>();
  await u.snapshotLogs(logDir, seen, 50, () => false);  // 预算 50ms、每次 send 40ms → 传 1~2 个后循环顶越界 break
  // 传了一个还是两个取决于定时器在机器负载下晚到多久，用例消不掉：整份结果须恰是下面两种之一——按文件名的次序传了前一个或前两个、
  // 非全部，只有真传成功的按 mtime（1000 秒）记进 seen，未传的不进 seen（下轮/scope 末 flush 可重试），都不记日志
  const got = { keys, logs, seen: [...seen] };
  const one = { keys: ["reports/rid/midscene-run/log/a.log"], logs: [], seen: [[path.join(logDir, "a.log"), 1_000_000]] };
  const two = {
    keys: ["reports/rid/midscene-run/log/a.log", "reports/rid/midscene-run/log/b.log"], logs: [],
    seen: [[path.join(logDir, "a.log"), 1_000_000], [path.join(logDir, "b.log"), 1_000_000]],
  };
  assert.ok(isDeepStrictEqual(got, one) || isDeepStrictEqual(got, two), `预算中途耗尽应传部分（1~2 个）、非全部，实际 ${JSON.stringify(got)}`);
});

test("半注入（有桶缺 MIDSCENE_RUN_DIR）→ 装配矛盾 fail-loud（ADR 0033：静默 no-op 产物必丢）", () => {
  const saved = { b: process.env.ARTIFACT_S3_BUCKET, d: process.env.MIDSCENE_RUN_DIR };
  try {
    process.env.ARTIFACT_S3_BUCKET = "b";
    delete process.env.MIDSCENE_RUN_DIR;
    assert.throws(() => ArtifactUploader.fromEnv(), (e: unknown) => {
      assert.deepStrictEqual({ type: (e as object).constructor, message: (e as Error).message }, {
        type: Error,
        message: "产物上传：已注入 ARTIFACT_S3_BUCKET 但缺 MIDSCENE_RUN_DIR，算不出产物落点、无法上传（起 worker 的一方须同时注入两者，否则产物随容器盘销毁）",
      });
      return true;
    });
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
  const { keys, logs } = withFakes(u);
  const ref = u.refFor(img);
  const ref2 = u.refFor(img2);
  // 只算 ref，不发 PutObject（截图字节交 scope 末整目录 flush）；不记 uploaded，flush 仍会传它
  assert.deepStrictEqual({ keys: [...keys], uploaded: [...(u as any).uploaded] }, { keys: [], uploaded: [] });
  // 逐字一致（evidence 里写的 URI 与将来 flush 上去的对象必须同一个 key，否则 URI 悬空）
  assert.deepStrictEqual({ ref, reportRef: await u.toReportRef(img) }, {
    ref: "s3://bkt/reports/rid/midscene-run/report/screenshots/abc.jpeg",
    reportRef: "s3://bkt/reports/rid/midscene-run/report/screenshots/abc.jpeg",
  });
  // 只算过 ref、没被实时传的截图，字节由 scope 末 flush 兜上去（ADR 0042 决策一「上传时机分两类」）——
  // 否则 evidence 里的 URI 悬空。abc.jpeg 已被 toReportRef 实时传过，flush 按幂等守卫跳过它、不重传。
  await u.flushAndCleanup(path.join(runDir, "midscene-run"), () => false);
  assert.deepStrictEqual({ keys, logs, ref2 }, {
    keys: ["reports/rid/midscene-run/report/screenshots/abc.jpeg", "reports/rid/midscene-run/report/screenshots/def.jpeg"],
    logs: [],
    ref2: "s3://bkt/reports/rid/midscene-run/report/screenshots/def.jpeg",
  });
});

test("refFor: no-op（未注入落点）→ 与 toReportRef 同样报 file://", async () => {
  const root = tmproot();
  const f = path.join(root, "shot.jpeg"); fs.writeFileSync(f, "x");
  delete process.env.ARTIFACT_S3_BUCKET;
  const u = ArtifactUploader.fromEnv();
  const { keys, logs } = withFakes(u);
  const ref = u.refFor(f);
  const reportRef = await u.toReportRef(f);
  // no-op 的 toReportRef 不上传、不记日志
  assert.deepStrictEqual({ ref, reportRef, keys, logs }, { ref: `file://${f}`, reportRef: `file://${f}`, keys: [], logs: [] });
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
  const { inputs, logs } = withFakes(u);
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
  // 每次 PutObject 的整份入参：未知后缀的 ContentType 是 undefined（SDK 不发这个头）
  assert.deepStrictEqual({ inputs, logs }, {
    inputs: cases.map(([name, ct]) => ({
      Bucket: "bkt", Key: `reports/rid/midscene-run/report/${name}`, Body: Buffer.from("bytes"), ContentType: ct,
    })),
    logs: [],
  });
});

// 设备目标的原始控件树文件（ADR 0051 决策 8，evidence 的 page_source 指向它）是 .xml：不带类型时浏览器直开同样变下载。
test("ContentType: 原始控件树 .xml 为 application/xml（与 Nova 上传器同规则），大小写不敏感", async () => {
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid");
  const dir = path.join(runDir, "midscene-run", "evidence", "sc", "step-0");
  fs.mkdirSync(dir, { recursive: true });
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const { inputs, logs } = withFakes(u);
  for (const name of ["page-source.xml", "PAGE.XML"]) {
    fs.writeFileSync(path.join(dir, name), "<hierarchy/>");
    await u.snapshotReport(path.join(dir, name));
  }
  assert.deepStrictEqual({ inputs, logs }, {
    inputs: ["page-source.xml", "PAGE.XML"].map((name) => ({
      Bucket: "bkt", Key: `reports/rid/midscene-run/evidence/sc/step-0/${name}`, Body: Buffer.from("<hierarchy/>"), ContentType: "application/xml",
    })),
    logs: [],
  });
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
  const { keys, logs } = withFakes(u);
  const refs = files.map((f) => u.refFor(f));       // evidence.json 里写下的 URI（先算）
  u.enqueue(files);                                  // step_done emit 之后交队列（后传字节）
  assert.deepEqual(keys, [], "enqueue 同步返回、不在调用线上传（判定不等字节）");
  assert.equal(await u.drain(5000), true);
  // FIFO：按入队顺序传；URI 与真上去的 key 逐字一致；全部成功、不记日志
  assert.deepStrictEqual({ refs, keys, logs }, {
    refs: ["s3://bkt/reports/rid/midscene-run/report/screenshots/a.jpeg", "s3://bkt/reports/rid/midscene-run/report/screenshots/b.png"],
    keys: ["reports/rid/midscene-run/report/screenshots/a.jpeg", "reports/rid/midscene-run/report/screenshots/b.png"],
    logs: [],
  });
});

test("enqueue: 单条链顺序传、永不重叠（退化网络下不并发挤爆）", async () => {
  const { runDir, files } = mkShots(["a.jpeg", "b.jpeg", "c.jpeg"]);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  // 每次上传的开始与结束按发生的先后记下：同时最多一个在途时，每一项的开始紧跟在上一项的结束之后
  const trace: string[] = [];
  const { keys, logs } = withFakes(u, {
    onSend: async (key) => {
      trace.push(`开始 ${key}`);
      await new Promise((r) => setTimeout(r, 10));
      trace.push(`结束 ${key}`);
    },
  });
  u.enqueue(files);
  const drained = await u.drain(5000);
  const shot = (n: string) => `reports/rid/midscene-run/report/screenshots/${n}`;
  assert.deepStrictEqual({ drained, trace, keys, logs }, {
    drained: true,
    trace: ["a.jpeg", "b.jpeg", "c.jpeg"].flatMap((n) => [`开始 ${shot(n)}`, `结束 ${shot(n)}`]),
    keys: ["a.jpeg", "b.jpeg", "c.jpeg"].map(shot),
    logs: [],
  }, "同时最多一个在途（单线程 FIFO）");
});

test("enqueue: 传成功记账 → scope 末 flush 跳过它，同一 key 不双传", async () => {
  const { runDir, msDir, files } = mkShots(["a.jpeg"]);
  const log = path.join(msDir, "log"); fs.mkdirSync(log);
  fs.writeFileSync(path.join(log, "ai.log"), "log");   // flush 该传的漏网文件
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const { keys, logs } = withFakes(u);
  u.enqueue(files);
  await u.drain(5000);
  await u.flushAndCleanup(msDir, () => false);
  // 队列已传的截图 flush 不重传；漏网的仍由 flush 传；队列与 flush 都成功之后删掉整个目录，不记日志
  assert.deepStrictEqual({ keys, logs, tree: treeOf(runDir) }, {
    keys: ["reports/rid/midscene-run/report/screenshots/a.jpeg", "reports/rid/midscene-run/log/ai.log"], logs: [], tree: {},
  });
});

test("enqueue: 已被 toReportRef 实时传过的文件再入队 → 跳过、零 PutObject", async () => {
  const { runDir, files } = mkShots(["a.jpeg"]);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const { keys, logs } = withFakes(u);
  await u.toReportRef(files[0]);   // 实时传过（记 uploaded）
  u.enqueue(files);
  await u.drain(5000);
  assert.deepStrictEqual({ keys, logs }, { keys: ["reports/rid/midscene-run/report/screenshots/a.jpeg"], logs: [] }, "队列按已传集合短路，不重复 PutObject");
});

test("enqueue: 上传失败重试一次；再失败 → 一行日志放弃，不记账（flush 还有一次机会）", async () => {
  const { runDir, msDir, files } = mkShots(["a.jpeg"]);
  const shotKey = "reports/rid/midscene-run/report/screenshots/a.jpeg";
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const { keys, logs } = withFakes(u, { failKeys: [shotKey] });
  u.enqueue(files);
  const drained = await u.drain(5000);
  // 失败也算排空（链不 reject）；首传 + 重试一次，共两次；放弃时只记一行
  assert.deepStrictEqual({ drained, keys: [...keys], logs: [...logs] }, {
    drained: true, keys: [shotKey, shotKey],
    logs: ["worker: 证据截图上传失败（已重试后放弃，不影响判定结果；仍可看引擎原生报告）：a.jpeg：s3 fail"],
  });
  assert.equal((u as any).uploaded.size, 0, "没传成功 → 不记账，flush 仍会再试");
  // flush 兜底：还会再试（且它自己也重试一次）；flush 的失败吞掉、不记日志
  await u.flushAndCleanup(msDir, () => false);
  assert.deepStrictEqual({ keys, logs }, {
    keys: [shotKey, shotKey, shotKey, shotKey],
    logs: ["worker: 证据截图上传失败（已重试后放弃，不影响判定结果；仍可看引擎原生报告）：a.jpeg：s3 fail"],
  }, "flush 又试两次（首传+重试）");
  assert.deepStrictEqual(treeOf(msDir), {
    "report/": null, "report/screenshots/": null, "report/screenshots/a.jpeg": "jpegbytes-a.jpeg",
  }, "始终没传成 → 整目录保留（产物不丢）");
});

test("enqueue: 队列里一项失败不饿死后续项（链不被 reject 毁掉）", async () => {
  const { runDir, files } = mkShots(["bad.jpeg", "good.jpeg"]);
  const badKey = "reports/rid/midscene-run/report/screenshots/bad.jpeg";
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const { keys, logs } = withFakes(u, { failKeys: [badKey] });
  u.enqueue(files);
  const drained = await u.drain(5000);
  // 前一项首传加重试都失败之后，后一项照传；放弃的那一项记一行，传成的那一项不记
  assert.deepStrictEqual({ drained, keys, logs }, {
    drained: true, keys: [badKey, badKey, "reports/rid/midscene-run/report/screenshots/good.jpeg"],
    logs: ["worker: 证据截图上传失败（已重试后放弃，不影响判定结果；仍可看引擎原生报告）：bad.jpeg：s3 fail"],
  });
});

test("drain: 队列空闲 → 立即 true", async () => {
  const { runDir } = mkShots([]);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const { keys, logs } = withFakes(u);
  const drained = await u.drain(0);
  // 什么都没入队：无须等，也不上传、不记日志
  assert.deepStrictEqual({ drained, keys, logs }, { drained: true, keys: [], logs: [] });
});

test("drain: 有一项挂过预算 → false（有界，不拖住退出）", async () => {
  const { runDir, files } = mkShots(["a.jpeg", "b.jpeg"]);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  let released: (() => void) | undefined;
  // 挂住（模拟退化网络下的 PutObject）
  const { keys, logs } = withFakes(u, { onSend: () => new Promise<void>((r) => { released = r; }) });
  u.enqueue(files);
  const t0 = Date.now();
  assert.equal(await u.drain(30), false, "预算内没排空 → false（调用方记一行放弃）");
  assert.ok(Date.now() - t0 < 5000, "drain 真的有界返回，不等在途上传结束");
  // 链是顺序的：第二项还没起；队列自己不为没排空记日志（那一行归调用方）
  assert.deepStrictEqual({ keys: [...keys], logs: [...logs] }, { keys: ["reports/rid/midscene-run/report/screenshots/a.jpeg"], logs: [] });
  released?.();  // 放掉在途那项，别把测试进程的事件循环吊住
  await u.drain(5000);
});

test("drain / enqueue: no-op（未注入落点）→ 入队不碰盘、排空立即 true", async () => {
  const root = tmproot();
  const f = path.join(root, "shot.jpeg"); fs.writeFileSync(f, "x");
  delete process.env.ARTIFACT_S3_BUCKET;
  const u = ArtifactUploader.fromEnv();
  assert.equal(u.enabled, false);
  const { keys, logs } = withFakes(u);
  u.enqueue([f]);                              // 不抛、不入链
  const drained = await u.drain(0);
  assert.deepStrictEqual({ drained, keys, logs }, { drained: true, keys: [], logs: [] });
});

test("enqueue: 绝不抛（调用点在已成的判定之后的主流程上）", async () => {
  const { runDir } = mkShots([]);
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const { keys, logs } = withFakes(u);
  assert.doesNotThrow(() => u.enqueue([]));
  assert.doesNotThrow(() => u.enqueue([undefined as any, 42 as any]));  // 算不出路径的项跳过、不抛
  // 文件不存在（SDK 没落盘 / 已被清）→ 上传时 readFileSync 抛，仍只是队列内部失败，不冒到调用方
  const nope = path.join(runDir, "midscene-run", "report", "screenshots", "nope.jpeg");
  assert.doesNotThrow(() => u.enqueue([nope]));
  const drained = await u.drain(5000);
  // 读文件在发出请求之前就失败（首传与重试都是），一次 send 也没有；放弃时记一行，原因是文件系统给出的那一句（路径以用例的临时目录拼出）
  assert.deepStrictEqual({ drained, keys, logs }, {
    drained: true, keys: [],
    logs: [`worker: 证据截图上传失败（已重试后放弃，不影响判定结果；仍可看引擎原生报告）：nope.jpeg：ENOENT: no such file or directory, open '${nope}'`],
  });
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
  const { keys, inputs, logs } = withFakes(u);
  const ref = await u.toReportRef(diag);
  const key = "reports/rid/midscene-run/device-session.json";
  // scope_done 的 reportRefs 带的就是这条 ref；即时上传（链接随 scope_done 发出时对象已在），按 JSON 类型
  assert.deepStrictEqual({ ref, inputs: [...inputs] }, {
    ref: `s3://bkt/${key}`,
    inputs: [{ Bucket: "bkt", Key: key, Body: Buffer.from('{"web_context":"provided","candidates":1}'), ContentType: "application/json" }],
  });
  await u.flushAndCleanup(msDir, () => false);
  // flush 按已传集合跳过；全部成功之后删掉整个目录，不记日志
  assert.deepStrictEqual({ keys, logs, tree: treeOf(runDir) }, { keys: [key], logs: [], tree: {} });
});

test("device-session.json：本机后端（未注入落点）报 file://、不上传", async () => {
  const root = tmproot();
  const diag = path.join(root, "midscene-run", "device-session.json");
  fs.mkdirSync(path.dirname(diag), { recursive: true });
  fs.writeFileSync(diag, "{}");
  delete process.env.ARTIFACT_S3_BUCKET;
  const u = ArtifactUploader.fromEnv();
  const { keys, logs } = withFakes(u);
  const ref = await u.toReportRef(diag);
  assert.deepStrictEqual({ ref, keys, logs, tree: treeOf(root) }, {
    ref: `file://${diag}`, keys: [], logs: [], tree: { "midscene-run/": null, "midscene-run/device-session.json": "{}" },
  });
});

test("原始控件树：refFor 先算 URI，enqueue 后台传到同一 key，在整目录 flush 的根下、flush 不重传", async () => {
  const root = tmproot();
  const runDir = path.join(root, "reports", "rid");
  const msDir = path.join(runDir, "midscene-run");
  const pageSource = path.join(msDir, "device", "page-source-0.xml");
  fs.mkdirSync(path.dirname(pageSource), { recursive: true });
  fs.writeFileSync(pageSource, "<hierarchy/>");
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const { keys, logs } = withFakes(u);
  const ref = u.refFor(pageSource);                     // 写进 evidence.json 的 page_source
  assert.deepEqual(keys, [], "refFor 只算 URI、不上传");
  u.enqueue([pageSource]);                              // step_done emit 之后与截图一起入队
  assert.equal(await u.drain(5000), true);
  const key = "reports/rid/midscene-run/device/page-source-0.xml";
  assert.deepStrictEqual({ ref, keys: [...keys] }, { ref: `s3://bkt/${key}`, keys: [key] }, "evidence 里的 URI 与真上去的 key 逐字一致");
  await u.flushAndCleanup(msDir, () => false);
  // 队列已传的 flush 不重传；全部成功之后删掉整个目录，不记日志
  assert.deepStrictEqual({ keys, logs, tree: treeOf(runDir) }, { keys: [key], logs: [], tree: {} });
});

// ---- 后台队列日志的名词（ADR 0039 面一「两引擎措辞一致」）：按文件真实类型取，截图与 Nova 同名，认不出与混排用泛称 ----

test("queuedFileNoun：截图、原始控件树、设备诊断文件各用自己的名称，其余用泛称；设备诊断文件名与设备模块同值", () => {
  assert.deepStrictEqual([DEVICE_SESSION_BASENAME, DEVICE_SESSION_FILE], ["device-session.json", "device-session.json"],
    "两处文件名漂移就会把设备诊断文件说成泛称");
  assert.equal(queuedFileNoun("/r/midscene-run/report/screenshots/a.jpeg"), "证据截图");
  assert.equal(queuedFileNoun("/r/midscene-run/report/screenshots/a.JPG"), "证据截图");
  assert.equal(queuedFileNoun("/r/midscene-run/report/screenshots/a.png"), "证据截图");
  assert.equal(queuedFileNoun("/r/midscene-run/device/s/page-source/step-0001.xml"), "原始控件树");
  assert.equal(queuedFileNoun(`/r/midscene-run/device/s/${DEVICE_SESSION_FILE}`), "设备诊断文件");
  assert.equal(queuedFileNoun("/r/midscene-run/device/s/other.json"), "产物文件", "按文件名精确认，别的 .json 不算");
  assert.equal(queuedFileNoun("/r/midscene-run/log/ai.log"), "产物文件");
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
  const xmlKey = "reports/rid/midscene-run/device/s/page-source/step-0001.xml";
  const diagKey = "reports/rid/midscene-run/device/s/device-session.json";
  const { keys, logs } = withFakes(u, { failKeys: [xmlKey, diagKey] });
  u.enqueue([xml, diag]);
  const drained = await u.drain(5000);
  // 按入队次序各传两次（首传加一次重试）；两行各用文件自己的名称，不把别的文件说成截图
  assert.deepStrictEqual({ drained, keys, logs }, {
    drained: true,
    keys: [xmlKey, xmlKey, diagKey, diagKey],
    logs: [
      "worker: 原始控件树上传失败（已重试后放弃，不影响判定结果；仍可看引擎原生报告）：step-0001.xml：s3 fail",
      "worker: 设备诊断文件上传失败（已重试后放弃，不影响判定结果；仍可看引擎原生报告）：device-session.json：s3 fail",
    ],
  });
  assert.equal(u.pendingNoun(), "产物文件", "全部落定（含失败）之后不再有未落定项");
  assert.equal((u as any).pendingByNoun.size, 0);
});

test("pendingNoun：只剩截图时用「证据截图」（与 Nova 同名），截图与设备诊断文件混排时用泛称，落定即减", async () => {
  const { runDir, msDir, files } = mkShots(["a.jpeg", "b.jpeg"]);
  const diag = path.join(msDir, "device", "s", DEVICE_SESSION_FILE);
  fs.mkdirSync(path.dirname(diag), { recursive: true });
  fs.writeFileSync(diag, "{}");
  const u = new (ArtifactUploader as any)("bkt", "reports/rid/", runDir);
  const gates: (() => void)[] = [];
  const { keys, logs } = withFakes(u, { onSend: () => new Promise<void>((r) => { gates.push(r); }) });
  const release = async () => { while (gates.length === 0) await new Promise((r) => setTimeout(r, 1)); gates.shift()!(); };
  u.enqueue(files);
  assert.equal(await u.drain(10), false);
  assert.equal(u.pendingNoun(), "证据截图", "桌面目标的队列只有截图");
  u.enqueue([diag]);
  assert.equal(u.pendingNoun(), "产物文件", "几类混在一起用泛称");
  await release();  // a.jpeg 落定
  await release();  // b.jpeg 落定
  while (gates.length === 0) await new Promise((r) => setTimeout(r, 1));  // 设备诊断文件开始上传，即 b.jpeg 已落定
  assert.equal(u.pendingNoun(), "设备诊断文件", "截图都落定之后只剩设备诊断文件");
  await release();
  assert.equal(await u.drain(5000), true);
  assert.equal((u as any).pendingByNoun.size, 0, "全部落定 → 计数清空");
  // 按入队次序各传一次、都成功，不记日志
  assert.deepStrictEqual({ keys, logs }, {
    keys: [
      "reports/rid/midscene-run/report/screenshots/a.jpeg", "reports/rid/midscene-run/report/screenshots/b.jpeg",
      "reports/rid/midscene-run/device/s/device-session.json",
    ],
    logs: [],
  });
});
