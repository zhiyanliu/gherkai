// 建会话前的自检（ADR 0049 决策 7；0048 决策 3、4；0024「worker 协议版本与 job 行的键」）：对称 Nova 的 test_precheck.py，job 行从原始
// 字节读起，拒绝说明与它读同一份跨语言夹具 engines/fixtures/worker-refusals.json、逐字相等。运行：npm test（只执行本文件的命令见 DEVELOPMENT.md「测试」节）。
import { test } from "node:test";
import assert from "node:assert/strict";
import { constants as bufferConstants } from "node:buffer";
import * as fs from "node:fs";
import * as http from "node:http";
import * as os from "node:os";
import * as path from "node:path";
import { Readable } from "node:stream";
import { fileURLToPath } from "node:url";
import { MAX_JOB_NESTING, MAX_NUMBER_LITERAL_CHARS, precheckJob, precheckTarget, Refusal, targetLabel, type TargetEntry } from "../lib/precheck.mjs";
import { JobSource, WORKER_PROTOCOL_VERSION } from "../lib/job-source.mjs";
import { WORKER_TARGETS } from "./run-scope.mjs";
import { decodeText, jsonValue, midsceneWorkerExit, streamText, workerEnv } from "../../testing/worker-exit.mjs";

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

// 通过的几条 job 行用了 jsonValue 不接受、标准 JSON 解析接受的写法（行尾多一个空白，或同一个键出现两次、取后一个）：它们解析出的
// job 与 job-lines.json 里名为这个值的那一份相同
const LENIENT_PASSES: Record<string, string> = {
  passes_version_duplicate_key_later_is_integer: "desktop",
  passes_trailing_space: "desktop",
  passes_trailing_tab: "desktop",
  passes_trailing_carriage_return: "desktop",
};

/** 通过时自检应交回的 job：LENIENT_PASSES 里的取对应的那一份 golden；其余的只能由这一行本身得出（行由夹具的生成规则拼出，2.0、
 *  3e2、-0 这类写法解析之后的值要读这一行才知道），按 jsonValue 读。 */
function expectedJob(c: JobCase, line: Buffer): unknown {
  const golden = LENIENT_PASSES[c.name];
  return golden !== undefined ? GOLDEN[golden] : jsonValue(decodeText(line, c.name));
}

test("同一行 job 交给两个 worker 得到同一个放行或拒绝、拒绝时同一句（跨语言夹具逐条相等）：解析之前的文本预检按文本从前往后报先遇到的嵌套过深或数字过长，各一句；不是 JSON 对象一句；版本不同只在两边都有值时说，没有记下与不是整数各是一句；先核协议版本、再核形态、最后核目标与预算；整数按原始行里的字面量判断；形态违约点名缺了哪个键或不合哪一条", () => {
  assert.ok(REFUSALS.job_cases.length > 0);
  for (const c of REFUSALS.job_cases) {
    const line = caseLine(c);
    const got = precheckJob(line, REFUSALS.targets);
    if (c.message === null) {
      // 通过时交回解析出的 job，主流程读的就是它；按类型严格比：assert.deepEqual 按 == 比，1 与 "1"、1 与 true 照样相等
      assert.deepStrictEqual(got, expectedJob(c, line), c.name);
    } else {
      // 拒绝时交回的 scopeId 与夹具定下的那一个整份相等；夹具定下的须是事件核对接受的值：能按 UTF-8 编码的非空字符串
      const scopeId = expectedScopeId(c);
      assert.ok(typeof scopeId === "string" && scopeId.length > 0 && !/\p{Cs}/u.test(scopeId), c.name);
      assert.deepStrictEqual(got, new Refusal(c.message, scopeId), c.name);
    }
  }
});

/** job-lines.json 里 desktop 那份 job 按 core 写 job 行的写法写出的一行；几处位置换成给出的写法（原样拼进去），step0 与 top 拼在
 *  第 0 步与整个 job 的末尾。 */
function desktopLine(at: { schemaVersion?: string; scopeId?: string; step1Index?: string; step0?: string; top?: string } = {}): string {
  return `{"schemaVersion": ${at.schemaVersion ?? "2"}, "scope": {"id": ${at.scopeId ?? '"web"'}, "name": "web"}, "engine": "novaact", `
    + `"scenarios": [{"id": "f.feature:3", "name": "s", "steps": [{"index": 0, "keyword": "Given", "text": "https://x/"${at.step0 ?? ""}}, `
    + `{"index": ${at.step1Index ?? "1"}, "keyword": "Then", "text": "看到标题"}]}], "assertionVotes": 1, "timeoutS": null, `
    + `"target": {"device": "desktop", "uiKind": "web"}, "deviceRequest": null${at.top ?? ""}}`;
}

test("夹具里要紧的写法确实到了原始字节：literal 的位置保留 2.0、2e0、\\ud800 这类写法（序列化之后再替换），不经解析抹平；golden 里的数照原样写回（1500.0 不写成 1500）；分隔与 core 写 job 行的相同；nested_arrays 写成嵌套的数组，long_integers 写成给定位数的整数，escaped_newlines 写成由 \\n 转义组成的字符串；新加的键排在所在对象的末尾", () => {
  const names = [
    "passes_string_of_8000000_escapes", "version_decimal_point", "version_exponent", "step_index_decimal_point", "scope_id_lone_surrogate",
    "nesting_beyond_both_parsers", "integer_5000_digits_in_unknown_key", "nesting_33_levels_mixed", "passes_android_web",
  ];
  assert.deepStrictEqual(Object.fromEntries(names.map((name) => [name, decodeText(caseLine(caseNamed(name)), name)])), {
    passes_string_of_8000000_escapes: desktopLine({ top: `, "futureKey": "${"\\n".repeat(8_000_000)}"` }),
    version_decimal_point: desktopLine({ schemaVersion: "2.0" }),
    version_exponent: desktopLine({ schemaVersion: "2e0" }),
    step_index_decimal_point: desktopLine({ step1Index: "1.0" }),
    scope_id_lone_surrogate: desktopLine({ scopeId: '"a\\ud800"' }),
    nesting_beyond_both_parsers: desktopLine({ top: `, "x": ${"[".repeat(1_000_000)}${"]".repeat(1_000_000)}` }),
    integer_5000_digits_in_unknown_key: desktopLine({ top: `, "futureKey": ${"1".repeat(5000)}` }),
    nesting_33_levels_mixed: desktopLine({ step0: `, "futureKey": ${'{"k":['.repeat(14)}${"]}".repeat(14)}` }),
    // golden 里写成带小数点的数：timeoutS 与 deviceRequest.acquireTimeoutS 原样到达自检，与 Nova 一侧生成的字节相同
    passes_android_web: '{"schemaVersion": 2, "scope": {"id": "aw", "name": "aw"}, "engine": "midscene", "scenarios": [{"id": "f.feature:3", '
      + '"name": "s", "steps": [{"index": 0, "keyword": "Given", "text": "https://x/"}, {"index": 1, "keyword": "Then", "text": "看到标题"}]}], '
      + '"assertionVotes": 3, "timeoutS": 1500.0, "target": {"device": "android", "uiKind": "web"}, "deviceRequest": {"provider": '
      + '"aws-device-farm", "billingMethod": "METERED", "projectArn": "arn:aws:devicefarm:us-west-2:123456789012:project:p", '
      + '"acquireTimeoutS": 600.0, "osVersion": "15"}}',
  });
});

test("job 行解出的字符数超过运行时的字符串长度上限时读不成文本，与不是 UTF-8 的行同一句、scopeId 记 unknown，不抛出", () => {
  // 解码器对这样长的行抛出的不是 TypeError：自检只接不是 UTF-8 的那一种时，这一行让 worker 以 1 退出、没有 scope_done
  const got = precheckJob(Buffer.alloc(bufferConstants.MAX_STRING_LENGTH + 1, 0x20), REFUSALS.targets);
  // 交回的拒绝整份比（deepStrictEqual 连原型一起比）；夹具给不是 UTF-8 的行定下的也是这一句
  const told = "交给这个 worker 的 job 不是 JSON 对象，读不出它的 worker 协议版本，这个 worker 是 2，没有执行这个 job。";
  assert.deepStrictEqual({ got, notUtf8: caseNamed("not_utf8").message }, { got: new Refusal(told, "unknown"), notUtf8: told });
});

test("运行时不提供 JSON 解析的源文本时，worker 在任何入口之前以 1 退出并说明需要的 Node.js 版本，不把每个 job 说成协议版本不是整数（真子进程，用 V8 的开关关掉这项功能；能力自述、匹配查询与 job 模式三个入口都核）", async () => {
  // 这项功能关掉之后，自检读不出数字的原始写法：拒绝必须发生在入口之前，否则形态完整的 job 会被说成「记下的 worker 协议版本不是整数」。
  // 三个入口的整份出口一起比：退出码 1、没有被信号结束、标准输出为空（不发任何事件）、标准错误恰是那一句；版本号是执行这个测试的 Node
  const entries = { capabilities: [["--capabilities"], null], matchSteps: [["--match-steps"], "[]\n"],
    job: [[], JSON.stringify(GOLDEN.desktop) + "\n"] } as const;
  const got: Record<string, unknown> = {};
  for (const [name, [args, stdin]] of Object.entries(entries)) {
    got[name] = await midsceneWorkerExit([...args], { stdin, nodeArgs: ["--no-harmony-json-parse-with-source"] });
  }
  const refused = { code: 1, signal: null, stdout: "",
    stderr: `这个 worker 需要 Node.js 22 或更新的版本，当前的 Node.js（${process.version}）在解析 JSON 时不提供数字的原始写法。\n` };
  assert.deepStrictEqual(got, { capabilities: refused, matchSteps: refused, job: refused });
});

test("桌面 job 对真实 WORKER_TARGETS 通过", () => {
  assert.equal(precheckTarget({ target: { device: "desktop", uiKind: "web" }, timeoutS: 300 }, WORKER_TARGETS), null);
  assert.equal(precheckTarget({ target: { device: "desktop", uiKind: "web" }, timeoutS: null }, WORKER_TARGETS), null);  // 预算为空：协议允许，core 不再产出
  // golden 照原样写出（1500.0 不写成 1500）：core 写出的就是这份字节
  for (const name of ["desktop", "android_web", "ios_app"]) {
    assert.deepStrictEqual(precheckJob(caseLine({ name, base: name, message: null }), WORKER_TARGETS), GOLDEN[name], name);
  }
});

test("core 的官方事件样本里执行前失败那一条取本 worker 的实际说明（拒绝句改了而样本没跟上时这条失败）", () => {
  const samples = JSON.parse(fs.readFileSync(path.resolve(FIXTURES, "../../core/tests/fixtures/official_worker_events.json"), "utf-8")) as {
    sequences: Array<{ name: string; lines: Array<{ line: string }> }>;
  };
  const seq = samples.sequences.find((s) => s.name === "midscene-device-precheck");
  assert.ok(seq);
  const sampled = JSON.parse(seq.lines[seq.lines.length - 1].line);
  // golden 里 Android 网页那份 job 照原样写出（acquireTimeoutS 是 600.0），只把 timeoutS 改成样本里的 99999
  const got = precheckJob(caseLine({ name: "android_web", base: "android_web", message: null, set: { timeoutS: 99999 } }), WORKER_TARGETS);
  // 返回值整份比（deepStrictEqual 连原型一起比）：说明取样本里那一行的，scopeId 是这份 job 的 aw
  assert.deepStrictEqual(got, new Refusal(sampled.message, "aw"));
});

test("本 worker 的协议版本常量与跨语言 golden、拒绝说明的夹具一致；文本预检的两个上限与夹具一致", () => {
  // 协议版本与文本预检的两个上限（32 层、64 个字符）都按类型严格比：assert.equal 按 == 比，常量写成 "2" 时 "2" == 2 照样成立
  assert.strictEqual(WORKER_PROTOCOL_VERSION, 2);
  assert.strictEqual(REFUSALS.worker_protocol_version, 2);
  assert.deepStrictEqual([MAX_JOB_NESTING, MAX_NUMBER_LITERAL_CHARS, REFUSALS.max_job_nesting, REFUSALS.max_number_literal_chars],
    [32, 64, 32, 64]);
  assert.deepStrictEqual(Object.fromEntries(Object.entries(GOLDEN).map(([name, job]) => [name, job.schemaVersion])),
    { desktop: 2, android_web: 2, ios_app: 2 });
});

test("设备 job 被只声明桌面网页的 worker 拒绝，消息是产品语言；本 worker 的真实 targets 接受同一个 job", () => {
  const job = { target: { device: "ios", uiKind: "app" }, timeoutS: 1500 };
  const msg = precheckTarget(job, DESKTOP_ONLY_TARGETS);
  // 整句相等：只说目标与该怎么办，不带设计文档的编号或内部模块名
  assert.equal(msg, "这个 worker 不支持在 iOS 应用上执行测试（它支持：桌面网页）。请改用支持该目标的引擎。");
  assert.equal(precheckTarget(job, WORKER_TARGETS), null);
});

test("墙钟预算超过会话上限被拒绝；等于上限、没带预算、桌面无上限都通过", () => {
  const over = precheckTarget({ target: { device: "android", uiKind: "web" }, timeoutS: 9000 }, DEVICE_TARGETS);
  assert.equal(over, "这个 job 的墙钟预算 9000 秒超过了 Android 网页的会话上限 8000 秒。请调低这个 scope 的 @timeout 或 --default-job-timeout。");
  assert.equal(precheckTarget({ target: { device: "android", uiKind: "web" }, timeoutS: 8000 }, DEVICE_TARGETS), null);
  assert.equal(precheckTarget({ target: { device: "android", uiKind: "web" } }, DEVICE_TARGETS), null);
  assert.equal(precheckTarget({ target: { device: "desktop", uiKind: "web" }, timeoutS: 1e9 }, DEVICE_TARGETS), null);
});

test("设备受支持但界面类型不受支持也被拒绝（与 Nova 侧对称）", () => {
  const msg = precheckTarget({ target: { device: "android", uiKind: "app" } }, [{ device: "android", ui_kinds: ["web"] }]);
  assert.equal(msg, "这个 worker 不支持在 Android 应用上执行测试（它支持：Android 网页）。请改用支持该目标的引擎。");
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
  // 交回的值连类型一起比：先核它是字节数组，再按字节整份比。只比 Buffer.from(交回的值) 时，交回字符串或数的数组也会被换成字节
  const asBytes = (got: unknown) => [got instanceof Uint8Array, got instanceof Uint8Array ? Buffer.from(got) : got];
  const saved = Object.getOwnPropertyDescriptor(process, "stdin");
  const savedUri = process.env.JOB_S3_URI;
  try {
    // 不设 JOB_S3_URI：从 stdin 读
    delete process.env.JOB_S3_URI;
    Object.defineProperty(process, "stdin", { value: Readable.from([content]), configurable: true });
    try {
      assert.deepStrictEqual(asBytes(await JobSource.fromEnv().read()), [true, raw]);
    } finally {
      if (saved) Object.defineProperty(process, "stdin", saved);
    }
    // 设了 JOB_S3_URI：从 GetObject 读同一份内容
    process.env.JOB_S3_URI = "s3://bkt/run-1/jobs/web.json";
    const client = { send: async () => ({ Body: { transformToByteArray: async () => new Uint8Array(content) } }) };
    assert.deepStrictEqual(asBytes(await JobSource.fromEnv().read(client)), [true, raw]);
  } finally {
    if (savedUri === undefined) delete process.env.JOB_S3_URI; else process.env.JOB_S3_URI = savedUri;
  }
});

test("主入口在建会话之前自检：真子进程收到墙钟预算 9000 秒的 android/web job（超过本 worker 自述的会话上限 8880 秒；timeoutS 写成 9000，或 core 写出的 9000.0），退出码 0，标准输出恰是预算超过会话上限那一条 scope_done、scopeId 为 aw，标准错误恰是一行诊断", async () => {
  // 9000 秒（服务商的会话硬上限）大于本 worker 自述的 max_session_s 8880：自检在建会话之前拒绝，不发 scope_started、零会话费用。
  // 以 golden 里 Android 网页那份 job 为底，其余各键照原样写出（acquireTimeoutS 是 600.0），与 core 交给 worker 的字节同一写法。
  const cases = [
    ["timeout_9000", jobLine("android_web", { set: { timeoutS: 9000 } })],
    ["timeout_9000.0", jobLine("android_web", { literal: { timeoutS: "9000.0" } })],
  ] as const;
  const told = "这个 job 的墙钟预算 9000 秒超过了 Android 网页的会话上限 8880 秒。请调低这个 scope 的 @timeout 或 --default-job-timeout。";
  assert.deepStrictEqual(await exitsOf(cases), cases.map(([name]) => [name, refused("aw", told)]));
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

// ---- 主入口的整份出口：真实子进程（不设 EVENTS_FD、RUN_ID 与 AWS_REGION），比退出码、整个标准输出与整个标准错误 ----
// 期望的说明都写在这里，不取生产代码的常量；输入以 golden 里桌面那份 job 为底，写法与夹具相同（caseLine），与 Nova 一侧的同名用例送
// 同一份字节。各输入的子进程同时起，结果按输入整份比对。

const NOT_AN_OBJECT = "交给这个 worker 的 job 不是 JSON 对象，读不出它的 worker 协议版本，这个 worker 是 2，没有执行这个 job。";
const NOT_RECORDED = "交给这个 worker 的 job 没有记下 worker 协议版本，这个 worker 是 2，没有执行这个 job。";
const NOT_AN_INTEGER = "交给这个 worker 的 job 记下的 worker 协议版本不是整数，这个 worker 是 2，没有执行这个 job。";
const anotherVersion = (found: string) => `交给这个 worker 的 job 是 worker 协议版本 ${found}，这个 worker 是 2，没有执行这个 job。`;

/** 自检拒绝时的整份出口：退出码 0，标准输出恰是这一条 scope_done（事件写到标准输出），标准错误恰是一行诊断。 */
function refused(scopeId: string, message: string) {
  return {
    code: 0, signal: null,
    stdout: `{"type":"scope_done","scopeId":"${scopeId}","status":"error","errorType":"precheck_failed","message":"${message}"}\n`,
    stderr: `worker: precheck failed — ${message}\n`,
  };
}

/** 以 golden 里桌面那份 job 为底、按夹具的写法（unset、set、literal）改过的一行 job，后面接 tail（缺省是一个换行）。 */
function desktop(spec: Pick<JobCase, "unset" | "set" | "literal"> = {}, tail = "\n"): Buffer {
  return Buffer.concat([caseLine({ name: "desktop", base: "desktop", message: null, ...spec }), Buffer.from(tail)]);
}

/** 夹具里名为 name 的那一行 job，带换行。 */
function fixtureLine(name: string): Buffer {
  return Buffer.concat([caseLine(caseNamed(name)), Buffer.from("\n")]);
}

/** 各输入同时起真实子进程（环境缺省为 workerEnv()），交回 [输入的名字, 整份出口] 的列表，与期望的列表整份比对。 */
async function exitsOf(stdins: ReadonlyArray<readonly [string, Buffer]>, env?: Record<string, string>) {
  return await Promise.all(stdins.map(async ([name, stdin]) => [name, await midsceneWorkerExit([], { stdin, env })] as const));
}

test("主入口按 job 行的 worker 协议版本拒绝、先于别的核对：与本 worker 的 2 不同时给版本不同那一句、写 job 一侧字面量的精确值（job 一侧较高与较低两种；9007199254740993 照写，不说成超过 2 的 53 次方），缺键或为 null 时给没有记下那一句，记下的不是整数字面量（2.0、2e0、2E0、true、\"2\"）时给不是整数那一句，2.0 不读成 2 放行；版本不同且缺 scope 时 scopeId 为 unknown，重复键取后一个；退出码 0，标准输出恰是这一条 scope_done，标准错误恰是一行诊断（真子进程）", async () => {
  const cases: Array<readonly [string, Buffer, ReturnType<typeof refused>]> = [
    ["version_3", desktop({ set: { schemaVersion: 3 } }), refused("web", anotherVersion("3"))],
    ["version_1", desktop({ set: { schemaVersion: 1 } }), refused("web", anotherVersion("1"))],
    ["version_missing_with_scenarios_missing",
      Buffer.from(JSON.stringify({ scope: { id: "old", name: "old" }, engine: "midscene", assertionVotes: 1 }) + "\n"),
      refused("old", NOT_RECORDED)],
    ["version_null", desktop({ set: { schemaVersion: null } }), refused("web", NOT_RECORDED)],
    ["version_2.0", desktop({ literal: { schemaVersion: "2.0" } }), refused("web", NOT_AN_INTEGER)],
    ["version_2e0", desktop({ literal: { schemaVersion: "2e0" } }), refused("web", NOT_AN_INTEGER)],
    ["version_2E0", desktop({ literal: { schemaVersion: "2E0" } }), refused("web", NOT_AN_INTEGER)],
    ["version_true", desktop({ set: { schemaVersion: true } }), refused("web", NOT_AN_INTEGER)],
    ["version_string_2", desktop({ set: { schemaVersion: "2" } }), refused("web", NOT_AN_INTEGER)],
    ["version_3_without_scope", desktop({ unset: ["scope"], set: { schemaVersion: 3 } }), refused("unknown", anotherVersion("3"))],
    ["version_9007199254740993", desktop({ literal: { schemaVersion: "9007199254740993" } }),
      refused("web", anotherVersion("9007199254740993"))],
    ["duplicate_key_2_then_3", fixtureLine("version_duplicate_key_takes_the_later"), refused("web", anotherVersion("3"))],
  ];
  assert.deepStrictEqual(await exitsOf(cases.map(([name, stdin]) => [name, stdin] as const)),
    cases.map(([name, , expected]) => [name, expected]));
});

test("主入口拒绝读不成 JSON 对象的 job 行：读得出 scope.id 的 job 里有一个 0xff 字节（不换成替换字符之后放行）、顶层是 [1,2] 或 null、不认识的键写成 Infinity、timeoutS 写成 NaN（不当作数去核取值范围）、前面带 BOM、后面接文本，都给同一句、scopeId 为 unknown；退出码 0，标准输出恰是这一条 scope_done，标准错误恰是一行诊断，没有回溯（真子进程）", async () => {
  const cases: Array<readonly [string, Buffer]> = [
    ["byte_0xff_in_a_readable_job", fixtureLine("not_utf8_in_otherwise_valid_job")],
    ["top_level_array", Buffer.from("[1,2]\n")],
    ["top_level_null", Buffer.from("null\n")],
    ["infinity_in_unknown_key", desktop({ literal: { futureKey: "Infinity" } })],
    ["timeout_nan", desktop({ literal: { timeoutS: "NaN" } })],
    ["byte_order_mark_before_job", Buffer.concat([Buffer.from([0xef, 0xbb, 0xbf]), desktop()])],
    ["text_after_job", desktop({}, " x\n")],
  ];
  assert.deepStrictEqual(await exitsOf(cases), cases.map(([name]) => [name, refused("unknown", NOT_AN_OBJECT)]));
});

test("自检放行的两种写法（重复键先写 2.0、后写 2，取后一个、按它的字面量判断；合法 job 后面只接一个空格、制表符或 \\r）：主入口过了自检，在建界面那一步因为没有 AWS_REGION 以 1 退出，标准输出为空，标准错误恰是缺 AWS_REGION 那一句（真子进程）", async () => {
  const cases: Array<readonly [string, Buffer]> = [
    ["duplicate_key_2.0_then_2", fixtureLine("passes_version_duplicate_key_later_is_integer")],
    ["space_after_job", desktop({}, " \n")],
    ["tab_after_job", desktop({}, "\t\n")],
    ["carriage_return_after_job", desktop({}, "\r\n")],
  ];
  const passed = { code: 1, signal: null, stdout: "", stderr: "worker fatal: Error: Midscene worker: AWS_REGION 未设——连 AgentCore/Bedrock 需显式 region\n" };
  assert.deepStrictEqual(await exitsOf(cases), cases.map(([name]) => [name, passed]));
});

// ---- 解析之前的文本预检与逐键的形态核对：真实子进程的整份出口 ----
// 每一行照写成具体的输入：以 golden 里的 job（desktop、android_web、ios_app）为底、按夹具的写法改过，或整行写出，与 Nova 一侧的同名用例
// 送同一份字节。子进程的环境设了 AWS_REGION（AWS 端点指向本机一个不通的端口），不设 RUN_ID：放行之后主流程在建界面那一步因为没有
// RUN_ID 以 1 退出、不发事件。

const TOO_DEEP = "交给这个 worker 的 job 嵌套超过 32 层，读不出它的 worker 协议版本，这个 worker 是 2，没有执行这个 job。";
const TOO_LONG = "交给这个 worker 的 job 里有超过 64 个字符的数字，读不出它的 worker 协议版本，这个 worker 是 2，没有执行这个 job。";
const TWO_POW_53_PLUS_1 = "9007199254740993";
const SIXTY_FOUR_ONES = "1".repeat(64);
const REGION_SET_ENV = workerEnv({ AWS_REGION: "us-east-1", AWS_ENDPOINT_URL: "http://127.0.0.1:9" });
const PASSED_PRECHECK = {
  code: 1, signal: null, stdout: "",
  stderr: "worker fatal: Error: 缺少环境变量 RUN_ID（本次运行的编号），无法为浏览器会话或远程访问会话命名。worker 应由 gherkai 命令行工具或云端后端启动，两者都会设置该变量。\n",
};

/** 协议版本相同、形态不合约定时的那一句：what 是冒号之后点名的那一项。 */
const offContract = (what: string) => `交给这个 worker 的 job 不合 worker 协议版本 2 的约定：${what}。没有执行这个 job。`;

/** depth 层嵌套的空数组（最外层的数组算第 1 层）。 */
const nested = (depth: number) => "[".repeat(depth) + "]".repeat(depth);

/** 以 golden 里名为 base 的 job 为底、按夹具的写法（unset、set、literal）改过的一行 job，带换行。 */
function jobLine(base: string, spec: Pick<JobCase, "unset" | "set" | "literal"> = {}): Buffer {
  return Buffer.concat([caseLine({ name: base, base, message: null, ...spec }), Buffer.from("\n")]);
}

/** golden 里桌面那份 job 的原文，在末尾的 } 之前接上 keys 这段原始文本（重复键这类按对象写不出的写法），带换行。 */
function desktopWithKeys(keys: string): Buffer {
  const text = caseLine({ name: "desktop", base: "desktop", message: null }).toString("utf-8");
  assert.ok(text.endsWith("}"));
  return Buffer.from(`${text.slice(0, -1)}${keys}}\n`, "utf-8");
}

test("主入口在解析之前做文本预检：字符串之外的括号超过 32 层（连顶层对象）或数字字面量超过 64 个字符，按文本从前往后报先遇到的那一种；不认识的键与被后一个同名键盖掉的值都在范围之内，5000 位的 schemaVersion 与 5000 层嵌套同样在解析之前拒绝；1 后面接 64 个加号不算超长的数字、归不是 JSON 对象；scopeId 都为 unknown，退出码 0，标准输出恰是这一条 scope_done，标准错误恰是一行诊断（真子进程）", async () => {
  const cases: Array<readonly [string, Buffer, ReturnType<typeof refused>]> = [
    ["nesting_33_levels_under_x", desktop({ literal: { x: nested(32) } }), refused("unknown", TOO_DEEP)],
    ["number_65_chars_integer", desktop({ literal: { futureKey: "1".repeat(65) } }), refused("unknown", TOO_LONG)],
    ["number_65_chars_overridden_by_a_later_duplicate_key", desktopWithKeys(`, "futureKey": ${"1".repeat(65)}, "futureKey": 1`),
      refused("unknown", TOO_LONG)],
    ["long_number_before_deep_nesting", Buffer.from(`{"schemaVersion": 2, "y": ${"1".repeat(65)}, "x": ${nested(32)}}\n`),
      refused("unknown", TOO_LONG)],
    ["deep_nesting_before_long_number", Buffer.from(`{"schemaVersion": 2, "x": ${nested(32)}, "y": ${"1".repeat(65)}}\n`),
      refused("unknown", TOO_DEEP)],
    ["schema_version_of_5000_digits", desktop({ literal: { schemaVersion: "1".repeat(5000) } }), refused("unknown", TOO_LONG)],
    ["nesting_5000_levels", desktop({ literal: { futureKey: nested(5000) } }), refused("unknown", TOO_DEEP)],
    ["plus_signs_after_number", desktop({ literal: { futureKey: `1${"+".repeat(64)}` } }), refused("unknown", NOT_AN_OBJECT)],
  ];
  assert.deepStrictEqual(await exitsOf(cases.map(([name, stdin]) => [name, stdin] as const), REGION_SET_ENV),
    cases.map(([name, , expected]) => [name, expected]));
});

test("恰好 32 层、恰好 64 个字符的数字放行，字符串里的数字与括号（80 个 1、40 个 [、40 个 {）不计入：主入口过了自检，因为没有 RUN_ID 以 1 退出，标准输出为空，标准错误恰是缺 RUN_ID 那一句（真子进程）", async () => {
  const cases: Array<readonly [string, Buffer]> = [
    ["nesting_32_levels_under_x", desktop({ literal: { x: nested(31) } })],
    ["number_64_chars_integer", desktop({ literal: { futureKey: SIXTY_FOUR_ONES } })],
    ["digits_and_brackets_inside_a_string", desktop({ set: { futureKey: `${"1".repeat(80)}${"[".repeat(40)}${"{".repeat(40)}` } })],
  ];
  assert.deepStrictEqual(await exitsOf(cases, REGION_SET_ENV), cases.map(([name]) => [name, PASSED_PRECHECK]));
});

test("协议版本相同之后逐键核形态：必有键缺席、取值不合、整数键的字面量不是整数、按整数或数核的键过了类型核对之后超过 2 的 53 次方（整数字面量按精确值，其余写法按解析得到的值），都点名第一处不合的键；9007199254740993.0 与 1e16 写成的 index 先过不了类型核对；同时缺 scope 与 target 时只报缺 scope、scopeId 为 unknown；退出码 0，标准输出恰是这一条 scope_done，标准错误恰是一行诊断（真子进程）", async () => {
  const votes = offContract("assertionVotes（AI 断言的投票次数）不是 1 到 5 的整数");
  const indexType = offContract("scenarios[0].steps[0].index 不是非负整数");
  const timeoutType = offContract("timeoutS（job 墙钟预算）不是正数或 null");
  const timeoutRange = offContract("timeoutS（job 墙钟预算）超过 2 的 53 次方");
  const noSelection = offContract("缺 deviceRequest.deviceArn 或 deviceRequest.osVersion");
  const cases: Array<readonly [string, Buffer, ReturnType<typeof refused>]> = [
    ["target_missing", desktop({ unset: ["target"] }), refused("web", offContract("缺 target（测试目标）"))],
    ["timeout_missing", desktop({ unset: ["timeoutS"] }), refused("web", offContract("缺 timeoutS（job 墙钟预算）"))],
    ["device_request_missing", desktop({ unset: ["deviceRequest"] }), refused("web", offContract("缺 deviceRequest（设备请求）"))],
    ["timeout_1e400", desktop({ literal: { timeoutS: "1e400" } }), refused("web", timeoutType)],
    ["timeout_string", desktop({ set: { timeoutS: "300" } }), refused("web", timeoutType)],
    ["device_target_without_device_request", jobLine("android_web", { set: { deviceRequest: null } }),
      refused("aw", offContract("设备目标的 deviceRequest（设备请求）不是对象"))],
    ["desktop_with_device_request", desktop({ set: { deviceRequest: {} } }),
      refused("web", offContract("桌面目标的 deviceRequest（设备请求）不是 null"))],
    ["device_request_without_selection", jobLine("android_web", { unset: ["deviceRequest.osVersion"] }), refused("aw", noSelection)],
    ["device_request_with_both_selections_null",
      jobLine("android_web", { set: { "deviceRequest.osVersion": null, "deviceRequest.deviceArn": null } }), refused("aw", noSelection)],
    ["device_request_with_both_selections",
      jobLine("android_web", { set: { "deviceRequest.deviceArn": "arn:aws:devicefarm:us-west-2::device:D1" } }),
      refused("aw", offContract("deviceRequest.deviceArn 与 deviceRequest.osVersion 只能给出其中一项"))],
    ["app_missing", jobLine("ios_app", { unset: ["target.app"] }), refused("ia", offContract("应用目标缺 target.app（应用条目）"))],
    ["app_key_empty", jobLine("ios_app", { set: { "target.app.key": "" } }), refused("ia", offContract("target.app.key 不是非空字符串"))],
    ["assertion_votes_2.0", desktop({ literal: { assertionVotes: "2.0" } }), refused("web", votes)],
    ["assertion_votes_6", desktop({ set: { assertionVotes: 6 } }), refused("web", votes)],
    ["assertion_votes_true", desktop({ set: { assertionVotes: true } }), refused("web", votes)],
    ["step_index_1.0", desktop({ literal: { "scenarios.0.steps.0.index": "1.0" } }), refused("web", indexType)],
    ["step_index_true", desktop({ set: { "scenarios.0.steps.0.index": true } }), refused("web", indexType)],
    ["scope_and_target_missing", desktop({ unset: ["scope", "target"] }), refused("unknown", offContract("缺 scope"))],
    ["step_index_9007199254740993.0", desktop({ literal: { "scenarios.0.steps.0.index": "9007199254740993.0" } }), refused("web", indexType)],
    ["step_index_1e16", desktop({ literal: { "scenarios.0.steps.0.index": "1e16" } }), refused("web", indexType)],
    ["timeout_9007199254740993", desktop({ literal: { timeoutS: TWO_POW_53_PLUS_1 } }), refused("web", timeoutRange)],
    ["timeout_9007199254740994.0", desktop({ literal: { timeoutS: "9007199254740994.0" } }), refused("web", timeoutRange)],
    ["timeout_1e16", desktop({ literal: { timeoutS: "1e16" } }), refused("web", timeoutRange)],
    ["acquire_timeout_9007199254740993", jobLine("android_web", { literal: { "deviceRequest.acquireTimeoutS": TWO_POW_53_PLUS_1 } }),
      refused("aw", offContract("deviceRequest.acquireTimeoutS（获取预算）超过 2 的 53 次方"))],
  ];
  assert.deepStrictEqual(await exitsOf(cases.map(([name, stdin]) => [name, stdin] as const), REGION_SET_ENV),
    cases.map(([name, , expected]) => [name, expected]));
});

// 读 job 行的一方忽略各层对象里本 worker 不认识的键（ADR 0037 决策 7「读的一方」），结果与不带它们的 job 相同。桌面 job 里就有的各层
// （顶层、scope、target、scenario、step）各一个键，合在一份里；设备请求、应用条目（target.app）与 step 的多行参数（argument，docString
// 与 dataTable 两种写法各读各的键）只在相应的 job 里出现，这几层各在以那种 job 为底的一行里另加一个键。Nova Act 一侧的同名用例送同一组键
const UNKNOWN_KEYS_AT_EVERY_LEVEL = { futureKey: 1, "scope.futureKey": "x", "target.futureKey": { k: 1 }, "scenarios.0.futureKey": [1],
  "scenarios.0.steps.0.futureKey": null };
const DOC_STRING = { kind: "docString", content: "多行\n文本" };
const DATA_TABLE = { kind: "dataTable", rows: [["a", "b"], ["c", "d"]] };

test("形态合约定的 job 放行：桌面 job 的 timeoutS 为 null，index 写成 -0 或恰为 2 的 53 次方，多出不认识的键（只在顶层，或顶层与各层嵌套的对象里各一个），step 带 docString 或 dataTable 的多行参数、参数里多不多一个不认识的键，timeoutS 写成 9007199254740993.0（解析得到 2 的 53 次方，过得了范围核对）；Android 网页 job 的 acquireTimeoutS 写成 9007199254740993.0、timeoutS 写成 600.0，golden 原样（timeoutS 写作 1500.0、acquireTimeoutS 写作 600.0），以及顶层与各层嵌套的对象里各多一个不认识的键；iOS 应用 job 的 golden 原样，以及顶层、各层嵌套的对象、设备请求与应用条目里各多一个不认识的键；都按解析得到的值判；主入口过了自检，因为没有 RUN_ID 以 1 退出，标准输出为空，标准错误恰是缺 RUN_ID 那一句，带那些键的 job 与不带的相同（真子进程）", async () => {
  const cases: Array<readonly [string, Buffer]> = [
    ["timeout_null", desktop()],
    ["step_index_negative_zero", desktop({ literal: { "scenarios.0.steps.0.index": "-0" } })],
    ["unknown_top_level_key", desktop({ set: { futureKey: 1 } })],
    ["unknown_keys_at_every_level", desktop({ set: UNKNOWN_KEYS_AT_EVERY_LEVEL })],
    ["argument_doc_string", desktop({ set: { "scenarios.0.steps.0.argument": DOC_STRING } })],
    ["argument_doc_string_with_an_unknown_key", desktop({ set: { "scenarios.0.steps.0.argument": { ...DOC_STRING, futureKey: 1 } } })],
    ["argument_data_table", desktop({ set: { "scenarios.0.steps.0.argument": DATA_TABLE } })],
    ["argument_data_table_with_an_unknown_key",
      desktop({ set: { "scenarios.0.steps.0.argument": { ...DATA_TABLE, futureKey: { k: 1 } } } })],
    ["step_index_9007199254740992", desktop({ literal: { "scenarios.0.steps.0.index": "9007199254740992" } })],
    ["timeout_9007199254740993.0_reads_as_2_53", desktop({ literal: { timeoutS: "9007199254740993.0" } })],
    ["acquire_timeout_9007199254740993.0", jobLine("android_web", { literal: { "deviceRequest.acquireTimeoutS": "9007199254740993.0" } })],
    ["timeout_600.0", jobLine("android_web", { literal: { timeoutS: "600.0" } })],
    ["android_web_as_written_in_the_golden", jobLine("android_web")],
    ["android_web_with_unknown_keys_at_every_level",
      jobLine("android_web", { set: { ...UNKNOWN_KEYS_AT_EVERY_LEVEL, "deviceRequest.futureKey": { k: [1] } } })],
    ["ios_app_as_written_in_the_golden", jobLine("ios_app")],
    ["ios_app_with_unknown_keys_at_every_level",
      jobLine("ios_app", { set: { ...UNKNOWN_KEYS_AT_EVERY_LEVEL, "deviceRequest.futureKey": { k: [1] }, "target.app.futureKey": "z" } })],
  ];
  assert.deepStrictEqual(await exitsOf(cases, REGION_SET_ENV), cases.map(([name]) => [name, PASSED_PRECHECK]));
});

test("index 写成整数字面量 9007199254740993 或 64 位整数：设了 RUN_ID、假凭证与区域、AWS 端点指向本机回环上记下全部请求的假端点（建会话的请求发得出去的环境），退出码 0，标准输出恰是超过 2 的 53 次方那一条 scope_done，标准错误恰是一行诊断，假端点一个请求也没有收到；同一环境下 golden 原样的桌面 job（index 为 0）过了自检，假端点恰好收到一次建会话的请求（真子进程）", async () => {
  // 假端点对每个请求答 404：SDK 对 404 不重试，正对照收到的请求个数因此不随重试的设置变化
  const requests: string[] = [];
  const server = http.createServer((req, res) => {
    requests.push(`${req.method} ${req.url}`);
    req.resume();
    req.on("end", () => { res.writeHead(404, { "Content-Length": "2" }); res.end("{}"); });
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address() as import("node:net").AddressInfo;
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-precheck-no-session-"));
  try {
    const env = workerEnv({
      HOME: dir, AWS_CONFIG_FILE: path.join(dir, "absent"), AWS_SHARED_CREDENTIALS_FILE: path.join(dir, "absent"),
      AWS_REGION: "us-east-1", AWS_ACCESS_KEY_ID: "test-access-key", AWS_SECRET_ACCESS_KEY: "test-secret-key",
      AWS_ENDPOINT_URL: `http://127.0.0.1:${port}`, RUN_ID: "20260629T141207Z-a3f9c1",
    });
    const got = await exitsOf([
      ["9007199254740993", desktop({ literal: { "scenarios.0.steps.0.index": TWO_POW_53_PLUS_1 } })],
      ["64_digits", desktop({ literal: { "scenarios.0.steps.0.index": SIXTY_FOUR_ONES } })],
    ], env);
    const afterRefusals = [...requests];
    // 正对照：拒绝的两行结束之后才起，它的请求不混进上面那份应为空的序列；空序列因此出自自检的拒绝，不出自这个环境发不出请求。
    // 这一行在请求失败之后的退出码与输出不属这一条用例
    await midsceneWorkerExit([], { stdin: desktop(), env });
    const beyond = refused("web", offContract("scenarios[0].steps[0].index 超过 2 的 53 次方"));
    assert.deepStrictEqual([got, afterRefusals, requests],
      [[["9007199254740993", beyond], ["64_digits", beyond]], [], ["PUT /browsers/aws.browser.v1/sessions/start"]]);
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// ---- 目标与墙钟预算：与夹具同一份 targets（桌面网页，与会话上限 8880 秒的 Android 网页），自检的返回值 ----

/** 墙钟预算超过 Android 网页会话上限 8880 秒时的那一句：budget 是说明里写出的预算秒数。 */
const overTheAndroidWebSessionLimit = (budget: string) =>
  `这个 job 的墙钟预算 ${budget} 秒超过了 Android 网页的会话上限 8880 秒。请调低这个 scope 的 @timeout 或 --default-job-timeout。`;

test("以 golden 里 Android 网页那份 job 为底、timeoutS 写成下列字面量，交给自检：9e15 与 9007199254740993.0 超过会话上限，说明里的预算按解析得到的值写成整数（9000000000000000、9007199254740992），与 Nova 一侧逐字相同；1e21 同样大于会话上限，但先由形态核对按超过 2 的 53 次方拒绝，不给超过会话上限那一句；等于上限的 8880 与 null 放行，交回解析出的 job；scopeId 都为 aw", () => {
  const cases: Array<readonly [string, unknown]> = [
    ["9e15", new Refusal(overTheAndroidWebSessionLimit("9000000000000000"), "aw")],
    ["9007199254740993.0", new Refusal(overTheAndroidWebSessionLimit("9007199254740992"), "aw")],
    ["1e21", new Refusal(offContract("timeoutS（job 墙钟预算）超过 2 的 53 次方"), "aw")],
    ["8880", { ...GOLDEN.android_web, timeoutS: 8880 }],
    ["null", { ...GOLDEN.android_web, timeoutS: null }],
  ];
  const lineOf = (timeout: string) => caseLine({ name: timeout, base: "android_web", literal: { timeoutS: timeout }, message: null });
  assert.deepStrictEqual(cases.map(([timeout]) => [timeout, precheckJob(lineOf(timeout), REFUSALS.targets)]), cases);
});

// ---- 拒绝事件的形态：scopeId 的取法，回写的标识在建会话之前核过（真实子进程的整份出口）----

test("主入口从 stdin 的原始字节读起：scope.id 写成 \\ud800 或 a\\ud800（同版本），或异版本 job 的 scope.id 写成 \\ud800 时，scopeId 为 unknown；异版本 job 的 scope.id 读得出（s1）时取它；scenarios[0].id 为空串或含孤立的代理码元时在建会话之前点名这个标识；不认识的键下嵌套 33 层、steps[1].index 超过 2 的 53 次方、不是 UTF-8 的字节各给自己那一句；退出码 0，标准输出恰是这一条 scope_done，标准错误恰是一行诊断；自检放过这一行时 worker 在建界面那一步因为没有 AWS_REGION 以 1 退出，出口与此不同（真子进程）", async () => {
  const scopeIdNotUtf8 = offContract("scope.id 含不能按 UTF-8 编码的字符");
  const cases: Array<readonly [string, Buffer, ReturnType<typeof refused>]> = [
    ["scope_id_lone_surrogate", desktop({ literal: { "scope.id": '"\\ud800"' } }), refused("unknown", scopeIdNotUtf8)],
    ["scope_id_lone_surrogate_after_a_letter", fixtureLine("scope_id_lone_surrogate"), refused("unknown", scopeIdNotUtf8)],
    ["version_3_with_lone_surrogate_scope_id", fixtureLine("version_checked_before_lone_surrogate_scope_id"),
      refused("unknown", anotherVersion("3"))],
    ["version_3_with_scope_id_s1", Buffer.from('{"schemaVersion": 3, "scope": {"id": "s1"}}\n'), refused("s1", anotherVersion("3"))],
    ["scenario_id_empty", desktop({ set: { "scenarios.0.id": "" } }), refused("web", offContract("scenarios[0].id 不是非空字符串"))],
    ["scenario_id_lone_surrogate", desktop({ literal: { "scenarios.0.id": '"a\\udc00"' } }),
      refused("web", offContract("scenarios[0].id 含不能按 UTF-8 编码的字符"))],
    ["nesting_33_levels_of_arrays", fixtureLine("nesting_33_levels_of_arrays"), refused("unknown", TOO_DEEP)],
    ["step_index_beyond_2_53", fixtureLine("step_index_beyond_2_53"),
      refused("web", offContract("scenarios[0].steps[1].index 超过 2 的 53 次方"))],
    ["not_utf8", fixtureLine("not_utf8"), refused("unknown", NOT_AN_OBJECT)],
  ];
  assert.deepStrictEqual(await exitsOf(cases.map(([name, stdin]) => [name, stdin] as const)),
    cases.map(([name, , expected]) => [name, expected]));
});

const SEVEN_DAYS_S = 7 * 24 * 60 * 60;
// 整份比对时换下 expires_at 的值：它是写入时刻加 7 天，写入时刻不受控
const WRITTEN_PLUS_SEVEN_DAYS = "写入时刻加 7 天";

/** PutItem 的请求体，其中 Item 的 expires_at 恰是 {N: 十进制整数}、落在执行前后两个时刻（秒）各加 7 天之间时换成
 *  WRITTEN_PLUS_SEVEN_DAYS，其余照原样；不合时保持原值，整份比对因此失败并显出它。 */
function expiryInRange(putItems: unknown[], before: number, after: number): unknown[] {
  return putItems.map((body) => {
    const copy = structuredClone(body) as { Item?: Record<string, unknown> } | null;
    const expiry = copy?.Item?.expires_at as Record<string, unknown> | undefined;
    if (expiry !== null && typeof expiry === "object" && Object.keys(expiry).join() === "N" && typeof expiry.N === "string"
      && /^\d+$/.test(expiry.N) && before + SEVEN_DAYS_S <= Number(expiry.N) && Number(expiry.N) <= after + SEVEN_DAYS_S) {
      copy!.Item!.expires_at = WRITTEN_PLUS_SEVEN_DAYS;
    }
    return copy;
  });
}

test("云端的两个边缘：job 行从对象存储读（JOB_S3_URI）、事件直写 events 表（EVENTS_DDB_TABLE）。对象的内容与本文件 stdin 入口的用例送的字节相同（schemaVersion 写成 2e0、异版本且 scope.id 含孤立的代理码元、不认识的键下嵌套 33 层、65 个字符的数字、steps[1].index 超过 2 的 53 次方、设备选择两项都为 null，后接一个换行）：退出码 0，标准输出为空，标准错误恰是 stdin 入口的那一行诊断；假端点依次恰好收到读这个对象的 GET 与一次 PutItem，没有建会话的请求；PutItem 整份比对：表是 events，pk 取 RUN_ID 与 SCOPE_ID（chan，与 job 的 scope.id 都不同），seq 为 1，body 与 stdin 入口写到标准输出的那一行逐字相同（scopeId 取自 job），expires_at 按执行前后的时刻比范围（真子进程，AWS 的两个端点是本机回环上的假端点，不联网）", async () => {
  const objects = new Map<string, Buffer>();
  const putItems: unknown[] = [];
  // 收到的每一个请求：方法与带查询串的整个路径，带 x-amz-target 的再接上它
  const requests: string[] = [];
  const server = http.createServer(async (req, res) => {
    const target = String(req.headers["x-amz-target"] ?? "");
    requests.push(target ? `${req.method} ${req.url} ${target}` : `${req.method} ${req.url}`);
    // 请求体按字节收齐、严格解码，PutItem 的请求体再按与 jsonLines 相同的规则读成一个 JSON 值
    const text = await streamText(req, `${target || req.method} 的请求体`);
    if (req.method === "GET") {
      const body = objects.get((req.url ?? "").split("?")[0]);
      res.writeHead(body === undefined ? 404 : 200, { "Content-Length": String(body?.length ?? 0) });
      res.end(body ?? "");
      return;
    }
    if (target.endsWith(".PutItem")) putItems.push(jsonValue(text));
    res.writeHead(200, { "Content-Type": "application/x-amz-json-1.0" });
    res.end("{}");
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address() as import("node:net").AddressInfo;
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-precheck-cloud-"));
  try {
    const env = workerEnv({
      HOME: dir, AWS_CONFIG_FILE: path.join(dir, "absent"), AWS_SHARED_CREDENTIALS_FILE: path.join(dir, "absent"),
      AWS_REGION: "us-east-1", AWS_ACCESS_KEY_ID: "test-access-key", AWS_SECRET_ACCESS_KEY: "test-secret-key",
      AWS_ENDPOINT_URL: `http://127.0.0.1:${port}`,
      JOB_S3_URI: "s3://bkt/run-1/jobs/web.json", EVENTS_DDB_TABLE: "events", RUN_ID: "run-1", SCOPE_ID: "chan",
    });
    const cases: Array<readonly [string, Buffer, string, string]> = [
      ["version_exponent", fixtureLine("version_exponent"), "web", NOT_AN_INTEGER],
      ["version_checked_before_lone_surrogate_scope_id", fixtureLine("version_checked_before_lone_surrogate_scope_id"), "unknown",
        anotherVersion("3")],
      ["nesting_33_levels_of_arrays", fixtureLine("nesting_33_levels_of_arrays"), "unknown", TOO_DEEP],
      ["number_65_chars_integer", fixtureLine("number_65_chars_integer"), "unknown", TOO_LONG],
      ["step_index_beyond_2_53", fixtureLine("step_index_beyond_2_53"), "web", offContract("scenarios[0].steps[1].index 超过 2 的 53 次方")],
      ["device_request_with_both_selections_null", fixtureLine("device_request_with_both_selections_null"), "aw",
        offContract("缺 deviceRequest.deviceArn 或 deviceRequest.osVersion")],
    ];
    const got: unknown[] = [];
    for (const [name, line] of cases) {
      objects.set("/bkt/run-1/jobs/web.json", line);
      putItems.length = 0;
      requests.length = 0;
      const before = Math.floor(Date.now() / 1000);
      const exit = await midsceneWorkerExit([], { env });
      const after = Math.floor(Date.now() / 1000);
      got.push([name, exit, [...requests], expiryInRange(putItems, before, after)]);
    }
    assert.deepStrictEqual(got, cases.map(([name, , scopeId, message]) => {
      const fromStdin = refused(scopeId, message);
      return [name, { code: 0, signal: null, stdout: "", stderr: fromStdin.stderr },
        ["GET /bkt/run-1/jobs/web.json?x-id=GetObject", "POST / DynamoDB_20120810.PutItem"],
        [{ TableName: "events", Item: { pk: { S: "run-1#chan" }, seq: { N: "1" }, body: { S: fromStdin.stdout.slice(0, -1) },
          expires_at: WRITTEN_PLUS_SEVEN_DAYS } }]];
    }));
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
