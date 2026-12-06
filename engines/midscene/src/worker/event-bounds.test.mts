// lib/event-bounds.mts 的单测：发出事件之前对说明与设备描述的截断（ADR 0024「字段语义」节「单条事件的大小」条）。
// 运行：npm test（node --import tsx --test "src/**/*.test.mts"）。
//
// 规则由跨语言夹具 engines/fixtures/event-truncation-cases.json 锁住，Nova 的 lib/event_bounds.py 的测试读同一个文件、逐条相等；
// 本文件另核对按真实上限的边界、事件出口的两种通道与 message 截断时写进 worker 日志的完整文字。
import { test } from "node:test";
import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import {
  DEVICE_FIELD_MAX_BYTES, MESSAGE_MAX_BYTES, boundEvent, boundText, truncateUtf8,
} from "../lib/event-bounds.mjs";
import { EventSink } from "../lib/event-sink.mjs";
import { redactSecrets } from "../lib/redact.mjs";
import { jsonLines, jsonValue, readText } from "../../testing/worker-exit.mjs";

const FIXTURE = JSON.parse(fs.readFileSync(
  path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../../fixtures/event-truncation-cases.json"), "utf-8")) as {
  limits: { message_bytes: number; device_field_bytes: number };
  texts: Array<{ input: unknown; max: number; expected: string }>;
  events: Array<{ input: Record<string, unknown>; expected: Record<string, unknown> }>;
};

const size = (s: string): number => Buffer.byteLength(s, "utf-8");
const noLog = (msg: string): void => { throw new Error(`说明没有超出上限，不该写日志：${msg}`); };
function logs(): { lines: string[]; log: (m: string) => void } {
  const lines: string[] = [];
  return { lines, log: (m) => { lines.push(m); } };
}
/** message 被截断时写进日志的那一行：where 是「scenario … 的 step … 」或「scope … 」，full 是脱敏之后的完整说明。 */
const truncatedLine = (where: string, bytes: number, full: string): string =>
  `worker: ${where}的说明长 ${bytes} 字节，超过 8192 字节的上限，上报的说明只保留开头部分；完整说明：${full}`;

// ---- 跨语言夹具 ----
test("两侧常量与夹具的 limits 相同", () => {
  // 说明的上限 8192 字节、设备字段的上限 255 字节，只写这一份：本侧的两个常量与夹具都与它相比（Nova 侧把它的常量与夹具相比）。一侧
  // 改了值而另一侧没跟上时，改这份字面量只能让其中一侧通过。本文件其余用例引用这两个常量，字面值在这里钉住
  const limits = { message_bytes: 8192, device_field_bytes: 255 };
  assert.deepStrictEqual({ message_bytes: MESSAGE_MAX_BYTES, device_field_bytes: DEVICE_FIELD_MAX_BYTES }, limits);
  assert.deepStrictEqual(FIXTURE.limits, limits);
});

test("boundText: 跨语言夹具逐条相等，结果不超上限、再脱敏一次不变", () => {
  assert.ok(FIXTURE.texts.length > 0);
  for (const c of FIXTURE.texts) {
    assert.equal(boundText(c.input, c.max), c.expected, `输入 ${JSON.stringify(c.input)}，上限 ${c.max}`);
    // 夹具写出的期望本身不超上限，出口对整行再脱敏一次也不变（不会把它加长）
    assert.ok(size(c.expected) <= c.max, JSON.stringify(c));
    assert.equal(redactSecrets(c.expected), c.expected, "出口对整行再脱敏一次不会把它加长");
  }
});

test("boundEvent: 跨语言夹具逐条相等，传入的事件不被改动", () => {
  assert.ok(FIXTURE.events.length > 0);
  for (const c of FIXTURE.events) {
    const before = structuredClone(c.input);
    assert.deepStrictEqual(boundEvent(c.input, noLog), c.expected, JSON.stringify(c.input));
    assert.deepStrictEqual(c.input, before, `传入的事件被改动：${JSON.stringify(before)}`);
  }
});

// ---- 按真实上限的边界 ----
test("message 恰好等于上限：原样保留、不写日志", () => {
  const msg = "x".repeat(MESSAGE_MAX_BYTES);
  assert.deepStrictEqual(boundEvent({ type: "step_done", message: msg }, noLog), { type: "step_done", message: msg });
});

test("message 超出一个字节：截到上限，完整文字写一行日志", () => {
  const msg = "x".repeat(MESSAGE_MAX_BYTES + 1);
  const { lines, log } = logs();
  const out = boundEvent({ type: "step_done", scenarioId: "f:3", stepIndex: 2, message: msg }, log);
  assert.deepStrictEqual({ out, lines }, {
    out: { type: "step_done", scenarioId: "f:3", stepIndex: 2, message: "x".repeat(8192) },
    lines: [truncatedLine("scenario f:3 的 step 2 ", 8193, msg)],
  });
});

test("多字节字符压在 8192 字节的边界上：整个字符舍去，不出半个字符", () => {
  for (const [tail, kept] of [["汉", MESSAGE_MAX_BYTES - 2], ["😀", MESSAGE_MAX_BYTES - 3], ["é", MESSAGE_MAX_BYTES - 1]] as const) {
    const msg = "x".repeat(kept) + tail + "尾";
    const { lines, log } = logs();
    const out = boundEvent({ type: "scope_done", scopeId: "s", message: msg }, log);
    // 三份说明都是 8196 字节：截断，日志写一行完整说明
    assert.deepStrictEqual({ out, lines },
      { out: { type: "scope_done", scopeId: "s", message: "x".repeat(kept) }, lines: [truncatedLine("scope s ", 8196, msg)] }, `末尾字符 ${tail}`);
  }
});

test("凭据跨过 8192 字节的边界：先脱敏再截断，口令片段不出 worker；日志里的完整文字同样已脱敏", () => {
  const secret = "https://admin:hunter2hunter2@h.example/login";
  const head = "x".repeat(MESSAGE_MAX_BYTES - 20);
  const { lines, log } = logs();
  const out = boundEvent({ type: "step_done", message: head + secret }, log).message as string;
  assert.ok(!out.includes("admin") && !out.includes("hunter2"), out.slice(-40));
  assert.equal(out, (head + redactSecrets(secret)).slice(0, MESSAGE_MAX_BYTES));
  assert.ok(!lines[0].includes("hunter2") && lines[0].includes(redactSecrets(secret)));
});

test("原文超出上限、脱敏之后恰好等于上限：按脱敏之后的长度判断，原样（已脱敏）发出、不写日志", () => {
  const secret = "https://admin:hunter2hunter2@h/";  // 脱敏之后短 17 字节
  const msg = "x".repeat(MESSAGE_MAX_BYTES - size(redactSecrets(secret))) + secret;
  assert.equal(size(msg), MESSAGE_MAX_BYTES + 17);
  // 发出的说明恰是 8192 字节：8178 个 x 加脱敏之后的 14 字节
  assert.deepStrictEqual(boundEvent({ type: "step_done", scenarioId: "f:1", stepIndex: 0, message: msg }, noLog),
    { type: "step_done", scenarioId: "f:1", stepIndex: 0, message: "x".repeat(8178) + "https://***@h/" });
});

test("原文恰好等于上限、脱敏之后超出：截断，日志写一行，行尾是脱敏之后的全文", () => {
  const tail = "?X-Amz-Signature=a";  // 脱敏之后长 2 字节
  const msg = "x".repeat(MESSAGE_MAX_BYTES - tail.length) + tail;
  assert.equal(size(msg), MESSAGE_MAX_BYTES);
  const { lines, log } = logs();
  const out = boundEvent({ type: "scope_done", scopeId: "s", message: msg }, log);
  // 发出的说明退到 `=` 之前，出口补回 `***` 时不超限；日志一行，行尾是脱敏之后的全文（8194 字节）
  assert.deepStrictEqual({ out, lines }, {
    out: { type: "scope_done", scopeId: "s", message: "x".repeat(8174) + "?X-Amz-Signature" },
    lines: [truncatedLine("scope s ", 8194, "x".repeat(8174) + "?X-Amz-Signature=***")],
  });
});

test("截断点正好落在 `X-Amz-Signature=` 之后：截断改为退到 `=` 之前，出口补回 `***` 之后不再超限", () => {
  const head = "x".repeat(MESSAGE_MAX_BYTES - "?X-Amz-Signature=".length);
  const out = boundText(`${head}?X-Amz-Signature=sig&a=1`, MESSAGE_MAX_BYTES);
  // 出口对整行的脱敏认不出不带 `=` 的参数、结果不变，仍是 8191 字节
  assert.deepStrictEqual({ out, redacted: redactSecrets(out) }, { out: `${head}?X-Amz-Signature`, redacted: `${head}?X-Amz-Signature` });
});

test("message 不是字符串：先转成字符串再截断", () => {
  const { lines, log } = logs();
  const out = boundEvent({ type: "step_done", message: { toString: () => "原因".repeat(2000) } }, log).message;
  assert.equal(out, "原因".repeat(1365), "再多一个字就是 8193 字节");
  assert.equal(size(out as string), 8190);
  assert.equal(lines.length, 1);
  assert.equal(boundEvent({ type: "scope_done", message: { a: 1 } }, noLog).message, "[object Object]");
});

function sessionOpened(): { type: string; scopeId: string; sessionId: string; name: string; origin: string; device: Record<string, string> } {
  return { type: "session_opened", scopeId: "s", sessionId: "arn", name: "n", origin: "created",
    device: { platform: "android", model: "机".repeat(100), osVersion: "1".repeat(256), unit: "u".repeat(300) } };
}

test("设备的型号与系统版本各截到 255 字节，unit 等别的字段不动", () => {
  const ev = sessionOpened();
  // 型号是 85 个汉字（255 字节），系统版本是 255 个字符；传入的事件不被改动
  assert.deepStrictEqual({ out: boundEvent(ev, noLog), ev }, {
    out: { type: "session_opened", scopeId: "s", sessionId: "arn", name: "n", origin: "created",
      device: { platform: "android", model: "机".repeat(85), osVersion: "1".repeat(255), unit: "u".repeat(300) } },
    ev: sessionOpened(),
  });
  const exact = { ...ev, device: { ...ev.device, model: "m".repeat(DEVICE_FIELD_MAX_BYTES) } };
  // 型号恰是 255 字节时原样保留
  assert.deepStrictEqual(boundEvent(exact, noLog), { type: "session_opened", scopeId: "s", sessionId: "arn", name: "n", origin: "created",
    device: { platform: "android", model: "m".repeat(255), osVersion: "1".repeat(255), unit: "u".repeat(300) } });
});

test("truncateUtf8: 退到字符起始字节；孤立的代理码元按 U+FFFD 计", () => {
  assert.deepEqual(truncateUtf8("ab汉", 4), { bytes: Buffer.from("ab"), truncated: true });
  assert.deepEqual(truncateUtf8("ab汉", 5), { bytes: Buffer.from("ab汉"), truncated: false });
  // 比字节：先解码再比时，写出的是 U+FFFD 的三个字节还是一个坏字节都显示成同一个 U+FFFD
  assert.deepStrictEqual(truncateUtf8("a\ud800", 4), { bytes: Buffer.from([0x61, 0xef, 0xbf, 0xbd]), truncated: false });
});

// ---- 事件出口：两种通道同一规则 ----
function longStepDone(): Record<string, unknown> {
  return { type: "step_done", scenarioId: "f:1", stepIndex: 0, status: "failed", errorType: "assertion_failed",
    votes: { yes: 0, total: 1 }, message: "断言未过：" + "长".repeat(4000) };
}

test("fd 态：发出的 message 不超上限、其余字段不变，完整文字写一行日志，传入的事件不变", async () => {
  const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "evbound-")), "events.jsonl");
  const fd = fs.openSync(file, "w+");
  const saved = process.env.EVENTS_FD;
  process.env.EVENTS_FD = String(fd);
  try {
    const { lines, log } = logs();
    const ev = longStepDone();
    await EventSink.fromEnv(log).emit(ev);
    // 事件文件恰是一行：说明截到 8190 字节（前缀 15 字节，之后每个汉字 3 字节，第 2726 个放不下），其余字段与传入的相同
    assert.deepStrictEqual(jsonLines(readText(file)), [{
      type: "step_done", scenarioId: "f:1", stepIndex: 0, status: "failed", errorType: "assertion_failed", votes: { yes: 0, total: 1 },
      message: "断言未过：" + "长".repeat(2725),
    }]);
    // 日志恰是一行完整说明（12015 字节，即前缀 15 字节加 4000 个汉字）；传入的事件不变
    assert.deepStrictEqual({ lines, ev }, {
      lines: ["worker: scenario f:1 的 step 0 的说明长 12015 字节，超过 8192 字节的上限，上报的说明只保留开头部分；"
        + `完整说明：断言未过：${"长".repeat(4000)}`],
      ev: longStepDone(),
    });
  } finally {
    if (saved === undefined) delete process.env.EVENTS_FD; else process.env.EVENTS_FD = saved;
  }
});

/** 假客户端收到的一次 send：命令的类名、入参（条目的事件体按 jsonValue 读：恰是一个 JSON 值、首尾没有空白、同一个对象里的键不重复；
 *  body 上别的属性照原样）与第二个参数。abortSignal 是 timeouts 记下的信号时记成 { timeoutMs }，否则照原样。 */
function sentPut(cmd: any, options: any, timeouts: Map<AbortSignal, number>): unknown {
  const signal = options?.abortSignal;
  const body = cmd.input.Item.body;
  return {
    command: cmd.constructor.name,
    input: { ...cmd.input, Item: { ...cmd.input.Item, body: { ...body, S: jsonValue(body.S) } } },
    options: { ...options, abortSignal: timeouts.has(signal) ? { timeoutMs: timeouts.get(signal) } : signal },
  };
}

test("DDB 态：PutItem 的 body 里 message 不超上限，scope_done 同样截断", async (t) => {
  const saved = { t: process.env.EVENTS_DDB_TABLE, r: process.env.RUN_ID, s: process.env.SCOPE_ID };
  process.env.EVENTS_DDB_TABLE = "ev";
  process.env.RUN_ID = "r";
  process.env.SCOPE_ID = "s";
  // 条目的 expires_at 是写入时刻加 7 天：固定时钟使它可以写成字面量
  t.mock.method(Date, "now", () => 1_767_225_600_250);
  // 单次 PutItem 的超时由 AbortSignal.timeout 给出：替换它，交回一个不会自行中止的信号并记下毫秒数，超时的取值因此进入整份比对
  const timeouts = new Map<AbortSignal, number>();
  t.mock.method(AbortSignal, "timeout", (ms: number) => {
    const signal = new AbortController().signal;
    timeouts.set(signal, ms);
    return signal;
  });
  try {
    const { lines, log } = logs();
    const sink = EventSink.fromEnv(log);
    const sent: unknown[] = [];
    (sink as any).client = { send: async (cmd: any, options: any) => { sent.push(sentPut(cmd, options, timeouts)); return {}; } };
    await sink.emit(longStepDone());
    await sink.emit({ type: "scope_done", scopeId: "s", status: "error", errorType: "engine_error", message: "y".repeat(9000) });
    // 两次 PutItem 与两行日志整份比对：说明各截到上限之内（step_done 截到 8190 字节，同 fd 态），单次超时 10 秒，日志各是一行完整说明
    const put = (seq: number, body: unknown): unknown => ({
      command: "PutItemCommand",
      input: { TableName: "ev", Item: { pk: { S: "r#s" }, seq: { N: String(seq) }, body: { S: body }, expires_at: { N: "1767830400" } } },
      options: { abortSignal: { timeoutMs: 10_000 } },
    });
    assert.deepStrictEqual({ sent, lines }, {
      sent: [
        put(1, { type: "step_done", scenarioId: "f:1", stepIndex: 0, status: "failed", errorType: "assertion_failed", votes: { yes: 0, total: 1 },
          message: "断言未过：" + "长".repeat(2725) }),
        put(2, { type: "scope_done", scopeId: "s", status: "error", errorType: "engine_error", message: "y".repeat(8192) }),
      ],
      lines: [
        "worker: scenario f:1 的 step 0 的说明长 12015 字节，超过 8192 字节的上限，上报的说明只保留开头部分；"
          + `完整说明：断言未过：${"长".repeat(4000)}`,
        `worker: scope s 的说明长 9000 字节，超过 8192 字节的上限，上报的说明只保留开头部分；完整说明：${"y".repeat(9000)}`,
      ],
    });
  } finally {
    for (const [k, v] of [["EVENTS_DDB_TABLE", saved.t], ["RUN_ID", saved.r], ["SCOPE_ID", saved.s]] as const) {
      if (v === undefined) delete process.env[k]; else process.env[k] = v;
    }
  }
});

test("出口对整行的脱敏在截断之后执行：截在 `=` 之后时它会补回 `***`，sink 写出的说明仍在上限之内", async () => {
  const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "evbound-")), "events.jsonl");
  const fd = fs.openSync(file, "w+");
  const saved = process.env.EVENTS_FD;
  process.env.EVENTS_FD = String(fd);
  try {
    const head = "x".repeat(MESSAGE_MAX_BYTES - "?X-Amz-Signature=".length);
    await EventSink.fromEnv(() => {}).emit({ type: "step_done", message: `${head}?X-Amz-Signature=sig` });
    // 写出的说明是 8191 字节，截在参数名之后、`=` 之前：脱敏规则认不出不带 `=` 的参数，也就不补 `***`
    assert.deepStrictEqual(jsonLines(readText(file)), [{ type: "step_done", message: `${head}?X-Amz-Signature` }]);
  } finally {
    if (saved === undefined) delete process.env.EVENTS_FD; else process.env.EVENTS_FD = saved;
  }
});

test("会话事件：设备型号超长的 session_opened 经事件出口发出时截到 255 字节", async () => {
  const { sessionEventSink } = await import("../device/device-session.mjs");
  const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "evbound-")), "events.jsonl");
  const fd = fs.openSync(file, "w+");
  const saved = process.env.EVENTS_FD;
  process.env.EVENTS_FD = String(fd);
  try {
    const out = EventSink.fromEnv(noLog);
    await sessionEventSink("s", (e) => out.emit(e)).opened({
      sessionId: "arn:aws:devicefarm:us-west-2:1:session:p/r/1", name: "gherkai:r:s:1:x", origin: "created",
      device: { platform: "ios", model: "iPhone ".repeat(60), osVersion: "18", unit: null },
    });
    assert.deepStrictEqual(jsonLines(readText(file)), [{
      type: "session_opened", scopeId: "s", sessionId: "arn:aws:devicefarm:us-west-2:1:session:p/r/1", name: "gherkai:r:s:1:x", origin: "created",
      device: { platform: "ios", model: "iPhone ".repeat(36) + "iPh", osVersion: "18", unit: null },
    }]);
  } finally {
    if (saved === undefined) delete process.env.EVENTS_FD; else process.env.EVENTS_FD = saved;
  }
});
