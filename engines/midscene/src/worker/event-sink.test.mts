// EventSink 单测（Midscene，ADR 0024「I/O 边缘可注入接口」）：subprocess 态写 EVENTS_FD fd + 回落 + 保序。
// 此前 emit 内联在 run-scope（模块级、无法打桩、只能真写 fd 1），无测试覆盖。运行：node --import tsx --test。
import { test, type TestContext } from "node:test";
import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { EventSink } from "../lib/event-sink.mjs";
import { jsonLines, jsonValue, readText } from "../../testing/worker-exit.mjs";

// 这些用例的说明都在上限之内，sink 不该写日志；写了即失败（截断与日志的用例在 event-bounds.test.mts）。
function unusedLog(msg: string): void {
  throw new Error(`意外的日志：${msg}`);
}

/** 发出的一次 PutItem 的输入，其中条目的事件体（body.S）按 jsonValue 读出：恰是一个 JSON 值、首尾没有空白、同一个对象里的键不重复，
 *  不合时抛出。其余照原样，比对因此仍是整份。 */
function readableItem(input: any): unknown {
  return { ...input, Item: { ...input.Item, body: { ...input.Item.body, S: jsonValue(input.Item.body.S) } } };
}

const SEVEN_DAYS_S = 7 * 24 * 60 * 60;
// 整份比对时换下 expires_at 的值：它是写入时刻加 7 天，写入时刻取自真实的时钟、不受控
const WRITTEN_PLUS_SEVEN_DAYS = "写入时刻加 7 天";

/** 条目的 expires_at 恰是 {N: 十进制整数}、落在执行前后两个时刻（秒）各加 7 天之间时换成 WRITTEN_PLUS_SEVEN_DAYS，其余照原样；
 *  不合时保持原值，整份比对因此失败并显出它。 */
function expiryInRange(item: any, before: number, after: number): unknown {
  const expiry = item?.Item?.expires_at;
  const inRange = expiry !== null && typeof expiry === "object" && Object.keys(expiry).join() === "N" && typeof expiry.N === "string"
    && /^\d+$/.test(expiry.N) && before + SEVEN_DAYS_S <= Number(expiry.N) && Number(expiry.N) <= after + SEVEN_DAYS_S;
  return inRange ? { ...item, Item: { ...item.Item, expires_at: WRITTEN_PLUS_SEVEN_DAYS } } : item;
}

/** 单次 PutItem 的超时由 AbortSignal.timeout 给出：在这条用例里替换它，交回一个不会自行中止的信号并记下毫秒数。sentCall 据此把
 *  send 收到的信号记成 { timeoutMs }，超时的取值因此进入整份比对。 */
function recordTimeouts(t: TestContext): Map<AbortSignal, number> {
  const timeouts = new Map<AbortSignal, number>();
  t.mock.method(AbortSignal, "timeout", (ms: number) => {
    const signal = new AbortController().signal;
    timeouts.set(signal, ms);
    return signal;
  });
  return timeouts;
}

/** 假客户端收到的一次 send 整份记下：命令的类名、入参与第二个参数（abortSignal 是 recordTimeouts 记下的信号时记成 { timeoutMs }，
 *  否则照原样）。 */
function sentCall(cmd: any, options: any, timeouts: Map<AbortSignal, number>): { command: string; input: any; options: unknown } {
  const signal = options?.abortSignal;
  return {
    command: cmd.constructor.name,
    input: cmd.input,
    options: { ...options, abortSignal: timeouts.has(signal) ? { timeoutMs: timeouts.get(signal) } : signal },
  };
}

// 造临时文件当 EVENTS_FD 目标，emit 后读回断言。返回 { fd, read() }。
function fdSink(): { sink: EventSink; read: () => string } {
  const f = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "evsink-")), "events.jsonl");
  const fd = fs.openSync(f, "w+");
  process.env.EVENTS_FD = String(fd);
  return { sink: EventSink.fromEnv(unusedLog), read: () => readText(f) };
}

test("emit writes JSON lines to injected EVENTS_FD, order preserved", async () => {
  const { sink, read } = fdSink();
  await sink.emit({ type: "scope_started", scopeId: "s:0" });
  await sink.emit({ type: "scope_done", scopeId: "s:0" });
  // 两行、顺序保持（同步 writeSync 保序）
  assert.deepStrictEqual(jsonLines(read()), [{ type: "scope_started", scopeId: "s:0" }, { type: "scope_done", scopeId: "s:0" }]);
  delete process.env.EVENTS_FD;
});

test("emit is one JSON object per line (JSON Lines)", async () => {
  const { sink, read } = fdSink();
  await sink.emit({ type: "step_done", votes: { yes: 2, total: 3 } });
  assert.deepStrictEqual(jsonLines(read()), [{ type: "step_done", votes: { yes: 2, total: 3 } }]);
  delete process.env.EVENTS_FD;
});

test("emit 写出的整行里隧道凭据已脱敏（ADR 0035 决策 5），仍是一条合法 JSON", async () => {
  // 确定性 step 的失败消息带 page.url()：userinfo 段换成 ***，凭据不出 worker。
  const { sink, read } = fdSink();
  await sink.emit({ type: "step_done", status: "failed", message: "页面停在 https://u1:p1@h.example/ 未跳转" });
  assert.strictEqual(read(), '{"type":"step_done","status":"failed","message":"页面停在 https://***@h.example/ 未跳转"}\n');
  delete process.env.EVENTS_FD;
});

test("fromEnv 回落 fd 1 (stdout) when no EVENTS_FD; emit 不抛", async () => {
  // 无 EVENTS_FD（手动直接运行）→ 回落到 fd 1（stdout）。不做 fd 重定向（会污染 node:test 输出、脆弱）——
  // 断言回落目标**确实是 fd 1**（读内部 fd）——否则改成 fd 2 也照绿（review：回落测试须验目标 fd）。
  // 不真写 stdout（会污染 node:test 输出），只验内部 fd 值 + emit 不抛。
  delete process.env.EVENTS_FD;
  const sink = EventSink.fromEnv(unusedLog);
  assert.equal((sink as any).fd, 1, "无 EVENTS_FD → 回落 fd 1（stdout）");
  await assert.doesNotReject(async () => { await sink.emit({ type: "scope_started" }); });
});

test("非法 EVENTS_FD → 回落 fd 1（ADR 0024「无 / 非法 → 回落 stdout」，对称 Nova 的 except OSError/ValueError）", async () => {
  // 只判「有没有 EVENTS_FD」不够：非法值下第一条 emit（scope_started）直接抛 → 整个 scope 零事件的
  // engine_error。逐个覆盖非法形态：非数字（writeSync 收 NaN → ERR_OUT_OF_RANGE）、小数、负数、空白串
  // （Number 会给 0，即 stdin）、以及号合法但没开着的 fd（writeSync → EBADF）——后者用大号 9999：
  // 刚 closeSync 的号在同进程可被 Node 内部异步 fs 复用（偶发假红），9999 不会被占、fstat 恒 EBADF。
  for (const bad of ["abc", "3.7", "-1", " ", "9999"]) {
    process.env.EVENTS_FD = bad;
    const sink = EventSink.fromEnv(unusedLog);
    assert.equal((sink as any).fd, 1, `EVENTS_FD=${JSON.stringify(bad)} → 回落 fd 1（stdout）`);
    await assert.doesNotReject(async () => { await sink.emit({ type: "scope_started" }); }, `EVENTS_FD=${bad} 的 emit 不该抛`);
  }
  delete process.env.EVENTS_FD;
});

test("DDB 态：注入 EVENTS_DDB_TABLE 后，每次 emit 执行一次 PutItem（PK 为 run_id#scope_id、SK 为自增 seq、带 body）", async (t) => {
  // DDB 态（Fargate 化，ADR 0024）：mock DynamoDBClient send（塞 client、不连真 AWS——对称 artifact-upload.test 惯例）。
  const saved = { t: process.env.EVENTS_DDB_TABLE, r: process.env.RUN_ID, s: process.env.SCOPE_ID };
  process.env.EVENTS_DDB_TABLE = "ev";
  process.env.RUN_ID = "run-1";
  process.env.SCOPE_ID = "browse";
  const timeouts = recordTimeouts(t);
  try {
    const sink = EventSink.fromEnv(unusedLog);
    const sent: ReturnType<typeof sentCall>[] = [];
    (sink as any).client = { send: async (cmd: any, options: any) => { sent.push(sentCall(cmd, options, timeouts)); return {}; } };  // 绕惰性建
    const before = Math.floor(Date.now() / 1000);
    await sink.emit({ type: "scope_started", scopeId: "browse" });
    await sink.emit({ type: "scope_done", scopeId: "browse" });
    const after = Math.floor(Date.now() / 1000);
    // 两条、PK 为 run_id#scope_id、SK 依次为 1 与 2、body 是事件的 JSON 行（DDB attribute 形态 {S}/{N}），expires_at 是写入时刻加
    // 7 天的整秒（DDB TTL，ADR 0033），单次超时 10 秒：两次 send 整份比对，expires_at 按执行前后的时刻比范围
    assert.deepStrictEqual(sent.map((c) => ({ ...c, input: expiryInRange(readableItem(c.input), before, after) })), [
      { command: "PutItemCommand", options: { abortSignal: { timeoutMs: 10_000 } },
        input: { TableName: "ev", Item: { pk: { S: "run-1#browse" }, seq: { N: "1" }, body: { S: { type: "scope_started", scopeId: "browse" } },
          expires_at: WRITTEN_PLUS_SEVEN_DAYS } } },
      { command: "PutItemCommand", options: { abortSignal: { timeoutMs: 10_000 } },
        input: { TableName: "ev", Item: { pk: { S: "run-1#browse" }, seq: { N: "2" }, body: { S: { type: "scope_done", scopeId: "browse" } },
          expires_at: WRITTEN_PLUS_SEVEN_DAYS } } },
    ]);
  } finally {
    for (const [k, v] of [["EVENTS_DDB_TABLE", saved.t], ["RUN_ID", saved.r], ["SCOPE_ID", saved.s]] as const) {
      if (v === undefined) delete process.env[k]; else process.env[k] = v;
    }
  }
});

test("DDB 态写给 events 表的条目整份：发出的 PutItem 请求依次记下，每一次的表名与条目的全部属性与逐项写出的字面量相等（ADR 0037 决策 7「机械护栏（暂不做）」的前提；条目形态见 ADR 0024「DynamoDB 作 events-out 传输」节「条目形态」条），body 是事件的 JSON 行，expires_at 是写入时刻加 7 天的整秒；写入时刻取自替换掉的时钟", async (t) => {
  const saved = { t: process.env.EVENTS_DDB_TABLE, r: process.env.RUN_ID, s: process.env.SCOPE_ID };
  process.env.EVENTS_DDB_TABLE = "ev";
  process.env.RUN_ID = "run-1";
  process.env.SCOPE_ID = "browse";
  t.mock.method(Date, "now", () => 1_767_225_600_250);
  const timeouts = recordTimeouts(t);
  const stepDone = { type: "step_done", scenarioId: "s:0", stepIndex: 0, status: "failed", votes: { yes: 1, total: 3 },
    errorType: "assertion_failed", message: "断言未过" };
  try {
    const sink = EventSink.fromEnv(unusedLog);
    const sent: ReturnType<typeof sentCall>[] = [];
    (sink as any).client = { send: async (cmd: any, options: any) => { sent.push(sentCall(cmd, options, timeouts)); return {}; } };
    await sink.emit({ type: "scope_started", scopeId: "browse" });
    await sink.emit(stepDone);
    assert.deepStrictEqual(sent.map((c) => ({ ...c, input: readableItem(c.input) })), [
      { command: "PutItemCommand", options: { abortSignal: { timeoutMs: 10_000 } },
        input: { TableName: "ev", Item: { pk: { S: "run-1#browse" }, seq: { N: "1" }, body: { S: { type: "scope_started", scopeId: "browse" } },
          expires_at: { N: "1767830400" } } } },
      { command: "PutItemCommand", options: { abortSignal: { timeoutMs: 10_000 } },
        input: { TableName: "ev", Item: { pk: { S: "run-1#browse" }, seq: { N: "2" }, body: { S: stepDone }, expires_at: { N: "1767830400" } } } },
    ]);
  } finally {
    for (const [k, v] of [["EVENTS_DDB_TABLE", saved.t], ["RUN_ID", saved.r], ["SCOPE_ID", saved.s]] as const) {
      if (v === undefined) delete process.env[k]; else process.env[k] = v;
    }
  }
});

test("空串 EVENTS_DDB_TABLE 当作未注入（|| undefined）→ 走 fd 态（回落 fd 1）", () => {
  const saved = process.env.EVENTS_DDB_TABLE;
  process.env.EVENTS_DDB_TABLE = "";
  delete process.env.EVENTS_FD;
  try {
    assert.equal((EventSink.fromEnv(unusedLog) as any).fd, 1, "空串 → 未注入 → fd 态回落 fd 1");
  } finally {
    if (saved === undefined) delete process.env.EVENTS_DDB_TABLE; else process.env.EVENTS_DDB_TABLE = saved;
  }
});

test("DDB 态缺 RUN_ID/SCOPE_ID → 装配错误 fail-loud（否则事件写进 undefined#undefined 假 PK）", () => {
  const saved = { t: process.env.EVENTS_DDB_TABLE, r: process.env.RUN_ID, s: process.env.SCOPE_ID };
  try {
    process.env.EVENTS_DDB_TABLE = "t";
    delete process.env.RUN_ID;
    process.env.SCOPE_ID = "s1";
    assert.throws(() => EventSink.fromEnv(unusedLog), /RUN_ID\/SCOPE_ID/);
    process.env.RUN_ID = "r1";
    delete process.env.SCOPE_ID;
    assert.throws(() => EventSink.fromEnv(unusedLog), /RUN_ID\/SCOPE_ID/);
  } finally {
    for (const [k, v] of [["EVENTS_DDB_TABLE", saved.t], ["RUN_ID", saved.r], ["SCOPE_ID", saved.s]] as const) {
      if (v === undefined) delete process.env[k]; else process.env[k] = v;
    }
  }
});
