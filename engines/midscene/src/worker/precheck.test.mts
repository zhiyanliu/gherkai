// 建会话前的自检（ADR 0049 决策 7；0048 决策 3、4；0024「worker 协议版本与 job 行的键」）：对称 Nova 的 test_precheck.py，job 行从原始
// 字节读起，拒绝说明与它读同一份跨语言夹具 engines/fixtures/worker-refusals.json、逐字相等。运行：node --import tsx --test。
import { test } from "node:test";
import assert from "node:assert";
import { constants as bufferConstants } from "node:buffer";
import * as fs from "node:fs";
import * as http from "node:http";
import * as os from "node:os";
import * as path from "node:path";
import { spawn } from "node:child_process";
import { Readable } from "node:stream";
import { fileURLToPath } from "node:url";
import { MAX_JOB_NESTING, MAX_NUMBER_LITERAL_CHARS, precheckJob, precheckTarget, Refusal, targetLabel, type TargetEntry } from "../lib/precheck.mjs";
import { JobSource, WORKER_PROTOCOL_VERSION } from "../lib/job-source.mjs";
import { WORKER_TARGETS } from "./run-scope.mjs";
import { midsceneWorkerExit } from "../../testing/worker-exit.mjs";

const DEVICE_TARGETS = [{ device: "desktop", ui_kinds: ["web"] }, { device: "android", ui_kinds: ["web", "app"], max_session_s: 8000 }];
// 只声明桌面网页的 worker（如 Nova Act，或不带设备目标的旧版本）：拒绝分支的消息形态与具体 worker 无关，用注入的 targets 测。
const DESKTOP_ONLY_TARGETS = [{ device: "desktop", ui_kinds: ["web"] }];
const FIXTURES = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../../fixtures");
interface JobCase {
  name: string; base?: string; unset?: string[]; set?: Record<string, unknown>; literal?: Record<string, string>;
  nested_arrays?: Record<string, number>; long_integers?: Record<string, number>; escaped_newlines?: Record<string, number>;
  line?: string; line_hex?: string; message: string | null; scope_id?: string;
}
const REFUSALS = JSON.parse(fs.readFileSync(path.join(FIXTURES, "worker-refusals.json"), "utf-8")) as {
  worker_protocol_version: number;
  max_job_nesting: number;
  max_number_literal_chars: number;
  targets: TargetEntry[];
  job_cases: JobCase[];
};
const GOLDEN_TEXT = fs.readFileSync(path.join(FIXTURES, "job-lines.json"), "utf-8");
const GOLDEN = JSON.parse(GOLDEN_TEXT).jobs as Record<string, Record<string, unknown>>;
const BIN = path.join(import.meta.dirname, "..", "bin.mts");

/** job-lines.json 里一个数的原始写法（1500.0 与 1500 是两种写法），生成 job 行时原样写回。 */
class AsWritten {
  constructor(readonly text: string) {}
}

/** 夹具生成器用的 golden：名为 base 的那份 job，每个数换成它的原始写法（经 reviver 的第三个参数取得源文本）。每次重新解析，交回
 *  一份可以改的副本。job-lines.json 里的数照 core 写 job 行的写法写着（Nova 一侧的测试核），Nova 一侧经 json.dumps 写出的正是这份
 *  写法，两侧对同一条用例生成同一份原始字节。 */
function goldenAsWritten(base: string): any {
  const asWritten = (_key: string, v: unknown, context?: { source?: string }) => typeof v === "number" ? new AsWritten(context!.source!) : v;
  return JSON.parse(GOLDEN_TEXT, asWritten as (key: string, v: unknown) => unknown).jobs[base];
}

/** 把 node 里留着原始写法的数换成占位串、写法依次记进 texts；返回换过之后的 node。 */
function holdNumbers(node: unknown, texts: string[]): unknown {
  if (node instanceof AsWritten) {
    texts.push(node.text);
    return `@@literal${texts.length - 1}@@`;
  }
  if (Array.isArray(node)) return node.map((x) => holdNumbers(x, texts));
  if (node !== null && typeof node === "object") return Object.fromEntries(Object.entries(node).map(([k, v]) => [k, holdNumbers(v, texts)]));
  return node;
}

/** JSON 值 → core 写 job 行的那种文本：Python json.dumps 的缺省写法，逗号与冒号之后各一个空格，非 ASCII 字符原样。 */
function dumps(v: unknown): string {
  if (Array.isArray(v)) return `[${v.map(dumps).join(", ")}]`;
  if (v !== null && typeof v === "object") return `{${Object.entries(v).map(([k, x]) => `${JSON.stringify(k)}: ${dumps(x)}`).join(", ")}}`;
  return JSON.stringify(v);
}

/** 路径（点分隔、数组下标写成数字）→ [所在的容器, 最后一段的键或下标]。 */
function slot(job: any, p: string): [any, string | number] {
  const segs = p.split(".");
  let node = job;
  for (const seg of segs.slice(0, -1)) node = Array.isArray(node) ? node[Number(seg)] : node[seg];
  const last = segs[segs.length - 1];
  return [node, Array.isArray(node) ? Number(last) : last];
}

/** 夹具里的一条 → job 行的原始字节（写法见夹具的 _comment）。literal 与 golden 里的数都在序列化之后换成原始写法，解析之后分不出的
 *  写法（2.0 与 2）才留得住：set 写入的值按解析之后的值写出，golden 里的数照原样写回，整行按 core 写 job 行的写法序列化（与 Nova 一侧的
 *  case_line 逐字节相同）。 */
function caseLine(c: JobCase): Buffer {
  if (c.line_hex !== undefined) return Buffer.from(c.line_hex, "hex");
  if (c.line !== undefined) return Buffer.from(c.line, "utf-8");
  const job = goldenAsWritten(c.base!);
  for (const p of c.unset ?? []) {
    const [holder, key] = slot(job, p);
    if (Array.isArray(holder)) holder.splice(key as number, 1); else delete holder[key];
  }
  for (const [p, value] of Object.entries(c.set ?? {})) {
    const [holder, key] = slot(job, p);
    holder[key] = value;
  }
  const literals = Object.entries(c.literal ?? {});
  for (const [p, depth] of Object.entries(c.nested_arrays ?? {})) literals.push([p, "[".repeat(depth) + "]".repeat(depth)]);
  for (const [p, digits] of Object.entries(c.long_integers ?? {})) literals.push([p, "1".repeat(digits)]);
  for (const [p, count] of Object.entries(c.escaped_newlines ?? {})) literals.push([p, `"${"\\n".repeat(count)}"`]);
  literals.forEach(([p], i) => {
    const [holder, key] = slot(job, p);
    holder[key] = `@@literal${i}@@`;
  });
  const texts = literals.map(([, literal]) => literal);
  const text = dumps(holdNumbers(job, texts));
  return Buffer.from(text.replace(/"@@literal(\d+)@@"/g, (_, i: string) => texts[Number(i)]), "utf-8");
}

/** 拒绝时 scope_done 应带的 scopeId：夹具写明的 scope_id，省略时即 base 那份 job 的 scope.id（夹具的 _comment）。 */
function expectedScopeId(c: JobCase): string {
  if (c.scope_id !== undefined) return c.scope_id;
  const scope = GOLDEN[c.base!].scope as { id: string };
  return scope.id;
}

function caseNamed(name: string): JobCase {
  const c = REFUSALS.job_cases.find((x) => x.name === name);
  assert.ok(c, name);
  return c;
}

test("同一行 job 交给两个 worker 得到同一个放行或拒绝、拒绝时同一句（跨语言夹具逐条相等）：解析之前的文本预检按文本从前往后报先遇到的嵌套过深或数字过长，各一句；不是 JSON 对象一句；版本不同只在两边都有值时说，没有记下与不是整数各是一句；先核协议版本、再核形态、最后核目标与预算；整数按原始行里的字面量判断；形态违约点名缺了哪个键或不合哪一条", () => {
  assert.ok(REFUSALS.job_cases.length > 0);
  for (const c of REFUSALS.job_cases) {
    const line = caseLine(c);
    const got = precheckJob(line, REFUSALS.targets);
    if (c.message === null) {
      assert.ok(!(got instanceof Refusal), `${c.name}：${got instanceof Refusal ? got.message : ""}`);
      assert.deepEqual(got, JSON.parse(line.toString("utf-8")), c.name);  // 通过时交回解析出的 job，主流程读的就是它
    } else {
      assert.ok(got instanceof Refusal, c.name);
      assert.equal(got.message, c.message, c.name);
      assert.equal(got.scopeId, expectedScopeId(c), c.name);
      // 事件核对要求能按 UTF-8 编码的非空字符串
      assert.ok(typeof got.scopeId === "string" && got.scopeId.length > 0 && !/\p{Cs}/u.test(got.scopeId), c.name);
    }
  }
});

test("夹具里要紧的写法确实到了原始字节：literal 的位置保留 2.0、2e0、\\ud800 这类写法（序列化之后再替换），不经解析抹平；golden 里的数照原样写回（1500.0 不写成 1500）；分隔与 core 写 job 行的相同；nested_arrays 写成嵌套的数组，long_integers 写成给定位数的整数，escaped_newlines 写成由 \\n 转义组成的字符串", () => {
  assert.ok(caseLine(caseNamed("passes_string_of_8000000_escapes")).toString("utf-8").includes(`"futureKey": "${"\\n".repeat(8_000_000)}"`));
  assert.match(caseLine(caseNamed("version_decimal_point")).toString("utf-8"), /"schemaVersion": 2\.0[,}]/);
  assert.match(caseLine(caseNamed("version_exponent")).toString("utf-8"), /"schemaVersion": 2e0[,}]/);
  assert.match(caseLine(caseNamed("step_index_decimal_point")).toString("utf-8"), /"index": 1\.0[,}]/);
  assert.match(caseLine(caseNamed("scope_id_lone_surrogate")).toString("utf-8"), /"id": "a\\ud800"[,}]/);
  assert.match(caseLine(caseNamed("nesting_beyond_both_parsers")).toString("utf-8"), /"x": \[{1000}/);
  assert.match(caseLine(caseNamed("integer_5000_digits_in_unknown_key")).toString("utf-8"), /"futureKey": 1{5000}[,}]/);
  assert.match(caseLine(caseNamed("nesting_33_levels_mixed")).toString("utf-8"), /"futureKey": \{"k":\[\{"k":\[/);
  // golden 里写成带小数点的数：timeoutS 与 deviceRequest.acquireTimeoutS 原样到达自检，与 Nova 一侧生成的字节相同
  const androidWeb = caseLine(caseNamed("passes_android_web")).toString("utf-8");
  assert.match(androidWeb, /"timeoutS": 1500\.0[,}]/);
  assert.match(androidWeb, /"acquireTimeoutS": 600\.0[,}]/);
});

test("job 行解出的字符数超过运行时的字符串长度上限时读不成文本，与不是 UTF-8 的行同一句、scopeId 记 unknown，不抛出", () => {
  // 解码器对这样长的行抛出的不是 TypeError：自检只接不是 UTF-8 的那一种时，这一行让 worker 以 1 退出、没有 scope_done
  const got = precheckJob(Buffer.alloc(bufferConstants.MAX_STRING_LENGTH + 1, 0x20), REFUSALS.targets);
  assert.ok(got instanceof Refusal);
  assert.equal(got.message, caseNamed("not_utf8").message);
  assert.equal(got.scopeId, "unknown");
});

test("运行时不提供 JSON 解析的源文本时，worker 在任何入口之前以 1 退出并说明需要的 Node.js 版本，不把每个 job 说成协议版本不是整数（真子进程，用 V8 的开关关掉这项功能；能力自述、匹配查询与 job 模式三个入口都核）", async () => {
  // 这项功能关掉之后，自检读不出数字的原始写法：拒绝必须发生在入口之前，否则形态完整的 job 会被说成「记下的 worker 协议版本不是整数」
  for (const [args, stdin] of [[["--capabilities"], null], [["--match-steps"], Buffer.from("[]\n")],
    [[], Buffer.from(JSON.stringify(GOLDEN.desktop) + "\n")]] as const) {
    const result = await new Promise<{ code: number | null; out: string; err: string }>((resolve) => {
      const proc = spawn(process.execPath, ["--no-harmony-json-parse-with-source", "--import", import.meta.resolve("tsx"), BIN, ...args],
        { env: baseEnv(), stdio: [stdin === null ? "ignore" : "pipe", "pipe", "pipe"] });
      let out = ""; let err = "";
      proc.stdout!.on("data", (d) => { out += d.toString(); });
      proc.stderr!.on("data", (d) => { err += d.toString(); });
      proc.on("close", (code) => resolve({ code, out, err }));
      if (stdin !== null) proc.stdin!.end(stdin);
    });
    assert.equal(result.code, 1, `${args.join(" ")}：${result.err.slice(-800)}`);
    assert.equal(result.out, "", args.join(" "));
    assert.equal(result.err, `这个 worker 需要 Node.js 22 或更新的版本，当前的 Node.js（${process.version}）在解析 JSON 时不提供数字的原始写法。\n`);
  }
});

test("桌面 job 对真实 WORKER_TARGETS 通过", () => {
  assert.equal(precheckTarget({ target: { device: "desktop", uiKind: "web" }, timeoutS: 300 }, WORKER_TARGETS), null);
  assert.equal(precheckTarget({ target: { device: "desktop", uiKind: "web" }, timeoutS: null }, WORKER_TARGETS), null);  // 预算为空：协议允许，core 不再产出
  for (const name of ["desktop", "android_web", "ios_app"]) {
    assert.deepEqual(precheckJob(Buffer.from(JSON.stringify(GOLDEN[name])), WORKER_TARGETS), GOLDEN[name], name);
  }
});

test("core 的官方事件样本里执行前失败那一条取本 worker 的实际说明（拒绝句改了而样本没跟上时这条失败）", () => {
  const samples = JSON.parse(fs.readFileSync(path.resolve(FIXTURES, "../../core/tests/fixtures/official_worker_events.json"), "utf-8")) as {
    sequences: Array<{ name: string; lines: Array<{ line: string }> }>;
  };
  const seq = samples.sequences.find((s) => s.name === "midscene-device-precheck");
  assert.ok(seq);
  const sampled = JSON.parse(seq.lines[seq.lines.length - 1].line);
  const got = precheckJob(Buffer.from(JSON.stringify({ ...GOLDEN.android_web, timeoutS: 99999 })), WORKER_TARGETS);
  assert.ok(got instanceof Refusal);
  assert.equal(sampled.message, got.message);
});

test("本 worker 的协议版本常量与跨语言 golden、拒绝说明的夹具一致；文本预检的两个上限与夹具一致", () => {
  assert.equal(REFUSALS.worker_protocol_version, WORKER_PROTOCOL_VERSION);
  assert.deepEqual([REFUSALS.max_job_nesting, REFUSALS.max_number_literal_chars], [MAX_JOB_NESTING, MAX_NUMBER_LITERAL_CHARS]);
  for (const job of Object.values(GOLDEN)) assert.equal(job.schemaVersion, WORKER_PROTOCOL_VERSION);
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

test("目标名称与命令行工具同一口径", () => {
  assert.equal(targetLabel("desktop", "web"), "桌面网页");
  assert.equal(targetLabel("android", "app"), "Android 应用");
  assert.equal(targetLabel("ios", "web"), "iOS 网页");
});

// ---- 两个入口：stdin 与对象存储都交出原始字节，经同一处自检 ----

test("JobSource 的两个入口都交出首行的原始字节、不解析：2.0 这类写法留给自检判断，不是 UTF-8 的字节也原样交出、由自检拒绝；单独的 \\r 不算换行；首行之后的内容不交出（两个入口读同一份多行内容，与 Nova 侧同一条）", async () => {
  const raw = Buffer.concat([Buffer.from('{"schemaVersion": 2.0,\r "x": "'), Buffer.from([0xff]), Buffer.from('"}')]);
  const content = Buffer.concat([raw, Buffer.from("\n{}\n")]);
  const saved = Object.getOwnPropertyDescriptor(process, "stdin");
  Object.defineProperty(process, "stdin", { value: Readable.from([content]), configurable: true });
  try {
    assert.deepEqual(Buffer.from(await JobSource.fromEnv().read()), raw);
  } finally {
    if (saved) Object.defineProperty(process, "stdin", saved);
  }
  const savedUri = process.env.JOB_S3_URI;
  process.env.JOB_S3_URI = "s3://bkt/run-1/jobs/web.json";
  try {
    const client = { send: async () => ({ Body: { transformToByteArray: async () => new Uint8Array(content) } }) };
    assert.deepEqual(Buffer.from(await JobSource.fromEnv().read(client)), raw);
  } finally {
    if (savedUri === undefined) delete process.env.JOB_S3_URI; else process.env.JOB_S3_URI = savedUri;
  }
});

function baseEnv(): Record<string, string> {
  const env: Record<string, string> = {};
  for (const k of ["PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "NODE_OPTIONS"]) if (process.env[k] !== undefined) env[k] = process.env[k]!;
  env["AWS_EC2_METADATA_DISABLED"] = "true";
  return env;
}

async function runWorker(stdin: Buffer | null, env: Record<string, string>): Promise<{ code: number | null; out: string; err: string }> {
  return await new Promise((resolve) => {
    const proc = spawn(process.execPath, ["--import", import.meta.resolve("tsx"), BIN],
      { env, stdio: [stdin === null ? "ignore" : "pipe", "pipe", "pipe"] });
    let out = ""; let err = "";
    proc.stdout!.on("data", (d) => { out += d.toString(); });
    proc.stderr!.on("data", (d) => { err += d.toString(); });
    proc.on("close", (code) => resolve({ code, out, err }));
    if (stdin !== null) proc.stdin!.end(stdin);
  });
}

/** 不设 EVENTS_FD 时事件回落到标准输出，标准输出上的每一行都交给 core 按事件读：拒绝时它恰是一行（那一条事件，没有别的文字行），
 *  交回这一行读成的事件。 */
function onlyStdoutLine(out: string, label: string): Record<string, unknown> {
  assert.ok(out.endsWith("\n") && out.indexOf("\n") === out.length - 1, `${label}：标准输出应恰是一行：${JSON.stringify(out.slice(0, 800))}`);
  return JSON.parse(out);
}

test("主入口在建会话之前自检：真子进程喂墙钟预算超过会话上限的 android/web job，标准输出恰是一行、读成唯一事件 scope_done{error, precheck_failed}，退出码 0", async () => {
  // 9000 秒（服务商的会话硬上限）大于本 worker 自述的 max_session_s 8880：自检在建会话之前拒绝，不发 scope_started、零会话费用
  const job = { ...GOLDEN.android_web, engine: "midscene", timeoutS: 9000 };
  const result = await runWorker(Buffer.from(JSON.stringify(job) + "\n"), baseEnv());
  assert.equal(result.code, 0, result.err.slice(-800));
  assert.deepEqual(onlyStdoutLine(result.out, "android/web"), { type: "scope_done", scopeId: "aw", status: "error",
    errorType: "precheck_failed", message: caseNamed("timeout_over_session_limit").message });
});

test("主入口的 stdin 为空（接 /dev/null，或只送一个换行）：退出码 0，标准输出恰是一条 scope_done{precheck_failed}、scopeId 为 unknown，标准错误恰是一行诊断，没有别的输出（真子进程，不设 EVENTS_FD）", async () => {
  const told = "交给这个 worker 的 job 不是 JSON 对象，读不出它的 worker 协议版本，这个 worker 是 2，没有执行这个 job。";
  for (const stdin of [null, "\n"]) {
    assert.deepStrictEqual(await midsceneWorkerExit([], { stdin }), {
      code: 0, signal: null,
      stdout: `{"type":"scope_done","scopeId":"unknown","status":"error","errorType":"precheck_failed","message":"${told}"}\n`,
      stderr: `worker: precheck failed — ${told}\n`,
    }, JSON.stringify(stdin));
  }
});

test("主入口从 stdin 的原始字节读起：字面量 2.0 与 2e0、异版本且缺 scope、scope.id 含孤立的代理码元（异版本与同版本各一）、同版本但设备目标没有设备请求、顶层 null、不是 UTF-8 的字节（含读得出 scope.id 的合法 job 里的一个坏字节，不换成替换字符之后放行）、嵌套 33 层、65 个字符的数字，标准输出都恰是一行、读成唯一一条 scope_done{precheck_failed}，scopeId 是能按 UTF-8 编码的非空字符串，说明与夹具逐字相同，退出码 0，不建会话（真子进程）", async () => {
  for (const name of ["version_decimal_point", "version_exponent", "version_checked_before_missing_scope",
    "version_checked_before_lone_surrogate_scope_id", "scope_id_lone_surrogate",
    "device_target_without_device_request", "json_null", "not_utf8", "not_utf8_in_otherwise_valid_job", "nesting_33_levels_of_arrays",
    "number_65_chars_integer"]) {
    const c = caseNamed(name);
    const result = await runWorker(Buffer.concat([caseLine(c), Buffer.from("\n")]), baseEnv());
    assert.equal(result.code, 0, `${name}：${result.err.slice(-800)}`);
    assert.deepEqual(onlyStdoutLine(result.out, name),
      { type: "scope_done", scopeId: expectedScopeId(c), status: "error", errorType: "precheck_failed", message: c.message }, name);
  }
});

test("主入口的版本核对先于读 job 行的任何别的键：缺 schemaVersion 的 job（scenarios 也缺）标准输出恰是一行、读成唯一一条 precheck_failed", async () => {
  const job = { scope: { id: "old", name: "old" }, engine: "midscene", assertionVotes: 1 };
  const result = await runWorker(Buffer.from(JSON.stringify(job) + "\n"), baseEnv());
  assert.equal(result.code, 0, result.err.slice(-800));
  assert.deepEqual(onlyStdoutLine(result.out, "缺 schemaVersion"), { type: "scope_done", scopeId: "old", status: "error",
    errorType: "precheck_failed",
    message: `交给这个 worker 的 job 没有记下 worker 协议版本，这个 worker 是 ${WORKER_PROTOCOL_VERSION}，没有执行这个 job。` });
});

test("云端的两个边缘：job 行从对象存储读（JOB_S3_URI）、事件直写 events 表（EVENTS_DDB_TABLE）；对象里的 schemaVersion 写成 2e0，或异版本且 scope.id 含孤立的代理码元，或嵌套 33 层、有 65 个字符的数字，建会话之前拒绝，events 表里恰有一条 scope_done{precheck_failed}，正文与夹具逐字相同；假端点收到的请求恰是读这个对象的一次 GetObject 与写这条事件的一次 PutItem，没有别的（不建会话）（真子进程，AWS 的两个端点是本机回环上的假端点，不联网）", async () => {
  const objects = new Map<string, Buffer>();
  const putItems: Array<{ Item: Record<string, { S?: string; N?: string }> }> = [];
  // 收到的每一个请求：带 x-amz-target 的记操作名，别的记方法与不带查询串的路径
  const requests: string[] = [];
  const server = http.createServer((req, res) => {
    const target = String(req.headers["x-amz-target"] ?? "");
    requests.push(target ? target.slice(target.lastIndexOf(".") + 1) : `${req.method} ${(req.url ?? "").split("?")[0]}`);
    const chunks: Buffer[] = [];
    req.on("data", (d: Buffer) => chunks.push(d));
    req.on("end", () => {
      if (req.method === "GET") {
        const body = objects.get((req.url ?? "").split("?")[0]);
        res.writeHead(body === undefined ? 404 : 200, { "Content-Length": String(body?.length ?? 0) });
        res.end(body ?? "");
        return;
      }
      if (String(req.headers["x-amz-target"] ?? "").endsWith(".PutItem")) putItems.push(JSON.parse(Buffer.concat(chunks).toString("utf-8")));
      res.writeHead(200, { "Content-Type": "application/x-amz-json-1.0" });
      res.end("{}");
    });
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address() as import("node:net").AddressInfo;
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-precheck-cloud-"));
  try {
    const env = {
      ...baseEnv(), HOME: dir,
      AWS_CONFIG_FILE: path.join(dir, "absent"), AWS_SHARED_CREDENTIALS_FILE: path.join(dir, "absent"),
      AWS_REGION: "us-east-1", AWS_ACCESS_KEY_ID: "test-access-key", AWS_SECRET_ACCESS_KEY: "test-secret-key",
      AWS_ENDPOINT_URL: `http://127.0.0.1:${port}`,
      JOB_S3_URI: "s3://bkt/run-1/jobs/web.json", EVENTS_DDB_TABLE: "events", RUN_ID: "run-1", SCOPE_ID: "web",
    };
    for (const name of ["version_exponent", "version_checked_before_lone_surrogate_scope_id", "nesting_33_levels_of_arrays",
      "number_65_chars_integer"]) {
      const c = caseNamed(name);
      objects.set("/bkt/run-1/jobs/web.json", Buffer.concat([caseLine(c), Buffer.from("\n")]));
      putItems.length = 0;
      requests.length = 0;
      const result = await runWorker(null, env);
      assert.equal(result.code, 0, `${name}：${result.err.slice(-800)}`);
      assert.deepEqual([...requests].sort(), ["GET /bkt/run-1/jobs/web.json", "PutItem"].sort(), name);
      assert.equal(putItems.length, 1, `${name}：${JSON.stringify(putItems)}`);
      assert.deepEqual(putItems[0].Item.pk, { S: "run-1#web" }, name);
      assert.deepEqual(JSON.parse(putItems[0].Item.body.S!),
        { type: "scope_done", scopeId: c.scope_id, status: "error", errorType: "precheck_failed", message: c.message }, name);
    }
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
