// 终结块的单测（ADR 0051 决策 3、4、5、7）。运行：npm test（只执行本文件的命令见 DEVELOPMENT.md「测试」节）。
//
// Device Farm 换成假的 API（不连 AWS），时钟与计时器换成虚拟时钟，会话经会话块的公开调用（create、retire）登记，不手工改登记：
// 两种释放模式的次序（正常路径的 deleteSession 先于终结核对与释放、中断路径不调它）、终结四阶段各自的截止线（含 API 不响应中止
// 时的阶段兜底，以及事件写出变慢时 attempted 事件不推迟 Stop）、Stop 规则（先 Get；不是 STOPPING / COMPLETED 一律发一次 Stop；
// Stop 报错补查 Get；确认只认这两个状态）、每个会话恰一条 session_opened 与 session_closed（在途 Create 与按名找回交叠时也是）、
// 待核尝试只发一对 attempted、按名核对扫到分页结束（获取期与终结核对都是，同名的每个 ARN 各恰一条 session_closed；终结核对不越过
// 截止线）、按名找回之后原 Create 晚到的失败或没带 ARN 的返回不再记为待核、终结核对结束之后晚到的失败也不再记、
// 终结核对结束之后原 Create 才带已按名找回的 ARN 返回时不发第二条 session_opened、日志不要人手动停止、
// 获取期按名找回的会话已由获取侧按 Stop 规则处理过（确认的不再查、没确认的再按规则处理）、获取期按名核对的 session_opened 写出
// 期间进入终结即不再列举下一页、等到 RUNNING 期间读到 STOPPING / COMPLETED 时获取侧即记确认（释放阶段零次 Get 与 Stop；终结接手
// 之后才返回的那次查询不记）、换台或获取侧的 Get 在途时进入终结（获取侧不再发 Stop、由释放阶段发唯一一条）、换台侧的 Stop 在途时
// 进入终结（已发出的不撤回，释放阶段照常先 Get 再决定：读到 STOPPING 不再发 Stop，仍为 RUNNING 再发一次）、会话事件写失败时照常
// 释放并在结果里另给出 sessionEventLost（releaseFailed 只记释放本身）、observedS 的起止点与缺失记 null、只进入一次。
// 进入终结时撤销执行令牌与中止当前 act 由设备侧接缝负责（device/surface.test.mts 覆盖），这里不重复。
import { test } from "node:test";
import assert from "node:assert/strict";
import type { RemoteAccessSession } from "@aws-sdk/client-device-farm";
import { createDeviceFarmSessions, type DeviceFarmApi, type Timers } from "./session.mjs";
import { createDeviceFinalizer } from "./finalize.mjs";
import { encode } from "./session-name.mjs";
import { sessionEventSink } from "./device-session.mjs";
import {
  DELETE_SESSION_TIMEOUT_MS, FINALIZE_AWAIT_CREATE_MS, FINALIZE_GET_TIMEOUT_MS, FINALIZE_RECONCILE_MS, FINALIZE_RELEASE_MS,
  STOP_CALL_TIMEOUT_MS,
} from "./limits.mjs";
import type { AcquireBudget, DevicePartsEnv, FinalizeHooks } from "./surface.mjs";
import type { Job } from "../lib/job-source.mjs";
import { errorShape, plainError, rejected } from "../../testing/worker-exit.mjs";

// ---- 虚拟时钟（与 session.test.mts 相同的写法）----

async function settle(): Promise<void> {
  for (let i = 0; i < 20; i++) await new Promise((r) => setImmediate(r));
}

function timeoutReason(): Error {
  return new DOMException("The operation was aborted due to timeout", "TimeoutError");
}

class FakeClock {
  t = 1_000_000;
  private queue: { at: number; seq: number; fire: () => void; dead: boolean }[] = [];
  private seq = 0;
  readonly now = (): number => this.t;

  private schedule(ms: number, fire: () => void) {
    const entry = { at: this.t + Math.max(0, ms), seq: this.seq++, fire, dead: false };
    this.queue.push(entry);
    return entry;
  }

  readonly timers: Timers = {
    sleep: (ms, signal) => new Promise<void>((resolve, reject) => {
      if (signal?.aborted) { reject(signal.reason); return; }
      const onAbort = (): void => { entry.dead = true; reject(signal!.reason); };
      const entry = this.schedule(ms, () => { signal?.removeEventListener("abort", onAbort); resolve(); });
      signal?.addEventListener("abort", onAbort, { once: true });
    }),
    timeout: (ms) => {
      const c = new AbortController();
      this.schedule(ms, () => c.abort(timeoutReason()));
      return c.signal;
    },
  };

  private fireNext(limit: number): boolean {
    const live = this.queue.filter((e) => !e.dead && e.at <= limit).sort((a, b) => a.at - b.at || a.seq - b.seq);
    const next = live[0];
    if (!next) return false;
    next.dead = true;
    this.t = Math.max(this.t, next.at);
    next.fire();
    return true;
  }

  async run<T>(p: Promise<T>, limitMs = 3_600_000): Promise<T> {
    let done = false;
    p.then(() => { done = true; }, () => { done = true; });
    const end = this.t + limitMs;
    for (;;) {
      await settle();
      if (done) return p;
      if (!this.fireNext(end)) break;
    }
    await settle();
    if (done) return p;
    throw new Error(`虚拟时间推进到 ${this.t} 仍未落定`);
  }

  /** 推进 ms 的虚拟时间。 */
  advance(ms: number): Promise<void> {
    return this.run(this.timers.sleep(ms));
  }
}

// ---- 假的 Device Farm ----

interface Call { op: string; at: number; arg: unknown }

function sdkError(name: string, status: number, message = name): Error {
  return Object.assign(new Error(message), { name, $metadata: { httpStatusCode: status } });
}

function connectionReset(): Error {
  return Object.assign(new Error("socket hang up"), { name: "Error", code: "ECONNRESET" });
}

function hang<T>(signal: AbortSignal): Promise<T> {
  return new Promise<T>((_resolve, reject) => {
    if (signal.aborted) { reject(signal.reason); return; }
    signal.addEventListener("abort", () => reject(signal.reason), { once: true });
  });
}

/** 不响应中止、永不落定（模拟忽略中止信号的调用，用来核对阶段兜底的截止线）。 */
function never<T>(): Promise<T> {
  return new Promise<T>(() => {});
}

type Handler<A, R> = (arg: A, signal: AbortSignal) => Promise<R>;

class FakeFarm {
  calls: Call[] = [];
  createImpl: Handler<{ name: string }, RemoteAccessSession | undefined>;
  getImpl: Handler<string, RemoteAccessSession | undefined> = async () => ({ status: "RUNNING" });
  stopImpl: Handler<string, RemoteAccessSession | undefined> = async (arn) => ({ arn, status: "STOPPING" });
  listSessionsImpl: Handler<string | undefined, { remoteAccessSessions?: RemoteAccessSession[]; nextToken?: string }> =
    async () => ({ remoteAccessSessions: [] });
  private createSeq = 0;

  constructor(private readonly clock: FakeClock) {
    this.createImpl = async (input) => {
      this.createSeq += 1;
      return { arn: `arn:session:${this.createSeq}`, name: input.name, status: "PENDING" };
    };
  }

  ops(op: string): Call[] {
    return this.calls.filter((c) => c.op === op);
  }

  readonly api: DeviceFarmApi = {
    listDevices: async () => ({ devices: [] }),
    createRemoteAccessSession: (input, signal) => { this.calls.push({ op: "create", at: this.clock.t, arg: input.name }); return this.createImpl(input, signal); },
    getRemoteAccessSession: (arn, signal) => { this.calls.push({ op: "get", at: this.clock.t, arg: arn }); return this.getImpl(arn, signal); },
    stopRemoteAccessSession: (arn, signal) => { this.calls.push({ op: "stop", at: this.clock.t, arg: arn }); return this.stopImpl(arn, signal); },
    listRemoteAccessSessions: (_project, nextToken, signal) => {
      this.calls.push({ op: "listSessions", at: this.clock.t, arg: nextToken });
      return this.listSessionsImpl(nextToken, signal);
    },
  };
}

// ---- 环境 ----

const RUN_ID = "20261030T120000Z-a1b2c3";
const SCOPE_ID = "features/shop.feature::Checkout";
const DEVICE_ARN = "arn:aws:devicefarm:us-west-2::device:FIXED";
const CHOICE = { deviceArn: DEVICE_ARN, model: "Pixel 8", osVersion: "14" };

function makeJob(): Omit<Job, "scenarios"> {
  return {
    schemaVersion: 2,
    scope: { id: SCOPE_ID, name: "Checkout" },
    engine: "midscene",
    assertionVotes: 1,
    timeoutS: 1500,
    target: { device: "android", uiKind: "web" },
    deviceRequest: {
      provider: "aws-device-farm", deviceArn: DEVICE_ARN, billingMethod: "METERED",
      projectArn: "arn:aws:devicefarm:us-west-2:123456789012:project:p", acquireTimeoutS: 600,
    },
  };
}

type Emitted = Record<string, unknown> & { at: number };

/** emitDelayMs 给出每条会话事件写出所需的虚拟时间（模拟写入变慢的事件出口），缺省为即时；at 记的是写完的时刻。
 *  emitFails 对其返回真的事件在写出时抛出（模拟事件库写入失败）：不进 emitted，记进 failed。 */
function setup(opts: {
  emitDelayMs?: (e: Record<string, unknown>) => number;
  emitFails?: (e: Record<string, unknown>) => boolean;
} = {}) {
  const clock = new FakeClock();
  const farm = new FakeFarm(clock);
  const emitted: Emitted[] = [];
  const failed: Record<string, unknown>[] = [];
  const logs: string[] = [];
  let onEmit: ((e: Emitted) => void) | null = null;
  const env: DevicePartsEnv = {
    job: makeJob(),
    log: (line) => logs.push(line),
    events: sessionEventSink(SCOPE_ID, async (e) => {
      const delay = opts.emitDelayMs?.(e) ?? 0;
      if (delay > 0) await clock.timers.sleep(delay);
      if (opts.emitFails?.(e)) {
        failed.push(e);
        throw connectionReset();
      }
      const rec = { ...e, at: clock.t };
      emitted.push(rec);
      onEmit?.(rec);
    }),
    processEnv: {},
    now: clock.now,
  };
  const sessions = createDeviceFarmSessions(env, { api: farm.api, timers: clock.timers, runId: RUN_ID });
  const finalizer = createDeviceFinalizer(sessions);
  const budget = (): AcquireBudget & { abort(): void } => {
    const c = new AbortController();
    return { signal: c.signal, remainingMs: () => 600_000, abort: () => c.abort(new Error("finalizing")) };
  };
  return {
    clock, farm, emitted, failed, logs, sessions, finalizer, budget,
    watch(fn: (e: Emitted) => void) { onEmit = fn; },
    /** 经会话块建一个会话（Create 成功），返回它的 ARN 与会话名。 */
    async open(): Promise<{ arn: string; name: string }> {
      const got = await clock.run(sessions.create(CHOICE, budget()));
      assert.ok(got.ok);
      return { arn: got.value.arn, name: got.value.name };
    },
    /** 制造一个待核尝试：Create 连接中断，随后在重试等待中预算中止。返回这次尝试的会话名。 */
    async pendingAttempt(): Promise<string> {
      const saved = farm.createImpl;
      farm.createImpl = async () => { throw connectionReset(); };
      const b = budget();
      const p = sessions.create(CHOICE, b);
      await settle();
      b.abort();
      // 获取以预算的中止原因结束（重试等待被中止）
      assert.deepStrictEqual(await rejected(clock.run(p)), plainError(FINALIZING));
      farm.createImpl = saved;
      const name = farm.ops("create").at(-1)!.arg as string;
      assert.ok(sessions.registry.pending.has(name));
      return name;
    },
  };
}

const NO_HOOKS: FinalizeHooks = { deleteAppiumSession: null };

// ---- 期望里的字面量 ----

const T0 = 1_000_000;  // 虚拟时钟的起点（FakeClock.t 的初值）
const S1 = "arn:session:1";  // 假 Device Farm 的 Create 依次交回 arn:session:1、arn:session:2……
const S2 = "arn:session:2";
/** 会话名：gherkai:<run_id>:<scope 哈希>:<尝试序号>:<scope_id 编码>，按本文件的 RUN_ID 与 SCOPE_ID 写出。 */
const nameOf = (attempt: number): string =>
  `gherkai:20261030T120000Z-a1b2c3:9ebc89216c61a5ae:${attempt}:features%2Fshop.feature%3A%3ACheckout`;
const createCall = (at: number, attempt: number): Call => ({ op: "create", at, arg: nameOf(attempt) });
const getCall = (at: number, arn: string): Call => ({ op: "get", at, arg: arn });
const stopCall = (at: number, arn: string): Call => ({ op: "stop", at, arg: arn });
const listCall = (at: number, nextToken?: string): Call => ({ op: "listSessions", at, arg: nextToken });
/** CHOICE 的设备描述（假 Create 的返回不带设备单元）；按名找回、列举结果里不带设备描述的会话只有平台。 */
const PIXEL = { platform: "android", model: "Pixel 8", osVersion: "14", unit: null };
const NO_DEVICE = { platform: "android", model: null, osVersion: null, unit: null };
// 会话事件的线上形状（不含写完的时刻）；写出的事件经 writtenAt(时刻, 事件) 加上 at，写失败的事件（setup 的 failed）不带 at
const sessionOpened = (sessionId: string, attempt: number, origin: "created" | "discovered", device: object = PIXEL) =>
  ({ type: "session_opened", scopeId: SCOPE_ID, sessionId, name: nameOf(attempt), origin, device });
const attemptedOpened = (attempt: number) =>
  ({ type: "session_opened", scopeId: SCOPE_ID, sessionId: null, name: nameOf(attempt), origin: "attempted" });
const sessionClosed = (sessionId: string, attempt: number, release: "confirmed" | "unconfirmed", observedS: number | null) =>
  ({ type: "session_closed", scopeId: SCOPE_ID, sessionId, name: nameOf(attempt), release, observedS });
const attemptedClosed = (attempt: number) =>
  ({ type: "session_closed", scopeId: SCOPE_ID, sessionId: null, name: nameOf(attempt), release: "unconfirmed", observedS: null });
const writtenAt = (at: number, event: object) => ({ ...event, at });
const RELEASED = { releaseFailed: false, sessionEventLost: false };
const RELEASE_FAILED = { releaseFailed: true, sessionEventLost: false };
const LOST_BEFORE_START_MESSAGE = "远程访问会话在准备设备时已结束，本 scope 的 step 都没有执行；请确认是否有人手动停止了会话，然后重新运行";
const logUnknown = (attempt: number): string =>
  `worker: 建立远程访问会话的请求没有得到完整的回应（会话名 ${nameOf(attempt)}），会话是否已建立未知，之后按会话名核对：Error: socket hang up`;
const logTimedOut = (attempt: number): string =>
  `worker: 建立远程访问会话的请求在等待时间内没有返回（会话名 ${nameOf(attempt)}），会话是否已建立未知，之后按会话名核对`;
const logUnverified = (attempt: number): string =>
  `worker: 建会话请求（会话名 ${nameOf(attempt)}）的结果没能核实，可能留下了仍在计费的远程访问会话，请在设备控制台按这个会话名核对并手动停止`;
const logFound = (arn: string): string =>
  `worker: 按会话名找到了一个结果未知的建会话请求所建立的远程访问会话 ${arn}，这个会话不会用于执行，随即停止它`;
const logStopFailed = (arn: string, cause: string): string => `worker: 停止远程访问会话 ${arn} 时出错，补查一次状态：${cause}`;
const logUnconfirmed = (attempt: number, arn: string): string =>
  `worker: 远程访问会话 ${nameOf(attempt)}（${arn}）未能确认停止，可能仍在计费，请在设备控制台核对并手动停止`;
const logEventLost = (type: string, attempt: number): string =>
  `worker: 会话事件 ${type} 未能发出（退出码将为 1），需要时请在设备控制台按会话名 ${nameOf(attempt)} 核对：Error: socket hang up`;
const logReconcileFailed = (cause: string): string => `worker: 按会话名核对结果未知的建会话请求时出错，这次核对没有完成：${cause}`;
const logEndedBeforeReady = (arn: string, status: string): string => `worker: 远程访问会话 ${arn} 在就绪之前就结束了（状态 ${status}）`;
// 虚拟时钟的单次超时到点时中止原因的文字（timeoutReason）
const TIMED_OUT = "TimeoutError: The operation was aborted due to timeout";

// setup 的获取预算在进入终结时中止的原因；终结开始之后获取侧再发调用时被拒的说明
const FINALIZING = "finalizing";
const ACQUIRE_STOPPED = "获取设备已停止：正在释放远程访问会话";

// ---- 两条路径的次序 ----

test("正常路径：destroy、上传之后，deleteSession 先于终结核对与释放，session_closed 发完才返回，调用方随后发 scope_done、排空", async () => {
  const h = setup();
  await h.pendingAttempt();
  await h.open();
  const order: string[] = [];
  h.farm.getImpl = async (arn) => { order.push(`get:${arn}`); return { status: "RUNNING" }; };
  h.farm.stopImpl = async (arn) => { order.push(`stop:${arn}`); return { arn, status: "STOPPING" }; };
  h.farm.listSessionsImpl = async () => { order.push("listSessions"); return { remoteAccessSessions: [] }; };
  h.watch((e) => order.push(`${e.type}:${String(e.origin ?? e.release)}`));
  order.push("destroy", "upload");                                   // 调用方：Midscene 侧收尾与有界上传
  const out = await h.clock.run(h.finalizer.finalize("normal", { deleteAppiumSession: async () => { order.push("deleteSession"); } }));
  order.push("scope_done", "drain");                                  // 调用方：释放之后才发 scope_done、再排空
  // 释放阶段先发出 Get，attempted 一对随后与释放并行写出，真实会话的 session_closed 排在两者之后。attempted 一对与 Stop 的交错
  // 次序在设计上不作约定；这个用例的输入（虚拟时钟、即时返回的假 Device Farm 与事件出口）把它固定为下面这一种
  assert.deepStrictEqual(order, [
    "destroy", "upload",
    `get:${S1}`, "deleteSession",
    "listSessions", `get:${S1}`,
    "session_opened:attempted", `stop:${S1}`, "session_closed:unconfirmed",
    "session_closed:confirmed",
    "scope_done", "drain",
  ]);
  assert.deepStrictEqual(out, RELEASE_FAILED);                        // 有一个 attempted 的尝试
  assert.deepStrictEqual(h.emitted, [
    writtenAt(T0, sessionOpened(S1, 2, "created")), writtenAt(T0, attemptedOpened(1)), writtenAt(T0, attemptedClosed(1)),
    writtenAt(T0, sessionClosed(S1, 2, "confirmed", 0)),
  ]);
  assert.deepStrictEqual(h.logs, [logUnknown(1), logUnverified(1)]);
});

test("正常路径：远程访问会话已是 STOPPING / COMPLETED 时不调 deleteSession、不发 Stop，直接确认", async () => {
  for (const status of ["STOPPING", "COMPLETED"] as const) {
    const h = setup();
    await h.open();
    h.farm.getImpl = async () => ({ status });
    let deleted = 0;
    const out = await h.clock.run(h.finalizer.finalize("normal", { deleteAppiumSession: async () => { deleted++; } }));
    assert.equal(deleted, 0, status);
    assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), getCall(T0, S1)], status);
    assert.deepStrictEqual(out, RELEASED, status);
    assert.deepStrictEqual(h.emitted, [writtenAt(T0, sessionOpened(S1, 1, "created")), writtenAt(T0, sessionClosed(S1, 1, "confirmed", 0))], status);
    assert.deepStrictEqual(h.logs, [], status);
  }
});

test("正常路径：查状态失败时照常 deleteSession（状态未知不跳过），之后照常释放", async () => {
  const h = setup();
  await h.open();
  let gets = 0;
  h.farm.getImpl = async () => { gets++; if (gets === 1) throw sdkError("InternalServiceException", 500); return { status: "RUNNING" }; };
  let deleted = 0;
  const out = await h.clock.run(h.finalizer.finalize("normal", { deleteAppiumSession: async () => { deleted++; } }));
  assert.equal(deleted, 1);
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), getCall(T0, S1), getCall(T0, S1), stopCall(T0, S1)]);
  assert.deepStrictEqual(out, RELEASED);
  assert.deepStrictEqual(h.logs, []);
});

test("正常路径：deleteSession 不返回时至多等 5 秒，不阻塞 Stop", async () => {
  const h = setup();
  await h.open();
  const out = await h.clock.run(h.finalizer.finalize("normal", { deleteAppiumSession: () => never() }));
  assert.deepStrictEqual(out, RELEASED);
  assert.equal(DELETE_SESSION_TIMEOUT_MS, 5_000);
  // deleteSession 等满 5 秒之后照常释放
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), getCall(T0, S1), getCall(T0 + 5_000, S1), stopCall(T0 + 5_000, S1)]);
  // 到时只记一行
  assert.deepStrictEqual(h.logs, ["worker: 结束 Appium 会话在 5 秒内没有完成，继续释放远程访问会话"]);
});

test("正常路径：查状态不响应中止时至多等 5 秒，照常 deleteSession 并释放", async () => {
  const h = setup();
  await h.open();
  let gets = 0;
  h.farm.getImpl = async () => { gets++; return gets === 1 ? never() : { status: "RUNNING" }; };
  const deletedAt: number[] = [];
  const out = await h.clock.run(h.finalizer.finalize("normal", { deleteAppiumSession: async () => { deletedAt.push(h.clock.t); } }));
  assert.deepStrictEqual(deletedAt, [T0 + 5_000]);
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), getCall(T0, S1), getCall(T0 + 5_000, S1), stopCall(T0 + 5_000, S1)]);
  assert.deepStrictEqual(h.emitted, [writtenAt(T0, sessionOpened(S1, 1, "created")), writtenAt(T0 + 5_000, sessionClosed(S1, 1, "confirmed", 5))]);
  assert.deepStrictEqual(out, RELEASED);
  assert.deepStrictEqual(h.logs, []);
});

test("中断路径：不调 deleteSession（即使给了钩子），也不为它查状态", async () => {
  const h = setup();
  await h.open();
  let deleted = 0;
  const out = await h.clock.run(h.finalizer.finalize("interrupt", { deleteAppiumSession: async () => { deleted++; } }));
  assert.equal(deleted, 0);
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), getCall(T0, S1), stopCall(T0, S1)]);  // 只有释放阶段的那一次 Get
  assert.deepStrictEqual(out, RELEASED);
  assert.deepStrictEqual(h.logs, []);
});

// ---- Stop 规则（ADR 0051 决策 5）----

test("Stop 规则：先 Get；排队、准备与 RUNNING 等一切不是 STOPPING / COMPLETED 的状态都发一次 Stop，这两个状态不发", async () => {
  const cases: Array<[NonNullable<RemoteAccessSession["status"]>, number]> = [
    ["PENDING", 1], ["PENDING_CONCURRENCY", 1], ["PENDING_DEVICE", 1], ["PROCESSING", 1], ["SCHEDULING", 1],
    ["PREPARING", 1], ["RUNNING", 1], ["STOPPING", 0], ["COMPLETED", 0],
  ];
  for (const [status, stops] of cases) {
    const h = setup();
    await h.open();
    h.farm.getImpl = async () => ({ status });
    const out = await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS));
    assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), getCall(T0, S1), ...Array(stops).fill(stopCall(T0, S1))], status);
    assert.deepStrictEqual(out, RELEASED, status);
    assert.deepStrictEqual(h.emitted, [writtenAt(T0, sessionOpened(S1, 1, "created")), writtenAt(T0, sessionClosed(S1, 1, "confirmed", 0))], status);
    assert.deepStrictEqual(h.logs, [], status);
  }
});

test("Stop 规则：Get 失败时照常发 Stop，Stop 返回体为 STOPPING 即确认", async () => {
  const h = setup();
  await h.open();
  h.farm.getImpl = async () => { throw sdkError("InternalServiceException", 500); };
  const out = await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS));
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), getCall(T0, S1), stopCall(T0, S1)]);
  assert.deepStrictEqual(out, RELEASED);
  assert.deepStrictEqual(h.logs, []);
});

test("Stop 规则：Stop 报错补查一次 Get，读到 COMPLETED 即确认，不再发 Stop", async () => {
  const h = setup();
  await h.open();
  const statuses: RemoteAccessSession["status"][] = ["RUNNING", "COMPLETED"];
  h.farm.getImpl = async () => ({ status: statuses.shift() });
  h.farm.stopImpl = async () => { throw sdkError("ArgumentException", 400, "Invalid parameter RemoteAccessSession"); };
  const out = await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS));
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), getCall(T0, S1), stopCall(T0, S1), getCall(T0, S1)]);
  assert.deepStrictEqual(out, RELEASED);
  assert.deepStrictEqual(h.emitted, [writtenAt(T0, sessionOpened(S1, 1, "created")), writtenAt(T0, sessionClosed(S1, 1, "confirmed", 0))]);
  assert.deepStrictEqual(h.logs, [logStopFailed(S1, "ArgumentException: Invalid parameter RemoteAccessSession")]);
});

test("Stop 规则：Stop 报错且补查仍未停止时退避后再 Stop 一次、再补查，至多两次 Stop；仍未确认记 unconfirmed", async () => {
  const h = setup();
  await h.open();
  h.farm.getImpl = async () => ({ status: "RUNNING" });
  h.farm.stopImpl = async () => { throw sdkError("InternalServiceException", 500); };
  const out = await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS));
  // 第二次 Stop 在退避 2 秒之后
  assert.deepStrictEqual(h.farm.calls, [
    createCall(T0, 1), getCall(T0, S1), stopCall(T0, S1), getCall(T0, S1), stopCall(T0 + 2_000, S1), getCall(T0 + 2_000, S1),
  ]);
  assert.deepStrictEqual(out, RELEASE_FAILED);
  assert.deepStrictEqual(h.emitted, [writtenAt(T0, sessionOpened(S1, 1, "created")), writtenAt(T0 + 2_000, sessionClosed(S1, 1, "unconfirmed", 0))]);
  assert.deepStrictEqual(h.logs, [
    logStopFailed(S1, "InternalServiceException: InternalServiceException"), logStopFailed(S1, "InternalServiceException: InternalServiceException"),
    logUnconfirmed(1, S1),
  ]);
});

test("Stop 规则：确认只认 STOPPING / COMPLETED——Stop 成功但返回体与补查都是 RUNNING，不算确认", async () => {
  const h = setup();
  await h.open();
  h.farm.getImpl = async () => ({ status: "RUNNING" });
  h.farm.stopImpl = async (arn) => ({ arn, status: "RUNNING" });
  const out = await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS));
  assert.deepStrictEqual(out, RELEASE_FAILED);
  assert.deepStrictEqual(h.emitted, [writtenAt(T0, sessionOpened(S1, 1, "created")), writtenAt(T0 + 2_000, sessionClosed(S1, 1, "unconfirmed", 0))]);
  assert.deepStrictEqual(h.logs, [logUnconfirmed(1, S1)]);
});

// ---- 终结四阶段的截止线（各阶段开始时取定）----

test("截止线：各调用按单次超时中止——释放阶段 Get 5 秒、Stop 3 秒、补查 5 秒、退避、再 Stop、再补查，全部落在 25 秒之内", async () => {
  const h = setup();
  await h.open();
  h.farm.getImpl = (_arn, signal) => hang(signal);
  h.farm.stopImpl = (_arn, signal) => hang(signal);
  const out = await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS));
  assert.deepStrictEqual({ FINALIZE_GET_TIMEOUT_MS, STOP_CALL_TIMEOUT_MS, FINALIZE_RELEASE_MS }, {
    FINALIZE_GET_TIMEOUT_MS: 5_000, STOP_CALL_TIMEOUT_MS: 3_000, FINALIZE_RELEASE_MS: 25_000,
  });
  // Get 5 秒超时、Stop 3 秒超时、补查 5 秒超时、退避 2 秒、再 Stop、再补查
  assert.deepStrictEqual(h.farm.calls, [
    createCall(T0, 1), getCall(T0, S1), stopCall(T0 + 5_000, S1), getCall(T0 + 8_000, S1), stopCall(T0 + 15_000, S1), getCall(T0 + 18_000, S1),
  ]);
  assert.equal(h.clock.t, T0 + 23_000);                               // 最后一次补查到时即结束，在 25 秒的截止线之内
  assert.deepStrictEqual(out, RELEASE_FAILED);
  // 没有发出 Stop 之前的那一段不计；observedS 的止点是第一次发出 Stop 的时刻
  assert.deepStrictEqual(h.emitted, [writtenAt(T0, sessionOpened(S1, 1, "created")), writtenAt(T0 + 23_000, sessionClosed(S1, 1, "unconfirmed", 5))]);
  assert.deepStrictEqual(h.logs, [logStopFailed(S1, TIMED_OUT), logStopFailed(S1, TIMED_OUT), logUnconfirmed(1, S1)]);
});

test("截止线：调用不响应中止时由阶段兜底——等在途 Create 10 秒、终结核对 5 秒、释放 25 秒，依次接续", async () => {
  const h = setup();
  await h.open();
  h.farm.createImpl = () => never();                                  // 在途、永不返回的 Create
  void h.sessions.create(CHOICE, h.budget());
  await settle();
  h.farm.listSessionsImpl = () => never();
  h.farm.getImpl = () => never();
  const out = await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS));
  assert.deepStrictEqual({ FINALIZE_AWAIT_CREATE_MS, FINALIZE_RECONCILE_MS }, { FINALIZE_AWAIT_CREATE_MS: 10_000, FINALIZE_RECONCILE_MS: 5_000 });
  // 阶段 1 在第 10 秒到线，在途的 Create 记为结果未知，随即列举；终结核对在第 15 秒到线，随后释放
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), createCall(T0, 2), listCall(T0 + 10_000), getCall(T0 + 15_000, S1)]);
  // 释放在第 40 秒到线；没发出 Stop、也没确认：observedS 缺失记 null，不记 0
  assert.deepStrictEqual(h.emitted, [
    writtenAt(T0, sessionOpened(S1, 1, "created")), writtenAt(T0 + 15_000, attemptedOpened(2)), writtenAt(T0 + 15_000, attemptedClosed(2)),
    writtenAt(T0 + 40_000, sessionClosed(S1, 1, "unconfirmed", null)),
  ]);
  assert.equal(h.clock.t, T0 + 40_000);
  assert.deepStrictEqual(out, RELEASE_FAILED);
  assert.deepStrictEqual(h.logs, [logTimedOut(2), logUnverified(2), logUnconfirmed(1, S1)]);
});

test("截止线：attempted 事件的写出不推迟释放——事件出口每条要 10 秒时，Stop 仍在等在途 Create、终结核对与一次 Get 的上限之内发出", async () => {
  const h = setup({ emitDelayMs: () => 10_000 });
  await h.open();
  h.farm.createImpl = () => never();                                  // 在途、永不返回的 Create：阶段 1 到线后记为待核
  void h.sessions.create(CHOICE, h.budget());
  await settle();
  const out = await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS));
  // 进入终结时已是第 10 秒（open 等第一条事件写完）；Stop 在第 20 秒发出，即进入终结之后 10 秒，在等在途 Create、终结核对与一次
  // Get 的上限（20 秒）之内
  assert.deepStrictEqual(h.farm.calls, [
    createCall(T0, 1), createCall(T0 + 10_000, 2), listCall(T0 + 20_000), getCall(T0 + 20_000, S1), stopCall(T0 + 20_000, S1),
  ]);
  // 事件的相对次序不变：attempted 一对排在真实会话的 session_closed 之前，后者仍在它自己的 session_opened 之后
  assert.deepStrictEqual(h.emitted, [
    writtenAt(T0 + 10_000, sessionOpened(S1, 1, "created")),
    writtenAt(T0 + 30_000, attemptedOpened(2)), writtenAt(T0 + 40_000, attemptedClosed(2)),
    writtenAt(T0 + 50_000, sessionClosed(S1, 1, "confirmed", 20)),
  ]);
  assert.deepStrictEqual(out, RELEASE_FAILED);
  assert.deepStrictEqual(h.logs, [logTimedOut(2), logUnverified(2)]);
});

test("截止线：attempted 事件写出期间释放截止线照常到点——到线之后才返回的 Stop 不再改结论", async () => {
  const h = setup({ emitDelayMs: (e) => (e.origin === "attempted" ? FINALIZE_RELEASE_MS + 10_000 : 0) });
  await h.open();
  await h.pendingAttempt();
  h.farm.getImpl = async () => ({ status: "RUNNING" });
  h.farm.stopImpl = (arn) => h.clock.timers.sleep(FINALIZE_RELEASE_MS + 2_000)   // 不响应中止，释放截止线之后才返回 STOPPING
    .then(() => ({ arn, status: "STOPPING" }));
  const out = await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS));
  // 唯一一次 Stop 随即发出，不等 attempted 一对写完
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), createCall(T0, 2), listCall(T0), getCall(T0, S1), stopCall(T0, S1)]);
  assert.deepStrictEqual(h.emitted, [
    writtenAt(T0, sessionOpened(S1, 1, "created")), writtenAt(T0 + 35_000, attemptedOpened(2)), writtenAt(T0 + 35_000, attemptedClosed(2)),
    writtenAt(T0 + 35_000, sessionClosed(S1, 1, "unconfirmed", 0)),
  ]);
  assert.deepStrictEqual(out, RELEASE_FAILED);
  assert.deepStrictEqual(h.logs, [logUnknown(2), logUnverified(2), logUnconfirmed(1, S1)]);
});

test("截止线：释放阶段全部会话并行、共享一条截止线（两个都不响应也只等 25 秒）", async () => {
  const h = setup();
  await h.open();
  await h.open();
  h.farm.getImpl = () => never();
  await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS));
  assert.equal(h.clock.t, T0 + 25_000);
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), createCall(T0, 2), getCall(T0, S1), getCall(T0, S2)]);
  assert.deepStrictEqual(h.emitted, [
    writtenAt(T0, sessionOpened(S1, 1, "created")), writtenAt(T0, sessionOpened(S2, 2, "created")),
    writtenAt(T0 + 25_000, sessionClosed(S1, 1, "unconfirmed", null)), writtenAt(T0 + 25_000, sessionClosed(S2, 2, "unconfirmed", null)),
  ]);
  assert.deepStrictEqual(h.logs, [logUnconfirmed(1, S1), logUnconfirmed(2, S2)]);
});

test("阶段 1：在途的 Create 在等待窗口内返回即登记 ARN、发 session_opened(created)，与其他会话一样释放并确认，不发 attempted", async () => {
  const h = setup();
  h.farm.createImpl = (input) => h.clock.timers.sleep(4_000).then(() => ({ arn: "arn:late", name: input.name, status: "PENDING" }));
  const creating = h.sessions.create(CHOICE, h.budget());
  await h.clock.advance(1_000);
  const out = await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS));
  assert.deepStrictEqual(await creating, { ok: true, value: { arn: "arn:late", name: nameOf(1), createRequestedAt: T0, device: PIXEL } });
  assert.deepStrictEqual(h.emitted, [
    writtenAt(T0 + 4_000, sessionOpened("arn:late", 1, "created")), writtenAt(T0 + 4_000, sessionClosed("arn:late", 1, "confirmed", 0)),
  ]);
  // 进入终结 3 秒后 Create 返回，释放阶段随即开始
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), getCall(T0 + 4_000, "arn:late"), stopCall(T0 + 4_000, "arn:late")]);
  assert.deepStrictEqual(out, RELEASED);
  assert.deepStrictEqual(h.logs, []);
});

test("阶段 1：在途的 Create 在窗口内带 ARN 返回、session_opened(created) 的写出越过 10 秒时，已登记的会话不再记为待核——只有 created / confirmed 一对", async () => {
  const h = setup({ emitDelayMs: (e) => (e.origin === "created" ? 9_000 : 0) });
  h.farm.createImpl = (input) => h.clock.timers.sleep(2_000).then(() => ({ arn: "arn:late", name: input.name, status: "PENDING" }));
  const creating = h.sessions.create(CHOICE, h.budget());
  await settle();
  const out = await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS));
  assert.deepStrictEqual(await h.clock.run(creating), { ok: true, value: { arn: "arn:late", name: nameOf(1), createRequestedAt: T0, device: PIXEL } });
  assert.deepStrictEqual(h.emitted, [
    writtenAt(T0 + 11_000, sessionOpened("arn:late", 1, "created")), writtenAt(T0 + 11_000, sessionClosed("arn:late", 1, "confirmed", 0)),
  ]);
  // 没有待核：终结核对不列举；阶段 1 等到登记（第 2 秒）即结束，不等事件写完
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), getCall(T0 + 2_000, "arn:late"), stopCall(T0 + 2_000, "arn:late")]);
  assert.deepStrictEqual(out, RELEASED);
  assert.deepStrictEqual(h.logs, []);
});

test("终结核对先按名找回了会话、在途的 Create 随后带同一 ARN 返回：这个 ARN 只有一条 session_opened(discovered) 与一条 session_closed", async () => {
  const h = setup({ emitDelayMs: (e) => (e.origin === "discovered" ? 1_000 : 0) });
  h.farm.createImpl = (input) => h.clock.timers.sleep(FINALIZE_AWAIT_CREATE_MS + 500)   // 阶段 1 到线之后、终结核对结束之前返回
    .then(() => ({ arn: "arn:same", name: input.name, status: "PENDING" }));
  const creating = h.sessions.create(CHOICE, h.budget());
  await settle();
  const name = h.farm.ops("create").at(-1)!.arg as string;
  h.farm.listSessionsImpl = async () => ({ remoteAccessSessions: [{ arn: "arn:same", name, status: "PENDING" }] });
  const out = await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS));
  await h.clock.run(creating);
  assert.deepStrictEqual(h.emitted, [
    writtenAt(T0 + 11_000, sessionOpened("arn:same", 1, "discovered", NO_DEVICE)), writtenAt(T0 + 11_000, sessionClosed("arn:same", 1, "confirmed", 1)),
  ]);
  assert.deepStrictEqual(out, RELEASED);
  // 原 Create 带同一 ARN 返回时沿用找回的登记，不另记日志
  assert.deepStrictEqual(h.logs, [logTimedOut(1), logFound("arn:same")]);
});

test("终结核对按名找回之后，原 Create 晚到的结果未知（连接中断、返回却没带 ARN）不再记为待核——只有 discovered / confirmed 一对，不发 attempted、不判释放失败", async () => {
  const found = "；已按会话名找到同名的远程访问会话 arn:same，随其余会话一并释放";
  const outcomes: Array<[string, () => Promise<RemoteAccessSession>, string]> = [
    ["连接中断", async () => { throw connectionReset(); }, `worker: 建立远程访问会话的请求没有得到完整的回应：Error: socket hang up（会话名 ${nameOf(1)}）${found}`],
    ["没带 ARN", async () => ({ status: "PENDING" }), `worker: 建立远程访问会话的请求返回了，但没有带会话 ARN（会话名 ${nameOf(1)}）${found}`],
  ];
  for (const [label, late, lateLog] of outcomes) {
    const h = setup({ emitDelayMs: (e) => (e.origin === "discovered" ? 1_000 : 0) });
    h.farm.createImpl = () => h.clock.timers.sleep(FINALIZE_AWAIT_CREATE_MS + 500).then(late);  // 命中之后、核对结束之前落定
    const creating = h.sessions.create(CHOICE, h.budget()).then(() => null, (e: unknown) => e);
    await settle();
    const name = h.farm.ops("create").at(-1)!.arg as string;
    h.farm.listSessionsImpl = async () => ({ remoteAccessSessions: [{ arn: "arn:same", name, status: "PENDING" }] });
    const out = await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS));
    await h.clock.run(creating);
    assert.deepStrictEqual(h.emitted, [
      writtenAt(T0 + 11_000, sessionOpened("arn:same", 1, "discovered", NO_DEVICE)), writtenAt(T0 + 11_000, sessionClosed("arn:same", 1, "confirmed", 1)),
    ], label);
    assert.deepStrictEqual(out, RELEASED, label);
    assert.deepEqual([...h.sessions.registry.pending.keys()], [], label);
    // 日志给出失败原因、会话名与找回的会话 ARN，不写内部的登记状态，也不要人手动停止（这个会话由释放阶段停止）
    assert.deepStrictEqual(h.logs, [logTimedOut(1), logFound("arn:same"), lateLog], label);
  }
});

test("终结核对结束之后才以结果未知落定的 Create：不再记为待核（这个名字已按 attempted 上报），只记一行日志，attempted 仍只有一对", async () => {
  const h = setup();
  h.farm.createImpl = () => h.clock.timers.sleep(FINALIZE_AWAIT_CREATE_MS + FINALIZE_RECONCILE_MS + 1_000)
    .then(() => { throw connectionReset(); });
  const creating = h.sessions.create(CHOICE, h.budget()).then(() => null, (e: unknown) => e);
  await settle();
  const out = await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS));
  assert.deepStrictEqual(errorShape(await h.clock.run(creating)), plainError(ACQUIRE_STOPPED));
  await settle();
  assert.deepEqual([...h.sessions.registry.pending.keys()], []);
  assert.deepStrictEqual(h.emitted, [writtenAt(T0 + 10_000, attemptedOpened(1)), writtenAt(T0 + 10_000, attemptedClosed(1))]);
  // 晚到的失败只记一行，说已按结果未知上报，不再说之后按会话名核对
  assert.deepStrictEqual(h.logs, [
    logTimedOut(1), logUnverified(1),
    `worker: 建立远程访问会话的请求没有得到完整的回应（会话名 ${nameOf(1)}），这次尝试在收尾时已按结果未知上报，` +
      "请在设备控制台按这个会话名核对并手动停止：Error: socket hang up",
  ]);
  assert.deepStrictEqual(out, RELEASE_FAILED);
});

test("阶段 1 到线后的 Create 在终结核对结束之后才带 ARN 返回：只记日志，不登记、不发 session_opened，仍按一对 attempted 上报", async () => {
  const h = setup();
  await h.open();
  let resolveLate: (v: RemoteAccessSession) => void = () => {};
  h.farm.createImpl = (input) => new Promise<RemoteAccessSession>((resolve) => {   // 不响应中止，由测试决定何时返回
    resolveLate = (v) => resolve({ ...v, name: input.name });
  });
  const b = h.budget();
  const creating = h.sessions.create(CHOICE, b).then(() => null, (e: unknown) => e);
  await settle();
  h.farm.getImpl = async () => {                                      // 释放阶段（阶段 3）期间才返回
    resolveLate({ arn: "arn:late", status: "PENDING" });
    await settle();
    return { status: "RUNNING" };
  };
  const finalizing = h.finalizer.finalize("interrupt", NO_HOOKS);
  b.abort();
  const out = await h.clock.run(finalizing);
  assert.deepStrictEqual(errorShape(await h.clock.run(creating)), plainError(FINALIZING));
  await settle();
  assert.equal(h.sessions.registry.sessions.has("arn:late"), false);
  // arn:late 没有 session_opened；这次尝试仍按一对 attempted 上报，真实会话只有 arn:session:1
  assert.deepStrictEqual(h.emitted, [
    writtenAt(T0, sessionOpened(S1, 1, "created")), writtenAt(T0 + 10_000, attemptedOpened(2)), writtenAt(T0 + 10_000, attemptedClosed(2)),
    writtenAt(T0 + 15_000, sessionClosed(S1, 1, "confirmed", 15)),
  ]);
  assert.deepStrictEqual(h.logs, [
    logTimedOut(2), logUnverified(2),
    `worker: 建立远程访问会话的请求在等待时间之后才返回（会话名 ${nameOf(2)}，会话 arn:late），已按结果未知上报，请在设备控制台按这个会话名核对并手动停止`,
  ]);
  assert.deepStrictEqual(out, RELEASE_FAILED);
});

test("终结核对按名找回之后，原 Create 在终结核对结束之后才带同一 ARN 返回：日志说明这个会话随其余会话一并释放，不发第二条 session_opened，只有 discovered / confirmed 一对", async () => {
  const h = setup();
  let resolveLate: (v: RemoteAccessSession) => void = () => {};
  h.farm.createImpl = (input) => new Promise<RemoteAccessSession>((resolve) => {   // 不响应中止，由测试决定何时返回
    resolveLate = (v) => resolve({ ...v, name: input.name });
  });
  const b = h.budget();
  const creating = h.sessions.create(CHOICE, b).then(() => null, (e: unknown) => e);
  await settle();
  const name = h.farm.ops("create").at(-1)!.arg as string;
  h.farm.listSessionsImpl = async () => ({ remoteAccessSessions: [{ arn: "arn:same", name, status: "PENDING" }] });
  h.farm.getImpl = async () => {                                      // 释放阶段（阶段 3）期间原 Create 才返回
    resolveLate({ arn: "arn:same", status: "PENDING" });
    await settle();
    return { status: "RUNNING" };
  };
  const finalizing = h.finalizer.finalize("interrupt", NO_HOOKS);
  b.abort();
  const out = await h.clock.run(finalizing);
  assert.deepStrictEqual(errorShape(await h.clock.run(creating)), plainError(FINALIZING));
  await settle();
  assert.equal(h.sessions.registry.attemptedFrozen, true);
  assert.deepStrictEqual(h.emitted, [
    writtenAt(T0 + 10_000, sessionOpened("arn:same", 1, "discovered", NO_DEVICE)), writtenAt(T0 + 15_000, sessionClosed("arn:same", 1, "confirmed", 5)),
  ]);
  assert.deepStrictEqual(out, RELEASED);
  // 不要人手动停止：这个会话由释放阶段停止
  assert.deepStrictEqual(h.logs, [
    logTimedOut(1), logFound("arn:same"),
    `worker: 建立远程访问会话的请求在等待时间之后才返回（会话名 ${nameOf(1)}，会话 arn:same），这个会话已按会话名找到，随其余会话一并释放`,
  ]);
});

test("进入终结之后不再发新的 Create：重试等待中的获取随之停下，失败的那次尝试按待核处理", async () => {
  const h = setup();
  h.farm.createImpl = async () => { throw connectionReset(); };
  const b = h.budget();
  const creating = h.sessions.create(CHOICE, b).then(() => null, (e: unknown) => e);
  await settle();
  const finalizing = h.finalizer.finalize("interrupt", NO_HOOKS);
  b.abort();                                                          // 接缝进入终结时中止获取预算
  const out = await h.clock.run(finalizing);
  assert.deepStrictEqual(errorShape(await h.clock.run(creating)), plainError(FINALIZING));
  await h.clock.advance(60_000);
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), listCall(T0)]);
  assert.deepStrictEqual(out, RELEASE_FAILED);
  assert.deepStrictEqual(h.emitted, [writtenAt(T0, attemptedOpened(1)), writtenAt(T0, attemptedClosed(1))]);
  assert.deepStrictEqual(h.logs, [logUnknown(1), logUnverified(1)]);
});

// ---- 待核尝试 ----

test("终结核对：按名列举（含分页）命中待核尝试即发 session_opened(discovered)，随后释放并确认；observedS 从发现时刻起算", async () => {
  const h = setup();
  const name = await h.pendingAttempt();
  await h.clock.advance(30_000);                                      // 发出 Create 到发现之间的时间不计入 observedS
  h.farm.listSessionsImpl = async (token) => token === undefined
    ? { remoteAccessSessions: [{ arn: "arn:other", name: encode(RUN_ID, SCOPE_ID, 99) }], nextToken: "p2" }
    : { remoteAccessSessions: [{ arn: "arn:orphan", name, status: "PENDING_CONCURRENCY" }] };
  h.farm.getImpl = async () => ({ status: "PENDING_CONCURRENCY" });
  h.farm.stopImpl = (arn) => h.clock.timers.sleep(600).then(() => ({ arn, status: "STOPPING" }));
  const out = await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS));
  // 排队中的会话也发 Stop
  assert.deepStrictEqual(h.farm.calls, [
    createCall(T0, 1), listCall(T0 + 30_000), listCall(T0 + 30_000, "p2"), getCall(T0 + 30_000, "arn:orphan"), stopCall(T0 + 30_000, "arn:orphan"),
  ]);
  // 发现即发出 Stop，observedS 为 0
  assert.deepStrictEqual(h.emitted, [
    writtenAt(T0 + 30_000, sessionOpened("arn:orphan", 1, "discovered", NO_DEVICE)), writtenAt(T0 + 30_600, sessionClosed("arn:orphan", 1, "confirmed", 0)),
  ]);
  assert.deepStrictEqual(out, RELEASED);
  assert.deepStrictEqual(h.logs, [logUnknown(1), logFound("arn:orphan")]);
});

test("终结核对扫到分页结束：首页已命中待核名字，后页同名的会话同样登记、由释放阶段停止，各恰一条 session_closed", async () => {
  const h = setup();
  const name = await h.pendingAttempt();
  h.farm.listSessionsImpl = async (token) => {
    if (token === undefined) return { remoteAccessSessions: [{ arn: "arn:dupA", name, status: "RUNNING" }], nextToken: "p2" };
    if (token === "p2") return { remoteAccessSessions: [{ arn: "arn:other", name: encode(RUN_ID, SCOPE_ID, 99) }], nextToken: "p3" };
    return { remoteAccessSessions: [{ arn: "arn:dupB", name, status: "PENDING" }] };
  };
  const out = await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS));
  assert.deepStrictEqual(h.farm.calls, [
    createCall(T0, 1), listCall(T0), listCall(T0, "p2"), listCall(T0, "p3"),
    getCall(T0, "arn:dupA"), getCall(T0, "arn:dupB"), stopCall(T0, "arn:dupA"), stopCall(T0, "arn:dupB"),
  ]);
  assert.deepStrictEqual(h.emitted, [
    writtenAt(T0, sessionOpened("arn:dupA", 1, "discovered", NO_DEVICE)), writtenAt(T0, sessionOpened("arn:dupB", 1, "discovered", NO_DEVICE)),
    writtenAt(T0, sessionClosed("arn:dupA", 1, "confirmed", 0)), writtenAt(T0, sessionClosed("arn:dupB", 1, "confirmed", 0)),
  ]);
  assert.deepStrictEqual(out, RELEASED);
  assert.deepStrictEqual(h.logs, [logUnknown(1), logFound("arn:dupA"), logFound("arn:dupB")]);
});

test("终结核对扫到分页结束也不越过 5 秒截止线：分页不断时到线即停，到线前扫到的同名会话都登记并释放，已命中的名字不发 attempted", async () => {
  const h = setup();
  const name = await h.pendingAttempt();
  let pages = 0;
  h.farm.listSessionsImpl = (_token, signal) => {
    pages += 1;
    const page = pages;
    return h.clock.timers.sleep(2_000, signal)
      .then(() => ({ remoteAccessSessions: [{ arn: `arn:dup${page}`, name, status: "RUNNING" }], nextToken: `p${page + 1}` }));
  };
  const out = await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS));
  // 每页 2 秒，第三页的列举与阶段兜底同在第 5 秒到线：兜底先到点，释放随即开始，终结返回时第三页的中止还没有发生。推进虚拟时钟
  // 越过各调用的单次超时，第三页随之被中止，之后再比各项出口
  await h.clock.advance(10_000);
  assert.deepStrictEqual(h.farm.calls, [
    createCall(T0, 1), listCall(T0), listCall(T0 + 2_000, "p2"), listCall(T0 + 4_000, "p3"),
    getCall(T0 + 5_000, "arn:dup1"), getCall(T0 + 5_000, "arn:dup2"), stopCall(T0 + 5_000, "arn:dup1"), stopCall(T0 + 5_000, "arn:dup2"),
  ]);
  assert.deepStrictEqual(h.emitted, [
    writtenAt(T0 + 2_000, sessionOpened("arn:dup1", 1, "discovered", NO_DEVICE)), writtenAt(T0 + 4_000, sessionOpened("arn:dup2", 1, "discovered", NO_DEVICE)),
    writtenAt(T0 + 5_000, sessionClosed("arn:dup1", 1, "confirmed", 3)), writtenAt(T0 + 5_000, sessionClosed("arn:dup2", 1, "confirmed", 1)),
  ]);
  assert.deepStrictEqual(out, RELEASED);
  // 被中止的第三页记为这次核对没有完成：待核的名字虽已都命中，第三页及之后的同名会话没有扫到
  assert.deepStrictEqual(h.logs, [logUnknown(1), logFound("arn:dup1"), logFound("arn:dup2"), logReconcileFailed(TIMED_OUT)]);
});

test("终结核对：列举扫完也没命中，待核不被排除——发一对 attempted（sessionId 为 null，只带会话名），以未确认结束", async () => {
  const h = setup();
  await h.pendingAttempt();
  const out = await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS));
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), listCall(T0)]);
  assert.deepStrictEqual(h.emitted, [
    { type: "session_opened", scopeId: SCOPE_ID, sessionId: null, name: nameOf(1), origin: "attempted", at: T0 },
    { type: "session_closed", scopeId: SCOPE_ID, sessionId: null, name: nameOf(1), release: "unconfirmed", observedS: null, at: T0 },
  ]);
  assert.deepStrictEqual(out, RELEASE_FAILED);
  assert.deepStrictEqual(h.logs, [logUnknown(1), logUnverified(1)]);
});

test("终结核对：分页没扫完（下一页出错）视为未核对，待核照样发 attempted", async () => {
  const h = setup();
  await h.pendingAttempt();
  h.farm.listSessionsImpl = async (token) => {
    if (token === undefined) return { remoteAccessSessions: [], nextToken: "p2" };
    throw sdkError("InternalServiceException", 500);
  };
  const out = await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS));
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), listCall(T0), listCall(T0, "p2")]);
  assert.deepStrictEqual(h.emitted, [writtenAt(T0, attemptedOpened(1)), writtenAt(T0, attemptedClosed(1))]);
  assert.deepStrictEqual(out, RELEASE_FAILED);
  assert.deepStrictEqual(h.logs, [logUnknown(1), logReconcileFailed("InternalServiceException: InternalServiceException"), logUnverified(1)]);
});

test("终结核对：到线之后才返回的列举页不再登记（这个名字已按 attempted 上报，再登记会多出一个不释放的会话）", async () => {
  const h = setup();
  const name = await h.pendingAttempt();
  h.farm.listSessionsImpl = () => h.clock.timers.sleep(FINALIZE_RECONCILE_MS + 1_000)   // 不响应中止，释放阶段期间才返回
    .then(() => ({ remoteAccessSessions: [{ arn: "arn:late-orphan", name, status: "RUNNING" }] }));
  const out = await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS));
  await h.clock.advance(10_000);
  assert.equal(h.sessions.registry.sessions.has("arn:late-orphan"), false);
  assert.deepStrictEqual(h.emitted, [writtenAt(T0 + 5_000, attemptedOpened(1)), writtenAt(T0 + 5_000, attemptedClosed(1))]);
  assert.deepStrictEqual(out, RELEASE_FAILED);
  // 晚到的那一页也不记「找到了」
  assert.deepStrictEqual(h.logs, [logUnknown(1), logUnverified(1)]);
});

test("没有待核尝试时终结核对不调列举", async () => {
  const h = setup();
  await h.open();
  await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS));
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), getCall(T0, S1), stopCall(T0, S1)]);
  assert.deepStrictEqual(h.logs, []);
});

// ---- 每会话恰一条 session_closed、只进入一次 ----

test("去重：换台留下的会话与执行所用的会话各恰一条 session_closed；换台时 Stop 已确认的不再查状态", async () => {
  const h = setup();
  const first = await h.open();
  await h.clock.advance(10_000);
  await h.clock.run(h.sessions.retire(first.arn));                    // Get 为 RUNNING、Stop 返回体 STOPPING：已确认
  await h.clock.advance(30_000);
  await h.open();
  const out = await h.clock.run(h.finalizer.finalize("normal", NO_HOOKS));
  // 换台时的 Get / Stop 之后，释放阶段只查执行所用的会话
  assert.deepStrictEqual(h.farm.calls, [
    createCall(T0, 1), getCall(T0 + 10_000, S1), stopCall(T0 + 10_000, S1), createCall(T0 + 40_000, 2), getCall(T0 + 40_000, S2), stopCall(T0 + 40_000, S2),
  ]);
  // 换台留下的会话从 Create 返回到换台时发出 Stop 共 10 秒
  assert.deepStrictEqual(h.emitted, [
    writtenAt(T0, sessionOpened(S1, 1, "created")), writtenAt(T0 + 40_000, sessionOpened(S2, 2, "created")),
    writtenAt(T0 + 40_000, sessionClosed(S1, 1, "confirmed", 10)), writtenAt(T0 + 40_000, sessionClosed(S2, 2, "confirmed", 0)),
  ]);
  assert.deepStrictEqual(out, RELEASED);
  assert.deepStrictEqual(h.logs, []);
});

test("不重复 Stop：换台侧对被替换会话的 Get 在途时进入终结，换台侧不再发 Stop、不再据返回体记确认，由释放阶段发唯一一条", async () => {
  const h = setup();
  const first = await h.open();
  const fin: { p?: Promise<{ releaseFailed: boolean }> } = {};
  let gets = 0;
  h.farm.getImpl = () => {
    gets += 1;
    if (gets > 1) return Promise.resolve({ status: "RUNNING" });
    fin.p = h.finalizer.finalize("interrupt", NO_HOOKS);              // 换台侧的 Get 还没返回时进入终结
    return h.clock.timers.sleep(1_000).then(() => ({ status: "RUNNING" }));
  };
  await h.clock.run(h.sessions.retire(first.arn));
  const out = await h.clock.run(fin.p!);
  // 换台侧的 Get 之后不再发 Stop；释放阶段 Get 一次、Stop 一次
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), getCall(T0, S1), getCall(T0, S1), stopCall(T0, S1)]);
  assert.deepStrictEqual(h.emitted, [writtenAt(T0, sessionOpened(S1, 1, "created")), writtenAt(T0, sessionClosed(S1, 1, "confirmed", 0))]);
  assert.deepStrictEqual(out, RELEASED);
  assert.deepStrictEqual(h.logs, []);
});

test("Stop 在途时进入终结：换台侧已发出的 Stop 不撤回，释放阶段照常先 Get——读到 STOPPING 即确认、不再发 Stop，仍为 RUNNING 则再发一次 Stop", async () => {
  for (const released of ["STOPPING", "RUNNING"] as const) {
    const h = setup();
    const first = await h.open();
    await h.clock.advance(10_000);
    const fin: { p?: Promise<{ releaseFailed: boolean }> } = {};
    let gets = 0;
    h.farm.getImpl = async () => {
      gets += 1;
      return { status: gets === 1 ? "RUNNING" : released };          // 换台侧的 Get 为 RUNNING，释放阶段的 Get 按本轮取值
    };
    let stops = 0;
    h.farm.stopImpl = (arn) => {
      stops += 1;
      if (stops > 1) return Promise.resolve({ arn, status: "STOPPING" });
      fin.p = h.finalizer.finalize("interrupt", NO_HOOKS);            // 换台侧的 Stop 还没返回时进入终结
      return h.clock.timers.sleep(1_000).then(() => ({ arn, status: "STOPPING" }));
    };
    await h.clock.run(h.sessions.retire(first.arn));
    const out = await h.clock.run(fin.p!);
    // 释放阶段的 Get 发出时，换台侧的 Stop 仍在途；仍为 RUNNING 时释放阶段随即再发一次 Stop
    const releaseStop = released === "RUNNING" ? [stopCall(T0 + 10_000, S1)] : [];
    assert.deepStrictEqual(h.farm.calls, [
      createCall(T0, 1), getCall(T0 + 10_000, S1), stopCall(T0 + 10_000, S1), getCall(T0 + 10_000, S1), ...releaseStop,
    ], released);
    // 止点是换台侧第一次发出 Stop 的时刻
    assert.deepStrictEqual(h.emitted, [
      writtenAt(T0, sessionOpened(S1, 1, "created")), writtenAt(T0 + 10_000, sessionClosed(S1, 1, "confirmed", 10)),
    ], released);
    assert.deepStrictEqual(out, RELEASED, released);
    assert.deepStrictEqual(h.logs, [], released);
  }
});

// ---- 获取期按名找回的孤儿会话：找回即按 Stop 规则停止，session_closed 仍归终结 ----

const CURRENT = "arn:session:current";  // acquireWithOrphan 里第二次 Create 交回的 ARN

/** 第一次 Create 连接中断，重试前的按名核对找回它建立的会话 arn:orphan 并随即按 Stop 规则处理，第二次 Create 建成执行所用的
 *  会话（CURRENT）。返回执行所用会话的 ARN。 */
async function acquireWithOrphan(h: ReturnType<typeof setup>): Promise<string> {
  const orphanName = encode(RUN_ID, SCOPE_ID, 1);
  let n = 0;
  h.farm.createImpl = async (input) => {
    n += 1;
    if (n === 1) throw connectionReset();
    return { arn: "arn:session:current", name: input.name, status: "PENDING" };
  };
  h.farm.listSessionsImpl = async () => ({ remoteAccessSessions: [{ arn: "arn:orphan", name: orphanName, status: "PENDING" }] });
  const got = await h.clock.run(h.sessions.create(CHOICE, h.budget()));
  assert.ok(got.ok);
  return got.value.arn;
}

test("获取期找回并已确认停止的孤儿会话：终结不再查它、不再发 Stop，恰一条 session_closed(confirmed)，observedS 从发现到发出 Stop、带 providerMinutes", async () => {
  const h = setup();
  const minutes = { total: 0.1, metered: 0.1, unmetered: 0 };
  h.farm.getImpl = (arn) => arn === "arn:orphan"
    ? h.clock.timers.sleep(400).then(() => ({ status: "PENDING" }))
    : Promise.resolve({ status: "RUNNING" });
  h.farm.stopImpl = async (arn) => ({ arn, status: "STOPPING", deviceMinutes: minutes });
  await acquireWithOrphan(h);
  // 获取期即已发出 Stop，不等到终结
  const acquired = [
    createCall(T0, 1), listCall(T0 + 5_000), getCall(T0 + 5_000, "arn:orphan"), stopCall(T0 + 5_400, "arn:orphan"), createCall(T0 + 5_400, 2),
  ];
  assert.deepStrictEqual(h.farm.calls, acquired);
  await h.clock.advance(120_000);
  const out = await h.clock.run(h.finalizer.finalize("normal", NO_HOOKS));
  // 释放阶段只查执行所用的会话
  assert.deepStrictEqual(h.farm.calls, [...acquired, getCall(T0 + 125_400, CURRENT), stopCall(T0 + 125_400, CURRENT)]);
  // 孤儿的 observedS 从发现（第 5 秒）到发出 Stop（第 5.4 秒）
  assert.deepStrictEqual(h.emitted, [
    writtenAt(T0 + 5_000, sessionOpened("arn:orphan", 1, "discovered", NO_DEVICE)), writtenAt(T0 + 5_400, sessionOpened(CURRENT, 2, "created")),
    writtenAt(T0 + 125_400, { ...sessionClosed("arn:orphan", 1, "confirmed", 0.4), providerMinutes: minutes }),
    writtenAt(T0 + 125_400, { ...sessionClosed(CURRENT, 2, "confirmed", 120), providerMinutes: minutes }),
  ]);
  assert.deepStrictEqual(out, RELEASED);
  assert.deepStrictEqual(h.logs, [logUnknown(1), logFound("arn:orphan")]);
});

test("获取期找回而没能确认停止的孤儿会话：释放阶段按同一 Stop 规则再处理——确认即 confirmed、到线仍未确认即 unconfirmed，各恰一条 session_closed，observedS 止点为获取期第一次发出 Stop", async () => {
  for (const confirmsAtRelease of [true, false]) {
    const h = setup();
    let orphanStops = 0;
    h.farm.getImpl = (arn) => arn === "arn:orphan"
      ? h.clock.timers.sleep(1_000).then(() => ({ status: "RUNNING" }))
      : Promise.resolve({ status: "RUNNING" });
    h.farm.stopImpl = async (arn) => {
      if (arn !== "arn:orphan") return { arn, status: "STOPPING" };
      orphanStops += 1;
      if (orphanStops === 1 || !confirmsAtRelease) throw sdkError("InternalServiceException", 500);
      return { arn, status: "STOPPING" };
    };
    await acquireWithOrphan(h);
    // 获取期：Get 1 秒、Stop 报错、补查 Get 1 秒仍为 RUNNING，留给终结
    const acquired = [
      createCall(T0, 1), listCall(T0 + 5_000), getCall(T0 + 5_000, "arn:orphan"), stopCall(T0 + 6_000, "arn:orphan"),
      getCall(T0 + 6_000, "arn:orphan"), createCall(T0 + 7_000, 2),
    ];
    assert.deepStrictEqual(h.farm.calls, acquired, String(confirmsAtRelease));
    assert.equal(h.sessions.registry.sessions.get("arn:orphan")!.confirmedAt, null);
    await h.clock.advance(60_000);
    const out = await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS));
    // 释放阶段：先 Get、再 Stop；没确认的再补查、退避 2 秒、Stop 第二次、再补查
    const released = [getCall(T0 + 67_000, "arn:orphan"), getCall(T0 + 67_000, CURRENT), stopCall(T0 + 67_000, CURRENT), stopCall(T0 + 68_000, "arn:orphan")];
    const retried = [getCall(T0 + 68_000, "arn:orphan"), stopCall(T0 + 71_000, "arn:orphan"), getCall(T0 + 71_000, "arn:orphan")];
    assert.deepStrictEqual(h.farm.calls, [...acquired, ...released, ...(confirmsAtRelease ? [] : retried)], String(confirmsAtRelease));
    // observedS 的止点是获取期第一次发出 Stop（第 6 秒），起点是发现（第 5 秒）
    const end = confirmsAtRelease ? T0 + 68_000 : T0 + 72_000;
    assert.deepStrictEqual(h.emitted, [
      writtenAt(T0 + 5_000, sessionOpened("arn:orphan", 1, "discovered", NO_DEVICE)), writtenAt(T0 + 7_000, sessionOpened(CURRENT, 2, "created")),
      writtenAt(end, sessionClosed("arn:orphan", 1, confirmsAtRelease ? "confirmed" : "unconfirmed", 1)),
      writtenAt(end, sessionClosed(CURRENT, 2, "confirmed", 60)),
    ], String(confirmsAtRelease));
    assert.deepStrictEqual(out, { releaseFailed: !confirmsAtRelease, sessionEventLost: false }, String(confirmsAtRelease));
    // 获取侧的那次处理记两行；释放阶段两次 Stop 都报错时各记一行，仍未确认再记一行要人手动停止
    const serverError = "InternalServiceException: InternalServiceException";
    const atRelease = confirmsAtRelease ? [] : [logStopFailed("arn:orphan", serverError), logStopFailed("arn:orphan", serverError), logUnconfirmed(1, "arn:orphan")];
    assert.deepStrictEqual(h.logs, [
      logUnknown(1), logFound("arn:orphan"),
      `worker: 停止按名找回的远程访问会话 arn:orphan 时出错，补查一次状态：${serverError}`,
      "worker: 按名找回的远程访问会话 arn:orphan 还没有确认停止，收尾时会再核对一次",
      ...atRelease,
    ], String(confirmsAtRelease));
  }
});

test("获取期按名核对扫到分页结束：后页同名的会话同样随即停止，终结不再查它们，两个找回的会话与执行所用的会话各恰一条 session_closed(confirmed)", async () => {
  const h = setup();
  const orphanName = encode(RUN_ID, SCOPE_ID, 1);
  let n = 0;
  h.farm.createImpl = async (input) => {
    n += 1;
    if (n === 1) throw connectionReset();
    return { arn: "arn:session:current", name: input.name, status: "PENDING" };
  };
  h.farm.listSessionsImpl = async (token) => token === undefined
    ? { remoteAccessSessions: [{ arn: "arn:orphanA", name: orphanName, status: "RUNNING" }], nextToken: "p2" }
    : { remoteAccessSessions: [{ arn: "arn:orphanB", name: orphanName, status: "PENDING" }] };
  const got = await h.clock.run(h.sessions.create(CHOICE, h.budget()));
  assert.deepStrictEqual(got, { ok: true, value: { arn: CURRENT, name: nameOf(2), createRequestedAt: T0 + 5_000, device: PIXEL } });
  // 两个找回的会话的 Stop 获取期即已发出
  const acquired = [
    createCall(T0, 1), listCall(T0 + 5_000), getCall(T0 + 5_000, "arn:orphanA"), stopCall(T0 + 5_000, "arn:orphanA"), listCall(T0 + 5_000, "p2"),
    getCall(T0 + 5_000, "arn:orphanB"), stopCall(T0 + 5_000, "arn:orphanB"), createCall(T0 + 5_000, 2),
  ];
  assert.deepStrictEqual(h.farm.calls, acquired);
  const out = await h.clock.run(h.finalizer.finalize("normal", NO_HOOKS));
  // 释放阶段只查执行所用的会话
  assert.deepStrictEqual(h.farm.calls, [...acquired, getCall(T0 + 5_000, CURRENT), stopCall(T0 + 5_000, CURRENT)]);
  assert.deepStrictEqual(h.emitted, [
    writtenAt(T0 + 5_000, sessionOpened("arn:orphanA", 1, "discovered", NO_DEVICE)), writtenAt(T0 + 5_000, sessionOpened("arn:orphanB", 1, "discovered", NO_DEVICE)),
    writtenAt(T0 + 5_000, sessionOpened(CURRENT, 2, "created")),
    writtenAt(T0 + 5_000, sessionClosed("arn:orphanA", 1, "confirmed", 0)), writtenAt(T0 + 5_000, sessionClosed("arn:orphanB", 1, "confirmed", 0)),
    writtenAt(T0 + 5_000, sessionClosed(CURRENT, 2, "confirmed", 0)),
  ]);
  assert.deepStrictEqual(out, RELEASED);
  assert.deepStrictEqual(h.logs, [logUnknown(1), logFound("arn:orphanA"), logFound("arn:orphanB")]);
});

test("获取期按名核对的 session_opened 写出期间进入终结：写完之后不再列举下一页，找回的会话由释放阶段停止，恰一对 discovered / confirmed", async () => {
  // 第一种是接缝的次序（同一个同步段里中止获取预算、进入终结块）；第二种只进入终结、获取预算没有中止，核对的是终结核对已结束这一条
  for (const abortBudget of [true, false]) {
    const what = abortBudget ? "进入终结并中止获取预算" : "只进入终结";
    let markWriting: () => void = () => {};
    const writing = new Promise<void>((resolve) => { markWriting = resolve; });
    const h = setup({ emitDelayMs: (e) => { if (e.origin !== "discovered") return 0; markWriting(); return 3_000; } });
    const orphanName = encode(RUN_ID, SCOPE_ID, 1);
    h.farm.createImpl = async () => { throw connectionReset(); };
    h.farm.listSessionsImpl = async (token) => token === undefined
      ? { remoteAccessSessions: [{ arn: "arn:orphan", name: orphanName, status: "RUNNING" }], nextToken: "p2" }
      : { remoteAccessSessions: [] };
    const b = h.budget();
    const creating = h.sessions.create(CHOICE, b).then(() => null, (e: unknown) => e);
    await h.clock.run(writing);
    const finalizing = h.finalizer.finalize("interrupt", NO_HOOKS);
    if (abortBudget) b.abort();
    // 没有在途的 Create，命中的名字也已消除：终结核对不列举、随即结束
    assert.equal(h.sessions.registry.attemptedFrozen, true, what);
    const out = await h.clock.run(finalizing);
    // 获取预算中止时获取侧以中止原因结束；只进入终结时，获取侧下一步按已停止获取被拒
    assert.deepStrictEqual(errorShape(await h.clock.run(creating)), plainError(abortBudget ? FINALIZING : ACQUIRE_STOPPED));
    await h.clock.advance(60_000);
    // 不列举下一页、不再 Create；找回的会话由释放阶段停止
    assert.deepStrictEqual(h.farm.calls, [
      createCall(T0, 1), listCall(T0 + 5_000), getCall(T0 + 5_000, "arn:orphan"), stopCall(T0 + 5_000, "arn:orphan"),
    ], what);
    assert.deepStrictEqual(h.emitted, [
      writtenAt(T0 + 8_000, sessionOpened("arn:orphan", 1, "discovered", NO_DEVICE)), writtenAt(T0 + 8_000, sessionClosed("arn:orphan", 1, "confirmed", 0)),
    ], what);
    assert.deepStrictEqual(out, RELEASED, what);
    assert.deepStrictEqual(h.logs, [logUnknown(1), logFound("arn:orphan")], what);
  }
});

test("不重复 Stop：获取侧对孤儿会话的 Get 在途时进入终结，这次 Get 随预算中止、获取侧不再发 Stop，由释放阶段发唯一一条", async () => {
  const h = setup();
  const orphanName = encode(RUN_ID, SCOPE_ID, 1);
  h.farm.createImpl = async () => { throw connectionReset(); };
  h.farm.listSessionsImpl = async () => ({ remoteAccessSessions: [{ arn: "arn:orphan", name: orphanName, status: "PENDING" }] });
  const b = h.budget();
  const fin: { p?: Promise<{ releaseFailed: boolean }> } = {};
  let gets = 0;
  h.farm.getImpl = (_arn, signal) => {
    gets += 1;
    if (gets > 1) return Promise.resolve({ status: "RUNNING" });
    b.abort();                                                        // 接缝进入终结：先中止获取预算，再进入终结块
    fin.p = h.finalizer.finalize("interrupt", NO_HOOKS);
    return hang(signal);
  };
  assert.deepStrictEqual(await rejected(h.clock.run(h.sessions.create(CHOICE, b))), plainError(FINALIZING));
  const out = await h.clock.run(fin.p!);
  // 获取侧的 Get 随预算中止，之后的 Get 与唯一一条 Stop 出自释放阶段；不再 Create
  assert.deepStrictEqual(h.farm.calls, [
    createCall(T0, 1), listCall(T0 + 5_000), getCall(T0 + 5_000, "arn:orphan"), getCall(T0 + 5_000, "arn:orphan"), stopCall(T0 + 5_000, "arn:orphan"),
  ]);
  assert.deepStrictEqual(h.emitted, [
    writtenAt(T0 + 5_000, sessionOpened("arn:orphan", 1, "discovered", NO_DEVICE)), writtenAt(T0 + 5_000, sessionClosed("arn:orphan", 1, "confirmed", 0)),
  ]);
  assert.deepStrictEqual(out, RELEASED);
  assert.deepStrictEqual(h.logs, [logUnknown(1), logFound("arn:orphan")]);
});

// ---- 等到 RUNNING 期间会话已结束（ADR 0051 决策 4 的会话丢失行与决策 5 的 Stop 规则）----

test("等到 RUNNING 期间读到 STOPPING / COMPLETED：获取侧即记确认与设备分钟，释放阶段零次 Get、零次 Stop，恰一条 session_closed(confirmed)，observedS 止点为读到停止状态的时刻；之后 Device Farm 的查询与 Stop 都失败也不改判", async () => {
  for (const status of ["STOPPING", "COMPLETED"] as const) {
    for (const later of ["照常", "失败"] as const) {
      const what = `${status}/${later}`;
      const h = setup();
      const b = h.budget();
      const created = await h.clock.run(h.sessions.create(CHOICE, b));
      assert.ok(created.ok, what);
      if (!created.ok) return;
      await h.clock.advance(1_000);                                   // Create 返回到读到停止状态的这段计入 observedS
      const minutes = { total: 0.3, metered: 0.3, unmetered: 0 };
      h.farm.getImpl = async () => ({ status, deviceMinutes: minutes });
      const lost = await h.clock.run(h.sessions.waitRunning(created.value, b));
      assert.deepStrictEqual(lost, { ok: false, termination: { errorType: "session_lost", message: LOST_BEFORE_START_MESSAGE } }, what);
      if (later === "失败") {
        // 获取侧不记确认时，释放阶段的 Get 失败即发 Stop，Stop 与补查也失败，到线记 unconfirmed、误判释放失败
        h.farm.getImpl = async () => { throw sdkError("InternalServiceException", 500); };
        h.farm.stopImpl = async () => { throw sdkError("InternalServiceException", 500); };
      }
      await h.clock.advance(3_000);                                   // 读到停止状态之后的这段不计入 observedS
      const out = await h.clock.run(h.finalizer.finalize("normal", NO_HOOKS));
      // 释放阶段零次 Get、零次 Stop：调用只有获取期的 Create 与等到 RUNNING 的那次 Get
      assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), getCall(T0 + 1_000, S1)], what);
      assert.deepStrictEqual(h.emitted, [
        writtenAt(T0, sessionOpened(S1, 1, "created")), writtenAt(T0 + 4_000, { ...sessionClosed(S1, 1, "confirmed", 1), providerMinutes: minutes }),
      ], what);
      assert.deepStrictEqual(out, RELEASED, what);
      // 只有获取侧读到停止状态的那一行；释放阶段没有调用，也没有出错的日志
      assert.deepStrictEqual(h.logs, [logEndedBeforeReady(S1, status)], what);
    }
  }
});

test("等到 RUNNING 的查询在进入终结之后才返回停止状态：获取侧不再据它记确认，释放阶段照常先 Get 再决定", async () => {
  const h = setup();
  await h.pendingAttempt();                                           // 有待核的名字：终结核对占到 5 秒截止线（列举不返回）
  const b = h.budget();
  const created = await h.clock.run(h.sessions.create(CHOICE, b));
  assert.ok(created.ok);
  if (!created.ok) return;
  let readLate: (v: RemoteAccessSession) => void = () => {};
  h.farm.getImpl = () => new Promise<RemoteAccessSession>((resolve) => { readLate = resolve; });   // 不响应中止，由测试决定何时返回
  const waiting = h.sessions.waitRunning(created.value, b);
  await settle();
  h.farm.getImpl = async () => ({ status: "COMPLETED" });
  h.farm.listSessionsImpl = (_token, signal) => hang(signal);
  const enteredAt = h.clock.t;
  const finalizing = h.finalizer.finalize("interrupt", NO_HOOKS);
  b.abort();
  await h.clock.advance(1_000);
  readLate({ status: "STOPPING" });                                   // 终结核对期间才返回
  const lost = await h.clock.run(waiting);
  assert.deepStrictEqual(lost, { ok: false, termination: { errorType: "session_lost", message: LOST_BEFORE_START_MESSAGE } });
  assert.equal(h.sessions.registry.sessions.get(created.value.arn)!.confirmedAt, null);
  await h.clock.run(finalizing);
  // 释放阶段在终结核对到线（进入终结后 5 秒）时先 Get，读到 COMPLETED 即确认，不发 Stop
  assert.equal(enteredAt, T0);
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), createCall(T0, 2), getCall(T0, S1), listCall(T0), getCall(T0 + 5_000, S1)]);
  // 止点是释放阶段确认的时刻，不是那次晚到的查询
  assert.deepStrictEqual(h.emitted, [
    writtenAt(T0, sessionOpened(S1, 2, "created")), writtenAt(T0 + 5_000, attemptedOpened(1)), writtenAt(T0 + 5_000, attemptedClosed(1)),
    writtenAt(T0 + 5_000, sessionClosed(S1, 2, "confirmed", 5)),
  ]);
  // 晚到的查询照常记下读到的状态；终结核对的列举在截止线上被单次超时中止，记为这次核对没有完成
  assert.deepStrictEqual(h.logs, [logUnknown(1), logEndedBeforeReady(S1, "STOPPING"), logReconcileFailed(TIMED_OUT), logUnverified(1)]);
});

test("只进入一次：信号重复到达、超时与信号交叠时返回同一个结果，Get / Stop 与事件都只有一份", async () => {
  const h = setup();
  await h.open();
  await h.pendingAttempt();
  const a = h.finalizer.finalize("interrupt", NO_HOOKS);
  const b = h.finalizer.finalize("interrupt", NO_HOOKS);
  const c = h.finalizer.finalize("normal", { deleteAppiumSession: async () => { throw new Error("不应调用"); } });
  assert.equal(a, b);
  assert.equal(a, c);
  assert.deepStrictEqual(await h.clock.run(a), RELEASE_FAILED);
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), createCall(T0, 2), listCall(T0), getCall(T0, S1), stopCall(T0, S1)]);
  // 一个真实会话加一个 attempted 尝试，各一对
  assert.deepStrictEqual(h.emitted, [
    writtenAt(T0, sessionOpened(S1, 1, "created")), writtenAt(T0, attemptedOpened(2)), writtenAt(T0, attemptedClosed(2)),
    writtenAt(T0, sessionClosed(S1, 1, "confirmed", 0)),
  ]);
  assert.deepStrictEqual(await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS)), RELEASE_FAILED);
  // 要人核对的那一行也只有一份
  assert.deepStrictEqual(h.logs, [logUnknown(2), logUnverified(2)]);
});

// ---- 会话事件没能写出（ADR 0051 决策 5 的退出码）----

test("会话事件没能写出：session_opened(created)、session_closed 或两者写失败时照常释放（Stop 恰一次、失败之后的事件照发）；releaseFailed 只记释放本身，sessionEventLost 记下有事件没能写出", async () => {
  const opened = sessionOpened(S1, 1, "created");
  const closed = sessionClosed(S1, 1, "confirmed", 0);
  // 每种情形：写失败的事件、写出的事件（写完的时刻都是 T0）、日志
  const cases: [string, (e: Record<string, unknown>) => boolean, object[], object[], string[]][] = [
    ["none", () => false, [], [opened, closed], []],
    ["opened", (e) => e.type === "session_opened", [opened], [closed], [logEventLost("session_opened", 1)]],
    ["closed", (e) => e.type === "session_closed", [closed], [opened], [logEventLost("session_closed", 1)]],
    ["both", () => true, [opened, closed], [], [logEventLost("session_opened", 1), logEventLost("session_closed", 1)]],
  ];
  for (const [what, emitFails, failed, emitted, logs] of cases) {
    const h = setup({ emitFails });
    await h.open();
    const out = await h.clock.run(h.finalizer.finalize("normal", NO_HOOKS));
    assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), getCall(T0, S1), stopCall(T0, S1)], what);
    // 写失败的事件同样只尝试一次：这个会话恰有一条 session_opened 与一条 session_closed 被写出或尝试写出
    assert.deepStrictEqual(h.failed, failed, what);
    assert.deepStrictEqual(h.emitted, emitted.map((e) => writtenAt(T0, e)), what);
    assert.deepStrictEqual(out, { releaseFailed: false, sessionEventLost: what !== "none" }, what);
    assert.deepStrictEqual(h.logs, logs, what);
  }
});

test("会话事件没能写出：获取期按名找回的会话 session_opened(discovered) 写失败，获取侧照常停止它，终结给出 sessionEventLost、releaseFailed 仍为假", async () => {
  const h = setup({ emitFails: (e) => e.origin === "discovered" });
  await acquireWithOrphan(h);
  const acquired = [
    createCall(T0, 1), listCall(T0 + 5_000), getCall(T0 + 5_000, "arn:orphan"), stopCall(T0 + 5_000, "arn:orphan"), createCall(T0 + 5_000, 2),
  ];
  assert.deepStrictEqual(h.farm.calls, acquired);
  const out = await h.clock.run(h.finalizer.finalize("normal", NO_HOOKS));
  assert.deepEqual(out, { releaseFailed: false, sessionEventLost: true });
  assert.deepStrictEqual(h.farm.calls, [...acquired, getCall(T0 + 5_000, CURRENT), stopCall(T0 + 5_000, CURRENT)]);
  assert.deepStrictEqual(h.failed, [sessionOpened("arn:orphan", 1, "discovered", NO_DEVICE)]);
  assert.deepStrictEqual(h.emitted, [
    writtenAt(T0 + 5_000, sessionOpened(CURRENT, 2, "created")), writtenAt(T0 + 5_000, sessionClosed("arn:orphan", 1, "confirmed", 0)),
    writtenAt(T0 + 5_000, sessionClosed(CURRENT, 2, "confirmed", 0)),
  ]);
  assert.deepStrictEqual(h.logs, [logUnknown(1), logFound("arn:orphan"), logEventLost("session_opened", 1)]);
});

test("会话事件没能写出：终结核对找回的会话 session_opened(discovered) 写失败只给出 sessionEventLost；attempted 一对写失败时 releaseFailed 与 sessionEventLost 都为真", async () => {
  {
    const h = setup({ emitFails: (e) => e.origin === "discovered" });
    const name = await h.pendingAttempt();
    h.farm.listSessionsImpl = async () => ({ remoteAccessSessions: [{ arn: "arn:orphan", name, status: "RUNNING" }] });
    const out = await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS));
    assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), listCall(T0), getCall(T0, "arn:orphan"), stopCall(T0, "arn:orphan")]);
    assert.deepStrictEqual(h.emitted, [writtenAt(T0, sessionClosed("arn:orphan", 1, "confirmed", 0))]);
    assert.deepEqual(out, { releaseFailed: false, sessionEventLost: true });
    assert.deepStrictEqual(h.logs, [logUnknown(1), logFound("arn:orphan"), logEventLost("session_opened", 1)]);
  }
  {
    const h = setup({ emitFails: (e) => e.sessionId === null });
    await h.pendingAttempt();
    const out = await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS));
    assert.deepStrictEqual(h.failed, [attemptedOpened(1), attemptedClosed(1)]);
    assert.deepEqual(out, { releaseFailed: true, sessionEventLost: true });
    assert.deepStrictEqual(h.logs, [
      logUnknown(1), logUnverified(1), logEventLost("session_opened", 1), logEventLost("session_closed", 1),
    ]);
  }
});

// ---- 计量（ADR 0051 决策 7）----

test("observedS：起点为 Create 返回（不是发出 Create），止点为发出 Stop；providerMinutes 取返回体的 deviceMinutes 原形", async () => {
  const h = setup();
  h.farm.createImpl = (input) => h.clock.timers.sleep(4_000).then(() => ({ arn: "arn:s", name: input.name, status: "PENDING" }));
  await h.open();
  await h.clock.advance(60_000);
  h.farm.stopImpl = async (arn) => ({ arn, status: "STOPPING", deviceMinutes: { total: 2.16, metered: 2.16, unmetered: 0 } });
  await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS));
  // Create 在第 4 秒返回，Stop 在第 64 秒发出
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), getCall(T0 + 64_000, "arn:s"), stopCall(T0 + 64_000, "arn:s")]);
  assert.deepStrictEqual(h.emitted, [
    writtenAt(T0 + 4_000, sessionOpened("arn:s", 1, "created")),
    writtenAt(T0 + 64_000, { ...sessionClosed("arn:s", 1, "confirmed", 60), providerMinutes: { total: 2.16, metered: 2.16, unmetered: 0 } }),
  ]);
  assert.deepStrictEqual(h.logs, []);
});

test("observedS：已停止的会话（如被外部停止）不发 Stop，止点为确认停止的时刻", async () => {
  const h = setup();
  await h.open();
  await h.clock.advance(90_000);
  h.farm.getImpl = (_arn) => h.clock.timers.sleep(200).then(() => ({ status: "COMPLETED" }));
  await h.clock.run(h.finalizer.finalize("interrupt", NO_HOOKS));
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), getCall(T0 + 90_000, S1)]);
  assert.deepStrictEqual(h.emitted, [writtenAt(T0, sessionOpened(S1, 1, "created")), writtenAt(T0 + 90_200, sessionClosed(S1, 1, "confirmed", 90.2))]);
  assert.deepStrictEqual(h.logs, []);
});
