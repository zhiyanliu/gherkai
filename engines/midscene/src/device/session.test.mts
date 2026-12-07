// Device Farm 会话块的单测（ADR 0051 决策 2、3、4、7、10；ADR 0052 决策 3）。运行：npm test（只执行本文件的命令见 DEVELOPMENT.md「测试」节）。
//
// Device Farm 换成假的 API（不连 AWS），时钟与计时器换成虚拟时钟：设备解析的版本族、静态过滤、排序与完整分页，零候选重列与繁忙
// 退避，Create 的尝试序号与会话名、限流重试、结果未知的待核（含任何 HTTP 5xx，按名核对仍没找到时终结按 attempted 上报；Get 与
// 列举收到 5xx 照旧退避重发）与按名列举消除（扫到分页结束、同名的每个 ARN 都登记），获取期按名找回的会话在 session_opened 写出
// 后随即按 Stop 规则停止（逐会话，不等同页其余会话的事件写完；与剩余分页并行，下一次 Create 等它处理完；本页事件写出期间预算中止
// 即不再列举下一页），等到 RUNNING（就绪之前已结束即按会话丢失终止，并在登记里记下确认），查状态，换台时按同一 Stop 规则处理被
// 替换的会话，session_opened 写失败时获取照常进行、登记记下有会话事件没能写出。另有一组用真的 DeviceFarmClient（网络层换成本地处理器）核对区域、单次尝试、每次调用都带中止信号，以及 Create 的
// 响应体没读完、服务端返回 500 与网关返回 502 的失败归结果未知。会话年龄的后备由接缝按 createRequestedAt 计算
// （device/surface.mts），这里只核对这个起点是发出 Create 的时刻。
import { test } from "node:test";
import assert from "node:assert/strict";
import { PassThrough, Readable } from "node:stream";
import { ArgumentException, InternalServiceException, type Device as FarmDevice, type RemoteAccessSession } from "@aws-sdk/client-device-farm";
import {
  APPIUM_SERVER_MAJOR_VERSION, DEVICE_FARM_REGION, classifyCallFailure, classifyCreateFailure, compareVersions,
  createDeviceFarmSessions, deviceArnRejectedMessage, deviceFarmApi, matchesVersionFamily, type DeviceFarmApi, type Timers,
} from "./session.mjs";
import { createDeviceFinalizer } from "./finalize.mjs";
import { encode, RUN_ID_ENV } from "./session-name.mjs";
import { sessionEventSink } from "./device-session.mjs";
import type { AcquireBudget, DevicePartsEnv } from "./surface.mjs";
import type { Job } from "../lib/job-source.mjs";
import { decodeText, errorShape, jsonValue, plainError, rejected, thrown } from "../../testing/worker-exit.mjs";

// ---- 虚拟时钟 ----

/** 让已就绪的微任务与 I/O 回调执行完。 */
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

  /** 触发最早到期的一个计时器；没有计时器时返回 false。 */
  private fireNext(limit: number): boolean {
    const live = this.queue.filter((e) => !e.dead && e.at <= limit).sort((a, b) => a.at - b.at || a.seq - b.seq);
    const next = live[0];
    if (!next) return false;
    next.dead = true;
    this.t = Math.max(this.t, next.at);
    next.fire();
    return true;
  }

  /** 推进虚拟时间直到 promise 落定（最多 limitMs），返回它的结果；落定不了即失败。 */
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
}

// ---- 假的 Device Farm ----

interface Call { op: string; at: number; arg: unknown }

function sdkError(name: string, status: number, message = name): Error {
  return Object.assign(new Error(message), { name, $metadata: { httpStatusCode: status } });
}

function connectionReset(): Error {
  return Object.assign(new Error("socket hang up"), { name: "Error", code: "ECONNRESET" });
}

/** 挂起直到信号中止（与真实 SDK 的中止行为一致）。 */
function hang<T>(signal: AbortSignal): Promise<T> {
  return new Promise<T>((_resolve, reject) => {
    if (signal.aborted) { reject(signal.reason); return; }
    signal.addEventListener("abort", () => reject(signal.reason), { once: true });
  });
}

type Handler<A, R> = (arg: A, signal: AbortSignal) => Promise<R>;

class FakeFarm {
  calls: Call[] = [];
  /** 第 i 次调用收到的中止信号，与 calls 逐项对应。信号是被测代码构造的对象、写不成字面量，用例按要素核对它。 */
  signals: AbortSignal[] = [];
  devicePages: FarmDevice[][] = [[]];
  listDevicesImpl: Handler<string | undefined, { devices?: FarmDevice[]; nextToken?: string }> | null = null;
  createImpl: Handler<{ projectArn: string; deviceArn: string; name: string; billingMethod: string }, RemoteAccessSession | undefined>;
  getImpl: Handler<string, RemoteAccessSession | undefined> = async (arn) => ({ arn, status: "RUNNING" });
  stopImpl: Handler<string, RemoteAccessSession | undefined> = async (arn) => ({ arn, status: "STOPPING" });
  sessionPages: RemoteAccessSession[][] = [[]];
  listSessionsImpl: Handler<{ projectArn: string; nextToken?: string }, { remoteAccessSessions?: RemoteAccessSession[]; nextToken?: string }> | null = null;
  private createSeq = 0;

  constructor(private readonly clock: FakeClock) {
    this.createImpl = async (input) => {
      this.createSeq += 1;
      return { arn: `arn:aws:devicefarm:us-west-2:123456789012:session:p/r/${String(this.createSeq).padStart(5, "0")}`, name: input.name, status: "PENDING" };
    };
  }

  private record(op: string, arg: unknown, signal: AbortSignal): void {
    this.calls.push({ op, at: this.clock.t, arg });
    this.signals.push(signal);
  }

  readonly api: DeviceFarmApi = {
    listDevices: (nextToken, signal) => {
      this.record("listDevices", nextToken, signal);
      if (this.listDevicesImpl) return this.listDevicesImpl(nextToken, signal);
      const index = nextToken === undefined ? 0 : Number(nextToken.slice("page-".length));
      const next = index + 1 < this.devicePages.length ? `page-${index + 1}` : undefined;
      return Promise.resolve({ devices: this.devicePages[index] ?? [], nextToken: next });
    },
    createRemoteAccessSession: (input, signal) => { this.record("create", input, signal); return this.createImpl(input, signal); },
    getRemoteAccessSession: (arn, signal) => { this.record("get", arn, signal); return this.getImpl(arn, signal); },
    stopRemoteAccessSession: (arn, signal) => { this.record("stop", arn, signal); return this.stopImpl(arn, signal); },
    listRemoteAccessSessions: (projectArn, nextToken, signal) => {
      this.record("listSessions", { projectArn, nextToken }, signal);
      if (this.listSessionsImpl) return this.listSessionsImpl({ projectArn, nextToken }, signal);
      const index = nextToken === undefined ? 0 : Number(nextToken.slice("page-".length));
      const next = index + 1 < this.sessionPages.length ? `page-${index + 1}` : undefined;
      return Promise.resolve({ remoteAccessSessions: this.sessionPages[index] ?? [], nextToken: next });
    },
  };
}

// ---- 环境 ----

const RUN_ID = "20261030T120000Z-a1b2c3";
const SCOPE_ID = "features/shop.feature::Checkout";
const PROJECT = "arn:aws:devicefarm:us-west-2:123456789012:project:p";

function makeJob(request: { osVersion?: string; deviceArn?: string }, device: "android" | "ios" = "ios"): Omit<Job, "scenarios"> {
  return {
    schemaVersion: 2,
    scope: { id: SCOPE_ID, name: "Checkout" },
    engine: "midscene",
    assertionVotes: 1,
    timeoutS: 1500,
    target: { device, uiKind: "web" },
    deviceRequest: { provider: "aws-device-farm", billingMethod: "METERED", projectArn: PROJECT, acquireTimeoutS: 600, ...request },
  };
}

/** emitDelayMs 给出每条会话事件写出所需的虚拟时间（模拟写入变慢的事件出口），缺省为即时；at 记的是写完的时刻。
 *  emitFails 对其返回真的事件在写出时抛出（模拟事件库写入失败），不进 emitted。 */
function setup(
  request: { osVersion?: string; deviceArn?: string } = { osVersion: "18" }, device: "android" | "ios" = "ios",
  opts: { emitDelayMs?: (e: Record<string, unknown>) => number; emitFails?: (e: Record<string, unknown>) => boolean } = {},
) {
  const clock = new FakeClock();
  const farm = new FakeFarm(clock);
  const emitted: Record<string, unknown>[] = [];
  const logs: string[] = [];
  const env: DevicePartsEnv = {
    job: makeJob(request, device),
    log: (line) => logs.push(line),
    events: sessionEventSink(SCOPE_ID, async (e) => {
      const delay = opts.emitDelayMs?.(e) ?? 0;
      if (delay > 0) await clock.timers.sleep(delay);
      if (opts.emitFails?.(e)) throw connectionReset();
      emitted.push({ ...e, at: clock.t });
    }),
    processEnv: {},
    now: clock.now,
  };
  const block = createDeviceFarmSessions(env, { api: farm.api, timers: clock.timers, runId: RUN_ID });
  const controller = new AbortController();
  const budget: AcquireBudget & { abort(reason?: unknown): void } = {
    signal: controller.signal,
    remainingMs: () => 600_000,
    abort: (reason) => controller.abort(reason ?? new Error("在等待时间内没有拿到可用设备")),
  };
  return { clock, farm, emitted, logs, env, block, budget };
}

function dev(arn: string, os: string, availability: string, extra: Partial<FarmDevice> = {}): FarmDevice {
  return {
    arn: `arn:aws:devicefarm:us-west-2::device:${arn}`, name: `Apple iPhone ${arn}`, model: `iPhone ${arn}`, platform: "IOS",
    os, formFactor: "PHONE", remoteAccessEnabled: true, fleetType: "PUBLIC", availability: availability as FarmDevice["availability"],
    ...extra,
  };
}

// ---- 期望里的字面量 ----

const T0 = 1_000_000;  // 虚拟时钟的起点（FakeClock.t 的初值）
const DEVICE_A = "arn:aws:devicefarm:us-west-2::device:A";
const SESSION_1 = "arn:aws:devicefarm:us-west-2:123456789012:session:p/r/00001";  // 假 Device Farm 的 Create 交回的第一个 ARN
/** 会话名：gherkai:<run_id>:<scope 哈希>:<尝试序号>:<scope_id 编码>，按本文件的 RUN_ID 与 SCOPE_ID 写出。 */
const nameOf = (attempt: number): string =>
  `gherkai:20261030T120000Z-a1b2c3:9ebc89216c61a5ae:${attempt}:features%2Fshop.feature%3A%3ACheckout`;
const listDevicesCall = (at: number, nextToken?: string): Call => ({ op: "listDevices", at, arg: nextToken });
const createCall = (at: number, attempt: number, deviceArn = DEVICE_A): Call =>
  ({ op: "create", at, arg: { projectArn: PROJECT, deviceArn, name: nameOf(attempt), billingMethod: "METERED" } });
const listSessionsCall = (at: number, nextToken?: string): Call => ({ op: "listSessions", at, arg: { projectArn: PROJECT, nextToken } });
const getCall = (at: number, arn: string): Call => ({ op: "get", at, arg: arn });
const stopCall = (at: number, arn: string): Call => ({ op: "stop", at, arg: arn });
/** 选中的设备 A 的描述（假 Create 的返回不带设备单元）；按名找回、列举结果里不带设备描述的会话只有平台。 */
const DEVICE_A_INFO = { platform: "ios", model: "iPhone A", osVersion: "18.6", unit: null };
const NO_DEVICE_INFO = { platform: "ios", model: null, osVersion: null, unit: null };
/** 整份的 session_opened 事件，at 是写完的时刻。 */
const openedEvent = (at: number, sessionId: string, name: string, origin: "created" | "discovered", device: object) =>
  ({ type: "session_opened", scopeId: SCOPE_ID, sessionId, name, origin, device, at });
/** create 的成功结果。 */
const createdOk = (arn: string, attempt: number, createRequestedAt: number, device: object = DEVICE_A_INFO) =>
  ({ ok: true, value: { arn, name: nameOf(attempt), createRequestedAt, device } });
const LOST_BEFORE_START_MESSAGE = "远程访问会话在准备设备时已结束，本 scope 的 step 都没有执行；请确认是否有人手动停止了会话，然后重新运行";
const BUDGET_SPENT = "在等待时间内没有拿到可用设备";  // setup 里获取预算缺省的中止原因
const logUnknown = (attempt: number, cause: string): string =>
  `worker: 建立远程访问会话的请求没有得到完整的回应（会话名 ${nameOf(attempt)}），会话是否已建立未知，之后按会话名核对：${cause}`;
const logFound = (arn: string): string =>
  `worker: 按会话名找到了一个结果未知的建会话请求所建立的远程访问会话 ${arn}，这个会话不会用于执行，随即停止它`;
const logReconcileFailed = (cause: string): string => `worker: 按会话名核对结果未知的建会话请求时出错，这次核对没有完成：${cause}`;
const logListRetry = (cause: string): string => `worker: 列举 Device Farm 设备时出错，稍后重试：${cause}`;
const logThrottled = (cause: string): string => `worker: 建立远程访问会话的请求被限流，稍后重试：${cause}`;
const LOG_BUSY = "worker: 符合条件的 iOS 设备都在使用中，等待空闲设备";
const SERVER_ERROR = "InternalServiceException: InternalServiceException";
// 虚拟时钟的单次超时到点时中止原因的文字（timeoutReason）
const TIMED_OUT = "TimeoutError: The operation was aborted due to timeout";

// ---- 版本族与版本比较（ADR 0051 决策 3）----

test("版本族按点分段匹配：18 命中 18 与 18.x.y，18.1 不命中 18.10，写全段即精确匹配", () => {
  assert.equal(matchesVersionFamily("18", "18"), true);
  assert.equal(matchesVersionFamily("18", "18.6.2"), true);
  assert.equal(matchesVersionFamily("18", "8.1"), false);
  assert.equal(matchesVersionFamily("8", "18.0"), false);
  assert.equal(matchesVersionFamily("18.1", "18.1.4"), true);
  assert.equal(matchesVersionFamily("18.1", "18.10"), false);
  assert.equal(matchesVersionFamily("18.1", "18.10.2"), false);
  assert.equal(matchesVersionFamily("18.1.4", "18.1.4"), true);
  assert.equal(matchesVersionFamily("18.1.4", "18.1"), false);
  assert.equal(matchesVersionFamily("18.1.4", "18.1.5"), false);
});

test("版本比较逐段按数值：18.10 高于 18.9，缺的段按 0", () => {
  assert.ok(compareVersions("18.10", "18.9") > 0);
  assert.ok(compareVersions("26.3", "18.6.2") > 0);
  assert.equal(compareVersions("18", "18.0"), 0);
  assert.ok(compareVersions("15.8.4", "15.8") > 0);
});

// ---- 设备解析 ----

test("设备解析：静态过滤平台、手机、远程访问与公共设备，排除 BUSY 与 TEMPORARY_NOT_AVAILABLE，按版本号高、HIGHLY_AVAILABLE 优先、ARN 字典序取第一台", async () => {
  const h = setup({ osVersion: "18" });
  h.farm.devicePages = [[
    dev("A17", "17.5", "HIGHLY_AVAILABLE"),                                    // 不在版本族里
    dev("BUSY", "18.7", "BUSY"),                                               // 繁忙
    dev("TNA", "18.7", "TEMPORARY_NOT_AVAILABLE"),                              // 暂不可用
    dev("TAB", "18.9", "HIGHLY_AVAILABLE", { formFactor: "TABLET" }),           // 平板
    dev("NORA", "18.9", "HIGHLY_AVAILABLE", { remoteAccessEnabled: false }),    // 不支持远程访问
    dev("PRIV", "18.9", "HIGHLY_AVAILABLE", { fleetType: "PRIVATE" }),          // 私有设备
    dev("DROID", "18.9", "HIGHLY_AVAILABLE", { platform: "ANDROID" }),          // 别的平台
    dev("C", "18.6", "AVAILABLE"),
    dev("B", "18.6", "HIGHLY_AVAILABLE"),
    dev("A", "18.6", "HIGHLY_AVAILABLE"),
    dev("Z", "18.1", "HIGHLY_AVAILABLE"),
  ]];
  const got = await h.clock.run(h.block.resolve(h.budget));
  assert.deepEqual(got, { ok: true, value: { deviceArn: "arn:aws:devicefarm:us-west-2::device:A", model: "iPhone A", osVersion: "18.6" } });
  assert.deepStrictEqual(h.logs, []);
});

test("设备解析：版本号高优先于可用性（同族里 18.6 AVAILABLE 先于 18.1 HIGHLY_AVAILABLE）", async () => {
  const h = setup({ osVersion: "18" });
  h.farm.devicePages = [[dev("LOW", "18.1", "HIGHLY_AVAILABLE"), dev("HIGH", "18.6", "AVAILABLE")]];
  const got = await h.clock.run(h.block.resolve(h.budget));
  assert.deepStrictEqual(got, { ok: true, value: { deviceArn: "arn:aws:devicefarm:us-west-2::device:HIGH", model: "iPhone HIGH", osVersion: "18.6" } });
  assert.deepStrictEqual(h.logs, []);
});

test("设备解析：选中的设备只有设备名（name）、没有机型（model）时，返回的机型取设备名（两项都有时取机型）", async () => {
  const h = setup({ osVersion: "18" });
  h.farm.devicePages = [[dev("A", "18.6", "AVAILABLE", { model: undefined })]];
  const got = await h.clock.run(h.block.resolve(h.budget));
  assert.deepStrictEqual(got, { ok: true, value: { deviceArn: DEVICE_A, model: "Apple iPhone A", osVersion: "18.6" } });
  assert.deepStrictEqual(h.farm.calls, [listDevicesCall(T0)]);
  assert.deepStrictEqual(h.logs, []);
});

test("设备解析：完整分页（带 nextToken 读完每一页），最合适的设备在最后一页也能选中，每次调用都带中止信号", async () => {
  const h = setup({ osVersion: "18" });
  h.farm.devicePages = [[dev("P1", "18.1", "AVAILABLE")], [dev("P2", "18.2", "AVAILABLE")], [dev("P3", "18.6", "AVAILABLE")]];
  const got = await h.clock.run(h.block.resolve(h.budget));
  assert.deepStrictEqual(got, { ok: true, value: { deviceArn: "arn:aws:devicefarm:us-west-2::device:P3", model: "iPhone P3", osVersion: "18.6" } });
  assert.deepStrictEqual(h.farm.calls, [listDevicesCall(T0), listDevicesCall(T0, "page-1"), listDevicesCall(T0, "page-2")]);
  // 每次列举的信号都接获取预算：预算中止即以预算的中止原因随之中止（列举都已返回，单次超时的计时器还没有到点）
  const reason = new Error("在等待时间内没有拿到可用设备");
  h.budget.abort(reason);
  assert.deepStrictEqual(h.farm.signals.map((s) => s instanceof AbortSignal && s.reason === reason), [true, true, true]);
  assert.deepStrictEqual(h.logs, []);
});

test("设备解析：一次列举挂住时由这次调用自己的 10 秒超时结束（不等获取预算），记一行日志、退避 5 秒后从第一页重新完整列举，只按重列的结果选设备", async () => {
  const h = setup({ osVersion: "18" });
  // 两页的设备池，第一轮列到第二页时挂住；重列时设备池已有变动：第一轮第一页上最合适的 A 转为繁忙，第一页多出一台 C
  let n = 0;
  h.farm.listDevicesImpl = (nextToken, signal) => {
    n += 1;
    if (n === 1) return Promise.resolve({ devices: [dev("A", "18.6", "AVAILABLE")], nextToken: "page-1" });
    if (n === 2) return hang(signal);
    return Promise.resolve(nextToken === undefined
      ? { devices: [dev("A", "18.6", "BUSY"), dev("C", "18.2", "AVAILABLE")], nextToken: "page-1" }
      : { devices: [dev("B", "18.1", "AVAILABLE")] });
  };
  const got = await h.clock.run(h.block.resolve(h.budget));
  assert.deepStrictEqual(got, { ok: true, value: { deviceArn: "arn:aws:devicefarm:us-west-2::device:C", model: "iPhone C", osVersion: "18.2" } });
  // 第二页的列举等满 10 秒的单次超时，退避 5 秒后从第一页重列到分页结束
  assert.deepStrictEqual(h.farm.calls, [
    listDevicesCall(T0), listDevicesCall(T0, "page-1"), listDevicesCall(T0 + 15_000), listDevicesCall(T0 + 15_000, "page-1"),
  ]);
  assert.deepStrictEqual(h.logs, [logListRetry(TIMED_OUT)]);
  // 交给每次列举的信号是被测代码构造的对象、写不成字面量，按要素比：已中止的比中止原因的可比形态，中止原因是获取预算的那一个时
  // 记作 "budget"，没有中止的记作 null。获取期间预算一直没有中止：第一轮的两次列举在第 10 秒由各自的单次超时中止（第一页那次
  // 此时早已返回，中止对它没有作用；挂住的第二页因此结束），重列的两次的信号仍在等待
  const reason = new Error("在等待时间内没有拿到可用设备");
  const state = () => h.farm.signals.map((s) => (!s.aborted ? null : s.reason === reason ? "budget" : errorShape(s.reason)));
  const timedOut = { type: "DOMException", name: "TimeoutError", message: "The operation was aborted due to timeout", fields: {} };
  assert.deepStrictEqual(state(), [timedOut, timedOut, null, null]);
  // 重列的信号同样接着获取预算：预算中止即以预算的中止原因中止（已因单次超时中止的两个不变）
  h.budget.abort(reason);
  assert.deepStrictEqual(state(), [timedOut, timedOut, "budget", "budget"]);
});

test("设备解析：首轮零候选间隔 2 秒再列一次，仍为零即 precheck_failed，消息给出条件与最接近的可用版本", async () => {
  const h = setup({ osVersion: "17" });
  h.farm.devicePages = [[dev("A", "16.7", "AVAILABLE"), dev("B", "18.6", "BUSY"), dev("T", "17.2", "AVAILABLE", { formFactor: "TABLET" })]];
  const got = await h.clock.run(h.block.resolve(h.budget));
  // 最接近的可用版本是 16.7（平板的 17.2 不在静态过滤之内）
  assert.deepStrictEqual(got, {
    ok: false,
    termination: {
      errorType: "precheck_failed",
      message: "Device Farm 的公共设备里没有系统版本为 17 的 iOS 手机可以建立远程访问会话（系统版本按点分段比较，17 匹配 17 本身与以 17. 开头的版本）；" +
        '最接近的可用版本是 16.7，可以把 gherkai.toml 里 [devices.ios] 的 os-version 改为 "16.7" 后重试',
    },
  });
  assert.deepStrictEqual(h.farm.calls, [listDevicesCall(T0), listDevicesCall(T0 + 2_000)]);
  assert.deepStrictEqual(h.logs, []);
});

test("设备解析：没有任何同平台的手机时，零候选的消息不编造版本", async () => {
  const h = setup({ osVersion: "17" }, "android");
  h.farm.devicePages = [[dev("IOS", "17.0", "AVAILABLE")]];
  const got = await h.clock.run(h.block.resolve(h.budget));
  assert.deepStrictEqual(got, {
    ok: false,
    termination: {
      errorType: "precheck_failed",
      message: "Device Farm 的公共设备里没有系统版本为 17 的 Android 手机可以建立远程访问会话（系统版本按点分段比较，17 匹配 17 本身与以 17. 开头的版本）；" +
        "设备池里没有支持远程访问的 Android 手机，请换一个平台，或稍后重试",
    },
  });
  assert.deepStrictEqual(h.logs, []);
});

test("设备解析：首轮零候选、重列后出现候选即选中", async () => {
  const h = setup({ osVersion: "18" });
  let round = 0;
  h.farm.listDevicesImpl = async () => ({ devices: round++ === 0 ? [] : [dev("A", "18.6", "AVAILABLE")] });
  const got = await h.clock.run(h.block.resolve(h.budget));
  assert.deepStrictEqual(got, { ok: true, value: { deviceArn: DEVICE_A, model: "iPhone A", osVersion: "18.6" } });
  assert.deepStrictEqual(h.logs, []);
});

test("设备解析：全部繁忙时在预算内等待，重列间隔 5、10、20 秒递增、封顶 30 秒；等待期间候选变空不改判", async () => {
  const h = setup({ osVersion: "18" });
  const rounds: FarmDevice[][] = [
    [dev("A", "18.6", "BUSY")],
    [dev("A", "18.6", "BUSY")],
    [],                                      // 候选变空：仍在等待，不改判为零候选
    [dev("A", "18.6", "BUSY")],
    [dev("A", "18.6", "BUSY")],
    [dev("A", "18.6", "AVAILABLE")],
  ];
  let round = 0;
  h.farm.listDevicesImpl = async () => ({ devices: rounds[Math.min(round++, rounds.length - 1)] });
  const got = await h.clock.run(h.block.resolve(h.budget));
  assert.deepStrictEqual(got, { ok: true, value: { deviceArn: DEVICE_A, model: "iPhone A", osVersion: "18.6" } });
  // 相邻两次列举相隔 5、10、20、30、30 秒
  assert.deepStrictEqual(h.farm.calls, [0, 5_000, 15_000, 35_000, 65_000, 95_000].map((t) => listDevicesCall(T0 + t)));
  // 等待空闲设备只在开始等待时记一行，之后每次重列不再记
  assert.deepStrictEqual(h.logs, [LOG_BUSY]);
});

test("设备解析：繁忙等待中预算到期或进入终结，等待立即中止并把中止原因抛给调用方，不再列举", async () => {
  const h = setup({ osVersion: "18" });
  h.farm.devicePages = [[dev("A", "18.6", "BUSY")]];
  const pending = h.block.resolve(h.budget);
  await settle();
  const reason = new Error("在等待时间内没有拿到可用设备");
  h.budget.abort(reason);
  await assert.rejects(h.clock.run(pending), (e) => e === reason);
  assert.deepStrictEqual(h.farm.calls, [listDevicesCall(T0)]);
  assert.deepStrictEqual(h.logs, [LOG_BUSY]);
});

test("设备解析：列举被拒（非限流的 4xx）直接报错；限流与服务端错误在预算内退避后重列", async () => {
  const denied = setup({ osVersion: "18" });
  denied.farm.listDevicesImpl = async () => { throw sdkError("AccessDeniedException", 400); };
  assert.deepStrictEqual(await rejected(denied.clock.run(denied.block.resolve(denied.budget))),
    plainError("列举 Device Farm 设备时出错：AccessDeniedException: AccessDeniedException"));
  assert.deepStrictEqual(denied.farm.calls, [listDevicesCall(T0)]);
  assert.deepStrictEqual(denied.logs, []);  // 直接报错的不再记「稍后重试」

  const throttled = setup({ osVersion: "18" });
  let n = 0;
  throttled.farm.listDevicesImpl = async () => {
    n += 1;
    if (n === 1) throw sdkError("ThrottlingException", 400);
    if (n === 2) throw sdkError("InternalServiceException", 500);
    if (n === 3) throw sdkError("ServiceUnavailableException", 503);   // 列举收到 5xx 照旧退避重列，只有 Create 把 5xx 归结果未知
    return { devices: [dev("A", "18.6", "AVAILABLE")] };
  };
  const got = await throttled.clock.run(throttled.block.resolve(throttled.budget));
  assert.deepStrictEqual(got, { ok: true, value: { deviceArn: DEVICE_A, model: "iPhone A", osVersion: "18.6" } });
  assert.deepStrictEqual(throttled.farm.calls, [0, 5_000, 15_000, 35_000].map((t) => listDevicesCall(T0 + t)));
  assert.deepStrictEqual(throttled.logs, [
    logListRetry("ThrottlingException: ThrottlingException"), logListRetry(SERVER_ERROR),
    logListRetry("ServiceUnavailableException: ServiceUnavailableException"),
  ]);
});

test("设备解析：直接给 ARN 时不列举、不做静态过滤", async () => {
  const h = setup({ deviceArn: "arn:aws:devicefarm:us-west-2::device:FIXED" });
  const got = await h.clock.run(h.block.resolve(h.budget));
  assert.deepEqual(got, { ok: true, value: { deviceArn: "arn:aws:devicefarm:us-west-2::device:FIXED", model: null, osVersion: null } });
  assert.deepStrictEqual(h.farm.calls, []);
  assert.deepStrictEqual(h.logs, []);
});

// ---- Create ----

const CHOICE = { deviceArn: "arn:aws:devicefarm:us-west-2::device:A", model: "iPhone A", osVersion: "18.6" };

test("Create：尝试序号从 1 起、每次请求递增（含限流重试），会话名按规则编码；Create 返回 ARN 后、调用返回之前发 session_opened(created)", async () => {
  const h = setup();
  let n = 0;
  h.farm.createImpl = async (input) => {
    n += 1;
    if (n === 1) throw sdkError("LimitExceededException", 400);
    if (n === 2) throw sdkError("ThrottlingException", 429);
    return { arn: "arn:session:3", name: input.name, status: "PENDING", instanceArn: "arn:aws:devicefarm:us-west-2::deviceinstance:U3" };
  };
  const got = await h.clock.run(h.block.create(CHOICE, h.budget));
  // 限流不是结果未知：重试前不按名核对，两次重试相隔 5 秒与 10 秒
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), createCall(T0 + 5_000, 2), createCall(T0 + 15_000, 3)]);
  const device = { platform: "ios", model: "iPhone A", osVersion: "18.6", unit: "arn:aws:devicefarm:us-west-2::deviceinstance:U3" };
  assert.deepStrictEqual(got, createdOk("arn:session:3", 3, T0 + 15_000, device));
  assert.deepStrictEqual(h.emitted, [openedEvent(T0 + 15_000, "arn:session:3", nameOf(3), "created", device)]);
  // 限流也不登记待核
  assert.deepEqual([...h.block.registry.pending.keys()], []);
  assert.deepStrictEqual(h.logs, [logThrottled("LimitExceededException: LimitExceededException"), logThrottled("ThrottlingException: ThrottlingException")]);
});

test("Create：会话年龄的起点 createRequestedAt 是发出 Create 的时刻，不是它返回的时刻", async () => {
  const h = setup();
  h.farm.createImpl = (input) => h.clock.timers.sleep(4_000).then(() => ({ arn: "arn:session:1", name: input.name, status: "PENDING" }));
  const sentAt = h.clock.t;
  const got = await h.clock.run(h.block.create(CHOICE, h.budget));
  assert.deepStrictEqual(got, createdOk("arn:session:1", 1, T0));
  assert.equal(h.clock.t, sentAt + 4_000);
  assert.deepStrictEqual(h.logs, []);
});

test("Create：请求超时即记为待核；重试前按名列举，列举为空不构成排除，待核保留到终结", async () => {
  const h = setup();
  let n = 0;
  h.farm.createImpl = (input, signal) => {
    n += 1;
    return n === 1 ? hang(signal) : Promise.resolve({ arn: "arn:session:2", name: input.name, status: "PENDING" });
  };
  const got = await h.clock.run(h.block.create(CHOICE, h.budget));
  assert.deepStrictEqual(got, createdOk("arn:session:2", 2, T0 + 15_000));
  // 第一次 Create 等满 10 秒的单次超时，退避 5 秒后先按名列举一次、再发第二次
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), listSessionsCall(T0 + 15_000), createCall(T0 + 15_000, 2)]);
  assert.deepEqual([...h.block.registry.pending.keys()], [nameOf(1)]);
  // 列举为空没有结论，不另记日志
  assert.deepStrictEqual(h.logs, [logUnknown(1, TIMED_OUT)]);
});

// 500 与 502 / 503 / 504 同样处理；503 带限流类错误名也记待核（只看状态码）
for (const [errorName, status] of [["InternalServiceException", 500], ["UnknownError", 502], ["ThrottlingException", 503]] as const) {
  test(`Create：收到 HTTP ${status}（${errorName}）记为待核、不按被拒处理；下一次 Create 之前先按名核对，没找到即保留待核，终结核对仍没找到时发一对 attempted、释放失败（退出码 1）`, async () => {
    const h = setup();
    const finalizer = createDeviceFinalizer(h.block);
    let n = 0;
    h.farm.createImpl = async (input) => {
      n += 1;
      if (n === 1) throw sdkError(errorName, status);
      return { arn: "arn:session:2", name: input.name, status: "PENDING" };
    };
    const got = await h.clock.run(h.block.create(CHOICE, h.budget));
    assert.deepStrictEqual(got, createdOk("arn:session:2", 2, T0 + 5_000), String(status));
    // 第二次 Create 之前先按名核对一次；列举为空不构成排除，这个名字仍待核
    const acquired = [createCall(T0, 1), listSessionsCall(T0 + 5_000), createCall(T0 + 5_000, 2)];
    assert.deepStrictEqual(h.farm.calls, acquired, String(status));
    assert.deepEqual([...h.block.registry.pending.keys()], [nameOf(1)]);
    // 按 5xx 记待核，不按限流写日志（503 带限流类的错误名也一样）
    const unknownLog = `worker: 建立远程访问会话的请求收到服务端错误 HTTP ${status}（会话名 ${nameOf(1)}），会话是否已建立未知，` +
      `之后按会话名核对：${errorName}: ${errorName}`;
    assert.deepStrictEqual(h.logs, [unknownLog], String(status));

    const out = await h.clock.run(finalizer.finalize("interrupt", { deleteAppiumSession: null }));
    // 终结核对再找一次，随后释放建成的会话
    assert.deepStrictEqual(h.farm.calls, [
      ...acquired, listSessionsCall(T0 + 5_000), getCall(T0 + 5_000, "arn:session:2"), stopCall(T0 + 5_000, "arn:session:2"),
    ], String(status));
    assert.deepStrictEqual(h.emitted, [
      openedEvent(T0 + 5_000, "arn:session:2", nameOf(2), "created", DEVICE_A_INFO),
      { type: "session_opened", scopeId: SCOPE_ID, sessionId: null, name: nameOf(1), origin: "attempted", at: T0 + 5_000 },
      { type: "session_closed", scopeId: SCOPE_ID, sessionId: null, name: nameOf(1), release: "unconfirmed", observedS: null, at: T0 + 5_000 },
      { type: "session_closed", scopeId: SCOPE_ID, sessionId: "arn:session:2", name: nameOf(2), release: "confirmed", observedS: 0, at: T0 + 5_000 },
    ], String(status));
    assert.deepStrictEqual(h.logs, [
      unknownLog,
      `worker: 建会话请求（会话名 ${nameOf(1)}）的结果没能核实，可能留下了仍在计费的远程访问会话，请在设备控制台按这个会话名核对并手动停止`,
    ], String(status));
    // 建成的会话已确认停止，释放失败只来自这次结果未知的尝试
    assert.deepStrictEqual(out, { releaseFailed: true, sessionEventLost: false });
  });
}

test("Create：在途的 Create 不因获取预算到期而被中止（结果未知只来自这次请求自己的超时、连接中断或 5xx）", async () => {
  const h = setup();
  h.farm.createImpl = (input) => h.clock.timers.sleep(3_000).then(() => ({ arn: "arn:session:1", name: input.name, status: "PENDING" }));
  const pending = h.block.create(CHOICE, h.budget);
  await settle();
  h.budget.abort();
  const got = await h.clock.run(pending);
  assert.deepStrictEqual(got, createdOk("arn:session:1", 1, T0));
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1)]);
  assert.deepStrictEqual(h.farm.signals.map((s) => s.aborted), [false]);
  assert.deepEqual([...h.block.registry.pending.keys()], []);
  assert.deepStrictEqual(h.logs, []);
});

test("Create：连接中断记为待核；按名列举（含分页）命中即登记待清理并发 session_opened(discovered)，待核消除", async () => {
  const h = setup();
  const name1 = encode(RUN_ID, SCOPE_ID, 1);
  let n = 0;
  h.farm.createImpl = async (input) => {
    n += 1;
    if (n === 1) throw connectionReset();
    return { arn: "arn:session:2", name: input.name, status: "PENDING" };
  };
  h.farm.sessionPages = [
    [{ arn: "arn:other", name: encode(RUN_ID, "features/other.feature::X", 1), status: "RUNNING" }],
    [{ arn: "arn:orphan", name: name1, status: "PENDING", device: { model: "iPhone A", os: "18.6" }, instanceArn: "arn:unit:9" }],
  ];
  const got = await h.clock.run(h.block.create(CHOICE, h.budget));
  assert.deepStrictEqual(got, createdOk("arn:session:2", 2, T0 + 5_000));
  assert.deepStrictEqual(h.farm.calls, [
    createCall(T0, 1), listSessionsCall(T0 + 5_000), listSessionsCall(T0 + 5_000, "page-1"),
    getCall(T0 + 5_000, "arn:orphan"), stopCall(T0 + 5_000, "arn:orphan"), createCall(T0 + 5_000, 2),
  ]);
  assert.deepEqual([...h.block.registry.pending.keys()], []);
  assert.deepEqual([...h.block.registry.sessions.keys()], ["arn:orphan", "arn:session:2"]);
  assert.equal(h.block.registry.sessions.get("arn:orphan")!.origin, "discovered");
  assert.deepStrictEqual(h.emitted, [
    openedEvent(T0 + 5_000, "arn:orphan", nameOf(1), "discovered", { platform: "ios", model: "iPhone A", osVersion: "18.6", unit: "arn:unit:9" }),
    openedEvent(T0 + 5_000, "arn:session:2", nameOf(2), "created", DEVICE_A_INFO),
  ]);
  // 当前执行所用的会话是新建的那个，孤儿只进待清理集
  assert.equal(h.block.registry.current?.arn, "arn:session:2");
  assert.deepStrictEqual(h.logs, [logUnknown(1, "Error: socket hang up"), logFound("arn:orphan")]);
});

test("Create：获取期按名找回的会话，session_opened(discovered).device 取列举结果里的设备描述：只有设备名（name）时机型取设备名，机型（model）与设备名都有时取机型，系统版本取 os，设备单元取 instanceArn", async () => {
  const devices = {
    nameOnly: { name: "Apple iPhone 15 Pro", os: "17.5" },
    modelAndName: { model: "iPhone 15", name: "Apple iPhone 15 Pro", os: "17.5" },
  };
  const outcomes: Record<string, unknown> = {};
  for (const [label, device] of Object.entries(devices)) {
    const h = setup();
    let n = 0;
    h.farm.createImpl = async (input) => {
      n += 1;
      if (n === 1) throw connectionReset();
      return { arn: "arn:session:2", name: input.name, status: "PENDING" };
    };
    h.farm.sessionPages = [[{ arn: "arn:orphan", name: encode(RUN_ID, SCOPE_ID, 1), status: "PENDING", device, instanceArn: "arn:unit:9" }]];
    const got = await h.clock.run(h.block.create(CHOICE, h.budget));
    outcomes[label] = { got, emitted: h.emitted, calls: h.farm.calls, logs: h.logs };
  }
  // 两格只差找回的会话的机型：新建的会话照旧取选中的设备 A 的描述，调用与日志同「连接中断记为待核」那条
  const expected = (model: string) => ({
    got: createdOk("arn:session:2", 2, T0 + 5_000),
    emitted: [
      openedEvent(T0 + 5_000, "arn:orphan", nameOf(1), "discovered", { platform: "ios", model, osVersion: "17.5", unit: "arn:unit:9" }),
      openedEvent(T0 + 5_000, "arn:session:2", nameOf(2), "created", DEVICE_A_INFO),
    ],
    calls: [
      createCall(T0, 1), listSessionsCall(T0 + 5_000), getCall(T0 + 5_000, "arn:orphan"), stopCall(T0 + 5_000, "arn:orphan"),
      createCall(T0 + 5_000, 2),
    ],
    logs: [logUnknown(1, "Error: socket hang up"), logFound("arn:orphan")],
  });
  assert.deepStrictEqual(outcomes, { nameOnly: expected("Apple iPhone 15 Pro"), modelAndName: expected("iPhone 15") });
});

test("Create：按名列举的分页没扫完视为未核对，待核保留（即使已扫的页里没有命中）", async () => {
  const h = setup();
  let n = 0;
  h.farm.createImpl = async (input) => {
    n += 1;
    if (n === 1) throw connectionReset();
    return { arn: "arn:session:2", name: input.name, status: "PENDING" };
  };
  h.farm.listSessionsImpl = async ({ nextToken }) => {
    if (nextToken === undefined) return { remoteAccessSessions: [], nextToken: "page-1" };
    throw sdkError("InternalServiceException", 500);
  };
  await h.clock.run(h.block.create(CHOICE, h.budget));
  assert.deepStrictEqual(h.farm.calls, [
    createCall(T0, 1), listSessionsCall(T0 + 5_000), listSessionsCall(T0 + 5_000, "page-1"), createCall(T0 + 5_000, 2),
  ]);
  assert.deepEqual([...h.block.registry.pending.keys()], [nameOf(1)]);
  assert.deepStrictEqual(h.logs, [logUnknown(1, "Error: socket hang up"), logReconcileFailed(SERVER_ERROR)]);
});

test("Create：按名核对以进入时的待核名字为准扫页——首页命中一个名字后仍翻页找其余名字，后页出错时命中的已登记并消除、没命中的保留待核", async () => {
  const h = setup();
  const name1 = encode(RUN_ID, SCOPE_ID, 1);
  let n = 0;
  h.farm.createImpl = async (input) => {
    n += 1;
    if (n <= 2) throw connectionReset();
    return { arn: "arn:session:3", name: input.name, status: "PENDING" };
  };
  let lists = 0;
  h.farm.listSessionsImpl = async ({ nextToken }) => {
    lists += 1;
    if (lists === 1) throw sdkError("InternalServiceException", 500);   // 第二次 Create 之前的核对没有完成：两个名字都待核
    if (nextToken === undefined) return { remoteAccessSessions: [{ arn: "arn:orphan1", name: name1, status: "RUNNING" }], nextToken: "page-1" };
    throw sdkError("InternalServiceException", 500);
  };
  const got = await h.clock.run(h.block.create(CHOICE, h.budget));
  assert.deepStrictEqual(got, createdOk("arn:session:3", 3, T0 + 15_000));
  assert.deepStrictEqual(h.farm.calls, [
    createCall(T0, 1), listSessionsCall(T0 + 5_000), createCall(T0 + 5_000, 2),
    listSessionsCall(T0 + 15_000), getCall(T0 + 15_000, "arn:orphan1"), stopCall(T0 + 15_000, "arn:orphan1"),
    listSessionsCall(T0 + 15_000, "page-1"), createCall(T0 + 15_000, 3),
  ]);
  assert.deepEqual([...h.block.registry.pending.keys()], [nameOf(2)]);
  assert.deepEqual([...h.block.registry.sessions.keys()], ["arn:orphan1", "arn:session:3"]);
  assert.deepStrictEqual(h.emitted, [
    openedEvent(T0 + 15_000, "arn:orphan1", nameOf(1), "discovered", NO_DEVICE_INFO),
    openedEvent(T0 + 15_000, "arn:session:3", nameOf(3), "created", DEVICE_A_INFO),
  ]);
  assert.deepStrictEqual(h.logs, [
    logUnknown(1, "Error: socket hang up"), logReconcileFailed(SERVER_ERROR),
    logUnknown(2, "Error: socket hang up"), logFound("arn:orphan1"), logReconcileFailed(SERVER_ERROR),
  ]);
});

test("Create：按名核对扫到分页结束——首页已命中全部待核名字，后页同名的 ARN 也登记、各发一条 session_opened(discovered)，获取期都按 Stop 规则停止", async () => {
  const h = setup();
  const name1 = encode(RUN_ID, SCOPE_ID, 1);
  let n = 0;
  h.farm.createImpl = async (input) => {
    n += 1;
    if (n === 1) throw connectionReset();
    return { arn: "arn:session:2", name: input.name, status: "PENDING" };
  };
  h.farm.sessionPages = [
    [{ arn: "arn:dupA", name: name1, status: "RUNNING" }],
    [{ arn: "arn:old", name: "gherkai:other", status: "COMPLETED" }],
    [{ arn: "arn:dupB", name: name1, status: "PENDING" }],
  ];
  const got = await h.clock.run(h.block.create(CHOICE, h.budget));
  assert.deepStrictEqual(got, createdOk("arn:session:2", 2, T0 + 5_000));
  // 两个找回的会话的 Stop 都在下一次 Create 之前发出
  assert.deepStrictEqual(h.farm.calls, [
    createCall(T0, 1), listSessionsCall(T0 + 5_000), getCall(T0 + 5_000, "arn:dupA"), stopCall(T0 + 5_000, "arn:dupA"),
    listSessionsCall(T0 + 5_000, "page-1"), listSessionsCall(T0 + 5_000, "page-2"), getCall(T0 + 5_000, "arn:dupB"),
    stopCall(T0 + 5_000, "arn:dupB"), createCall(T0 + 5_000, 2),
  ]);
  assert.deepEqual([...h.block.registry.pending.keys()], []);
  assert.deepEqual([...h.block.registry.sessions.keys()], ["arn:dupA", "arn:dupB", "arn:session:2"]);
  assert.deepStrictEqual(h.emitted, [
    openedEvent(T0 + 5_000, "arn:dupA", nameOf(1), "discovered", NO_DEVICE_INFO),
    openedEvent(T0 + 5_000, "arn:dupB", nameOf(1), "discovered", NO_DEVICE_INFO),
    openedEvent(T0 + 5_000, "arn:session:2", nameOf(2), "created", DEVICE_A_INFO),
  ]);
  assert.deepStrictEqual(h.logs, [logUnknown(1, "Error: socket hang up"), logFound("arn:dupA"), logFound("arn:dupB")]);
});

test("Create：按名核对逐 ARN 登记——同一页里同名的两个会话都进待清理集、各发一条 session_opened(discovered)", async () => {
  const h = setup();
  const name1 = encode(RUN_ID, SCOPE_ID, 1);
  let n = 0;
  h.farm.createImpl = async (input) => {
    n += 1;
    if (n === 1) throw connectionReset();
    return { arn: "arn:session:2", name: input.name, status: "PENDING" };
  };
  h.farm.sessionPages = [[{ arn: "arn:dupA", name: name1, status: "RUNNING" }, { arn: "arn:dupB", name: name1, status: "PENDING" }]];
  await h.clock.run(h.block.create(CHOICE, h.budget));
  assert.deepEqual([...h.block.registry.sessions.keys()], ["arn:dupA", "arn:dupB", "arn:session:2"]);
  assert.deepStrictEqual(h.emitted, [
    openedEvent(T0 + 5_000, "arn:dupA", nameOf(1), "discovered", NO_DEVICE_INFO),
    openedEvent(T0 + 5_000, "arn:dupB", nameOf(1), "discovered", NO_DEVICE_INFO),
    openedEvent(T0 + 5_000, "arn:session:2", nameOf(2), "created", DEVICE_A_INFO),
  ]);
  // 两个找回的会话都随即按 Stop 规则处理
  assert.deepStrictEqual(h.farm.calls, [
    createCall(T0, 1), listSessionsCall(T0 + 5_000), getCall(T0 + 5_000, "arn:dupA"), getCall(T0 + 5_000, "arn:dupB"),
    stopCall(T0 + 5_000, "arn:dupA"), stopCall(T0 + 5_000, "arn:dupB"), createCall(T0 + 5_000, 2),
  ]);
  assert.deepStrictEqual(h.logs, [logUnknown(1, "Error: socket hang up"), logFound("arn:dupA"), logFound("arn:dupB")]);
});

test("Create：一次按名核对里同一个会话列出两次（翻页期间列表有变动，后页又列出前页的会话）时只登记一次——一条 session_opened(discovered)、一次 Get / Stop、一行「找到了」", async () => {
  const h = setup();
  const name1 = encode(RUN_ID, SCOPE_ID, 1);
  let n = 0;
  h.farm.createImpl = async (input) => {
    n += 1;
    if (n === 1) throw connectionReset();
    return { arn: "arn:session:2", name: input.name, status: "PENDING" };
  };
  h.farm.sessionPages = [
    [{ arn: "arn:orphan", name: name1, status: "RUNNING" }],
    [{ arn: "arn:orphan", name: name1, status: "RUNNING" }],
  ];
  const got = await h.clock.run(h.block.create(CHOICE, h.budget));
  assert.deepStrictEqual(got, createdOk("arn:session:2", 2, T0 + 5_000));
  // 后页再列出同一个 ARN 时不再登记、不再 Get / Stop；分页仍扫到结束
  assert.deepStrictEqual(h.farm.calls, [
    createCall(T0, 1), listSessionsCall(T0 + 5_000), getCall(T0 + 5_000, "arn:orphan"), stopCall(T0 + 5_000, "arn:orphan"),
    listSessionsCall(T0 + 5_000, "page-1"), createCall(T0 + 5_000, 2),
  ]);
  assert.deepEqual([...h.block.registry.sessions.keys()], ["arn:orphan", "arn:session:2"]);
  assert.deepStrictEqual(h.emitted, [
    openedEvent(T0 + 5_000, "arn:orphan", nameOf(1), "discovered", NO_DEVICE_INFO),
    openedEvent(T0 + 5_000, "arn:session:2", nameOf(2), "created", DEVICE_A_INFO),
  ]);
  assert.deepStrictEqual(h.logs, [logUnknown(1, "Error: socket hang up"), logFound("arn:orphan")]);
});

test("按名核对：待核集为空时不列举即返回，不依赖调用方先判断待核集（获取期与终结两种调用形态都如此）；有待核名字时照常列举", async () => {
  const h = setup();
  await h.clock.run(h.block.reconcile({ deadline: null, outer: h.budget.signal }));
  await h.clock.run(h.block.reconcile({ deadline: h.clock.t + 5_000, outer: null }));
  assert.deepStrictEqual(h.farm.calls, []);
  // 对照：记下一个待核名字之后照常列举，首页即分页结束；没命中的名字保留待核
  const name1 = encode(RUN_ID, SCOPE_ID, 1);
  h.block.markPending(name1, 1, "建立远程访问会话的请求没有得到完整的回应", "");
  await h.clock.run(h.block.reconcile({ deadline: null, outer: h.budget.signal }));
  assert.deepStrictEqual(h.farm.calls, [listSessionsCall(T0)]);
  assert.deepEqual([...h.block.registry.pending.keys()], [nameOf(1)]);
  // 只有记下待核时的那一行（说明与原因是这条用例给的）；列举为空不另记
  assert.deepStrictEqual(h.logs, [
    `worker: 建立远程访问会话的请求没有得到完整的回应（会话名 ${nameOf(1)}），会话是否已建立未知，之后按会话名核对`,
  ]);
});

// ---- 获取期按名找回的孤儿会话：找回即按 Stop 规则停止，不等到终结 ----

/** 第一次 Create 连接中断、之后的 Create 成功；重试前的按名核对在首页找回第一次尝试建立的会话 arn:orphan。 */
function orphanSetup(opts: Parameters<typeof setup>[2] = {}) {
  const h = setup(undefined, undefined, opts);
  const name1 = encode(RUN_ID, SCOPE_ID, 1);
  let n = 0;
  h.farm.createImpl = async (input) => {
    n += 1;
    if (n === 1) throw connectionReset();
    return { arn: "arn:session:2", name: input.name, status: "PENDING" };
  };
  h.farm.sessionPages = [[{ arn: "arn:orphan", name: name1, status: "PENDING" }]];
  return { ...h, name1 };
}

/** orphanSetup 的获取经过的调用：第一次 Create 连接中断，退避 5 秒后按名列举、找回 arn:orphan，中间是处理它的 Get / Stop。 */
const orphanCalls = (...handling: Call[]): Call[] => [
  createCall(T0, 1), listSessionsCall(T0 + 5_000), ...handling, createCall(T0 + 5_000, 2),
];
const ORPHAN_OPENED = openedEvent(T0 + 5_000, "arn:orphan", nameOf(1), "discovered", NO_DEVICE_INFO);
const SESSION_2_OPENED = openedEvent(T0 + 5_000, "arn:session:2", nameOf(2), "created", DEVICE_A_INFO);

test("获取期找回的孤儿会话：session_opened(discovered) 写出之后即按 Stop 规则先 Get，仍在排队即发一次 Stop，返回体为 STOPPING 即确认，然后才发下一次 Create", async () => {
  const h = orphanSetup();
  h.farm.getImpl = async (arn) => ({ arn, status: arn === "arn:orphan" ? "PENDING_CONCURRENCY" : "RUNNING" });
  let emittedAtStop: Record<string, unknown>[] = [];
  h.farm.stopImpl = async (arn) => {
    emittedAtStop = [...h.emitted];
    return { arn, status: "STOPPING", deviceMinutes: { total: 0.2, metered: 0.2, unmetered: 0 } };
  };
  const got = await h.clock.run(h.block.create(CHOICE, h.budget));
  assert.deepStrictEqual(got, createdOk("arn:session:2", 2, T0 + 5_000));
  assert.deepStrictEqual(h.farm.calls, orphanCalls(getCall(T0 + 5_000, "arn:orphan"), stopCall(T0 + 5_000, "arn:orphan")));
  assert.deepStrictEqual(emittedAtStop, [ORPHAN_OPENED]);             // Stop 发出时 session_opened(discovered) 已写出
  const orphan = h.block.registry.sessions.get("arn:orphan")!;
  assert.equal(orphan.stopSentAt, T0 + 5_000);
  assert.equal(orphan.confirmedAt, T0 + 5_000);                       // Stop 的返回体是 STOPPING，返回即确认
  assert.deepEqual(orphan.providerMinutes, { total: 0.2, metered: 0.2, unmetered: 0 });
  // 孤儿仍在待清理集（session_closed 归终结），执行所用的是新建的会话；获取期不发 session_closed
  assert.deepEqual([...h.block.registry.sessions.keys()], ["arn:orphan", "arn:session:2"]);
  assert.equal(h.block.registry.current?.arn, "arn:session:2");
  assert.deepStrictEqual(h.emitted, [ORPHAN_OPENED, SESSION_2_OPENED]);
  // 列举、Get 与 Stop 接获取预算的信号：预算中止即以预算的中止原因随之中止；Create 只接它自己的单次超时，不随预算中止。
  // 逐次调用比 [是否已中止, 中止原因是不是预算的那一个]
  const reason = new Error("在等待时间内没有拿到可用设备");
  h.budget.abort(reason);
  assert.deepStrictEqual(h.farm.signals.map((s) => [s.aborted, s.reason === reason]), [
    [false, false], [true, true], [true, true], [true, true], [false, false],
  ]);
  assert.deepStrictEqual(h.logs, [logUnknown(1, "Error: socket hang up"), logFound("arn:orphan")]);
});

test("session_opened 写出失败不中断获取：Create 照常返回会话、找回的会话照常按 Stop 规则停止；登记记下有会话事件没能写出，日志写明退出码将为 1 与核对用的会话名", async () => {
  for (const origin of ["created", "discovered"] as const) {
    const h = orphanSetup({ emitFails: (e) => e.origin === origin });
    assert.equal(h.block.registry.sessionEventLost, false, origin);
    const got = await h.clock.run(h.block.create(CHOICE, h.budget));
    assert.deepStrictEqual(got, createdOk("arn:session:2", 2, T0 + 5_000), origin);
    assert.deepStrictEqual(h.farm.calls, orphanCalls(getCall(T0 + 5_000, "arn:orphan"), stopCall(T0 + 5_000, "arn:orphan")), origin);
    assert.deepStrictEqual(h.emitted, [origin === "created" ? ORPHAN_OPENED : SESSION_2_OPENED], origin);
    assert.equal(h.block.registry.sessionEventLost, true, origin);
    const name = origin === "created" ? nameOf(2) : nameOf(1);
    assert.deepStrictEqual(h.logs, [
      logUnknown(1, "Error: socket hang up"),
      logFound("arn:orphan"),
      `worker: 会话事件 session_opened 未能发出（退出码将为 1），需要时请在设备控制台按会话名 ${name} 核对：Error: socket hang up`,
    ], origin);
  }
});

test("获取期找回的孤儿会话：session_opened 写出后即开始按 Stop 规则处理，与剩余分页并行——下一页延迟返回时，对首页会话的 Get / Stop 在它返回之前已发出，下一次 Create 等分页扫完才发出", async () => {
  const h = setup();
  const name1 = encode(RUN_ID, SCOPE_ID, 1);
  let n = 0;
  h.farm.createImpl = async (input) => {
    n += 1;
    if (n === 1) throw connectionReset();
    return { arn: "arn:session:2", name: input.name, status: "PENDING" };
  };
  const nextPageDelayMs = 9_000;                                        // 在单次列举的 10 秒上界之内
  h.farm.listSessionsImpl = ({ nextToken }, signal) => nextToken === undefined
    ? Promise.resolve({ remoteAccessSessions: [{ arn: "arn:orphan", name: name1, status: "RUNNING" }], nextToken: "page-1" })
    : h.clock.timers.sleep(nextPageDelayMs, signal).then(() => ({ remoteAccessSessions: [] }));
  const got = await h.clock.run(h.block.create(CHOICE, h.budget));
  assert.deepStrictEqual(got, createdOk("arn:session:2", 2, T0 + 14_000));
  // 首页的 session_opened 写出即发 Get 与 Stop，不等下一页；下一页 9 秒后才返回，分页扫完才发下一次 Create
  assert.deepStrictEqual(h.farm.calls, [
    createCall(T0, 1), listSessionsCall(T0 + 5_000), getCall(T0 + 5_000, "arn:orphan"), stopCall(T0 + 5_000, "arn:orphan"),
    listSessionsCall(T0 + 5_000, "page-1"), createCall(T0 + 14_000, 2),
  ]);
  assert.equal(h.block.registry.sessions.get("arn:orphan")!.confirmedAt, T0 + 5_000);  // Stop 的返回体是 STOPPING，返回即确认
  assert.deepStrictEqual(h.logs, [logUnknown(1, "Error: socket hang up"), logFound("arn:orphan")]);
});

test("获取期找回的孤儿会话：事件出口写入变慢时，Get 在这个会话的 session_opened 写完之后才发出", async () => {
  const h = orphanSetup({ emitDelayMs: (e) => (e.origin === "discovered" ? 1_500 : 0) });
  await h.clock.run(h.block.create(CHOICE, h.budget));
  // session_opened(discovered) 在列举之后 1.5 秒写完，Get 在那一刻发出
  assert.deepStrictEqual(h.emitted, [
    openedEvent(T0 + 6_500, "arn:orphan", nameOf(1), "discovered", NO_DEVICE_INFO),
    openedEvent(T0 + 6_500, "arn:session:2", nameOf(2), "created", DEVICE_A_INFO),
  ]);
  assert.deepStrictEqual(h.farm.calls, [
    createCall(T0, 1), listSessionsCall(T0 + 5_000), getCall(T0 + 6_500, "arn:orphan"), stopCall(T0 + 6_500, "arn:orphan"),
    createCall(T0 + 6_500, 2),
  ]);
  assert.deepStrictEqual(h.logs, [logUnknown(1, "Error: socket hang up"), logFound("arn:orphan")]);
});

test("获取期找回的孤儿会话：同一页找回两个会话时各自在自己的 session_opened 写出后即开始处理，不等同页其余会话的事件写完", async () => {
  const h = setup(undefined, undefined, { emitDelayMs: (e) => (e.sessionId === "arn:slow" ? 3_000 : 0) });
  const name1 = encode(RUN_ID, SCOPE_ID, 1);
  let n = 0;
  h.farm.createImpl = async (input) => {
    n += 1;
    if (n === 1) throw connectionReset();
    return { arn: "arn:session:2", name: input.name, status: "PENDING" };
  };
  h.farm.sessionPages = [[{ arn: "arn:fast", name: name1, status: "RUNNING" }, { arn: "arn:slow", name: name1, status: "RUNNING" }]];
  await h.clock.run(h.block.create(CHOICE, h.budget));
  // arn:fast 的事件即时写完、随即处理；arn:slow 的事件 3 秒后才写完，它的 Get 在那一刻发出
  assert.deepStrictEqual(h.emitted, [
    openedEvent(T0 + 5_000, "arn:fast", nameOf(1), "discovered", NO_DEVICE_INFO),
    openedEvent(T0 + 8_000, "arn:slow", nameOf(1), "discovered", NO_DEVICE_INFO),
    openedEvent(T0 + 8_000, "arn:session:2", nameOf(2), "created", DEVICE_A_INFO),
  ]);
  assert.deepStrictEqual(h.farm.calls, [
    createCall(T0, 1), listSessionsCall(T0 + 5_000), getCall(T0 + 5_000, "arn:fast"), stopCall(T0 + 5_000, "arn:fast"),
    getCall(T0 + 8_000, "arn:slow"), stopCall(T0 + 8_000, "arn:slow"), createCall(T0 + 8_000, 2),
  ]);
  assert.deepStrictEqual(h.logs, [logUnknown(1, "Error: socket hang up"), logFound("arn:fast"), logFound("arn:slow")]);
});

test("获取期找回的孤儿会话：分页扫完时停止还没处理完，下一次 Create 等它处理完才发出", async () => {
  const h = orphanSetup();
  const getDelayMs = 5_000;
  h.farm.getImpl = (arn, signal) => arn === "arn:orphan"
    ? h.clock.timers.sleep(getDelayMs, signal).then(() => ({ arn, status: "RUNNING" }))
    : Promise.resolve({ arn, status: "RUNNING" });
  await h.clock.run(h.block.create(CHOICE, h.budget));
  // Get 要 5 秒才返回，Stop 随后发出，下一次 Create 等到这时
  assert.deepStrictEqual(h.farm.calls, [
    createCall(T0, 1), listSessionsCall(T0 + 5_000), getCall(T0 + 5_000, "arn:orphan"), stopCall(T0 + 10_000, "arn:orphan"),
    createCall(T0 + 10_000, 2),
  ]);
  assert.deepStrictEqual(h.logs, [logUnknown(1, "Error: socket hang up"), logFound("arn:orphan")]);
});

test("获取期找回的孤儿会话：Get 已是 STOPPING / COMPLETED 即确认，不发 Stop", async () => {
  for (const status of ["STOPPING", "COMPLETED"] as const) {
    const h = orphanSetup();
    h.farm.getImpl = async (arn) => ({ arn, status, deviceMinutes: { total: 1 } });
    await h.clock.run(h.block.create(CHOICE, h.budget));
    assert.deepStrictEqual(h.farm.calls, orphanCalls(getCall(T0 + 5_000, "arn:orphan")), status);
    const orphan = h.block.registry.sessions.get("arn:orphan")!;
    assert.equal(orphan.confirmedAt, T0 + 5_000, status);  // Get 返回即确认
    assert.equal(orphan.stopSentAt, null, status);
    assert.deepEqual(orphan.providerMinutes, { total: 1 }, status);
    assert.deepStrictEqual(h.logs, [logUnknown(1, "Error: socket hang up"), logFound("arn:orphan")], status);
  }
});

test("获取期找回的孤儿会话：Stop 报错或返回体不是 STOPPING / COMPLETED 时补查一次 Get；补查仍未停止即留给收尾，不重试 Stop", async () => {
  const stopFailedLog = "worker: 停止按名找回的远程访问会话 arn:orphan 时出错，补查一次状态：InternalServiceException: InternalServiceException";
  const stops: Array<[() => Promise<RemoteAccessSession>, string[]]> = [
    [async () => { throw sdkError("InternalServiceException", 500); }, [stopFailedLog]],
    [async () => ({ status: "RUNNING" }), []],
  ];
  for (const [stop, stopLogs] of stops) {
    const h = orphanSetup();
    h.farm.stopImpl = stop;
    const got = await h.clock.run(h.block.create(CHOICE, h.budget));
    assert.deepStrictEqual(got, createdOk("arn:session:2", 2, T0 + 5_000));
    assert.deepStrictEqual(h.farm.calls, orphanCalls(
      getCall(T0 + 5_000, "arn:orphan"), stopCall(T0 + 5_000, "arn:orphan"), getCall(T0 + 5_000, "arn:orphan"),
    ));
    const orphan = h.block.registry.sessions.get("arn:orphan")!;
    assert.equal(orphan.stopSentAt, T0 + 5_000);
    assert.equal(orphan.confirmedAt, null);
    assert.deepStrictEqual(h.logs, [
      logUnknown(1, "Error: socket hang up"), logFound("arn:orphan"), ...stopLogs,
      "worker: 按名找回的远程访问会话 arn:orphan 还没有确认停止，收尾时会再核对一次",
    ]);
  }
});

test("获取期找回的孤儿会话：不重复 Stop——之后的重试再按名核对时，已找回的会话即使又被列出也不再 Get / Stop、不再发 session_opened", async () => {
  const h = setup();
  const name1 = encode(RUN_ID, SCOPE_ID, 1);
  let n = 0;
  h.farm.createImpl = async (input) => {
    n += 1;
    if (n <= 2) throw connectionReset();
    return { arn: "arn:session:3", name: input.name, status: "PENDING" };
  };
  h.farm.sessionPages = [[{ arn: "arn:orphan1", name: name1, status: "RUNNING" }]];    // 两次核对都列出它
  const got = await h.clock.run(h.block.create(CHOICE, h.budget));
  assert.deepStrictEqual(got, createdOk("arn:session:3", 3, T0 + 15_000));
  // 第二次按名核对又列出 arn:orphan1，不再对它发 Get / Stop
  assert.deepStrictEqual(h.farm.calls, [
    createCall(T0, 1), listSessionsCall(T0 + 5_000), getCall(T0 + 5_000, "arn:orphan1"), stopCall(T0 + 5_000, "arn:orphan1"),
    createCall(T0 + 5_000, 2), listSessionsCall(T0 + 15_000), createCall(T0 + 15_000, 3),
  ]);
  assert.deepEqual([...h.block.registry.pending.keys()], [nameOf(2)]);
  assert.deepStrictEqual(h.emitted, [
    openedEvent(T0 + 5_000, "arn:orphan1", nameOf(1), "discovered", NO_DEVICE_INFO),
    openedEvent(T0 + 15_000, "arn:session:3", nameOf(3), "created", DEVICE_A_INFO),
  ]);
  // 第二次核对又列出 arn:orphan1 时不再记「找到了」
  assert.deepStrictEqual(h.logs, [
    logUnknown(1, "Error: socket hang up"), logFound("arn:orphan1"), logUnknown(2, "Error: socket hang up"),
  ]);
});

test("获取期找回的孤儿会话：处理中获取预算中止（到期或进入终结）即停——在途的 Get 随之中止，不再发 Stop，会话留在待清理集交给终结", async () => {
  const h = orphanSetup();
  h.farm.getImpl = (_arn, signal) => { h.budget.abort(); return hang(signal); };
  assert.deepStrictEqual(await rejected(h.clock.run(h.block.create(CHOICE, h.budget))), plainError(BUDGET_SPENT));
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), listSessionsCall(T0 + 5_000), getCall(T0 + 5_000, "arn:orphan")]);
  const orphan = h.block.registry.sessions.get("arn:orphan")!;
  assert.equal(orphan.stopSentAt, null);
  assert.equal(orphan.confirmedAt, null);
  // 交给终结之后不再记「还没有确认停止」
  assert.deepStrictEqual(h.logs, [logUnknown(1, "Error: socket hang up"), logFound("arn:orphan")]);
});

test("获取期按名核对：本页 session_opened 写出期间获取预算中止，写完之后不再列举下一页，中止原因原样抛给调用方，找回的会话不再 Get / Stop、留在待清理集交给终结", async () => {
  let markWriting: () => void = () => {};
  const writing = new Promise<void>((resolve) => { markWriting = resolve; });
  const h = setup(undefined, undefined, {
    emitDelayMs: (e) => { if (e.origin !== "discovered") return 0; markWriting(); return 3_000; },
  });
  const name1 = encode(RUN_ID, SCOPE_ID, 1);
  h.farm.createImpl = async () => { throw connectionReset(); };
  h.farm.sessionPages = [[{ arn: "arn:orphan", name: name1, status: "RUNNING" }], []];
  const creating = h.block.create(CHOICE, h.budget);
  await h.clock.run(writing);
  const reason = new Error("在等待时间内没有拿到可用设备");
  h.budget.abort(reason);
  await assert.rejects(h.clock.run(creating), (e: unknown) => e === reason);
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), listSessionsCall(T0 + 5_000)]);
  assert.deepEqual([...h.block.registry.sessions.keys()], ["arn:orphan"]);
  assert.deepStrictEqual(h.emitted, [openedEvent(T0 + 8_000, "arn:orphan", nameOf(1), "discovered", NO_DEVICE_INFO)]);
  assert.deepStrictEqual(h.logs, [logUnknown(1, "Error: socket hang up"), logFound("arn:orphan")]);
});

test("Create：返回了却没带会话 ARN 时记为待核，并写一行日志说明原因与会话名", async () => {
  const h = setup();
  let n = 0;
  h.farm.createImpl = async (input) => {
    n += 1;
    return n === 1 ? { status: "PENDING" } : { arn: "arn:session:2", name: input.name, status: "PENDING" };
  };
  await h.clock.run(h.block.create(CHOICE, h.budget));
  assert.deepEqual([...h.block.registry.pending.keys()], [nameOf(1)]);
  assert.deepStrictEqual(h.logs, [
    `worker: 建立远程访问会话的请求返回了，但没有带会话 ARN（会话名 ${nameOf(1)}），会话是否已建立未知，之后按会话名核对`,
  ]);
});

test("Create：指定 ARN 被同步拒绝（非限流的 4xx）记 precheck_failed；按条件选出的设备被拒则报错交接缝归类", async () => {
  const fixed = setup({ deviceArn: "arn:aws:devicefarm:us-west-2::device:GONE" });
  fixed.farm.createImpl = async () => { throw sdkError("ArgumentException", 400, "Invalid device"); };
  const choice = { deviceArn: "arn:aws:devicefarm:us-west-2::device:GONE", model: null, osVersion: null };
  const got = await fixed.clock.run(fixed.block.create(choice, fixed.budget));
  assert.deepStrictEqual(got, {
    ok: false,
    termination: {
      errorType: "precheck_failed",
      message: "Device Farm 拒绝为指定的设备建立远程访问会话：ArgumentException: Invalid device；" +
        "请确认设备 ARN 正确、这台设备仍在设备池里并支持远程访问，或换一台设备后重试",
    },
  });
  assert.deepStrictEqual(fixed.farm.calls, [createCall(T0, 1, "arn:aws:devicefarm:us-west-2::device:GONE")]);
  assert.deepStrictEqual(fixed.emitted, []);
  assert.deepStrictEqual(fixed.logs, []);  // 明确的拒绝不记为待核，也不记「被限流」

  const filtered = setup();
  filtered.farm.createImpl = async () => { throw sdkError("NotEligibleException", 400, "not eligible"); };
  assert.deepStrictEqual(await rejected(filtered.clock.run(filtered.block.create(CHOICE, filtered.budget))), plainError(
    "Device Farm 拒绝建立远程访问会话：NotEligibleException: not eligible；若是权限或凭证问题，请核对运行凭证对这个 Device Farm 项目的权限",
  ));
  assert.deepStrictEqual(filtered.logs, []);
});

test("Create：指定 ARN 时权限或凭证类的拒绝不归 precheck_failed（不是设备被拒），报错交接缝归类并提示核对权限", async () => {
  const hint = "；若是权限或凭证问题，请核对运行凭证对这个 Device Farm 项目的权限";
  const errors: Array<[Error, string]> = [
    [
      sdkError("AccessDeniedException", 400, "not authorized to perform devicefarm:CreateRemoteAccessSession"),
      `Device Farm 拒绝建立远程访问会话：AccessDeniedException: not authorized to perform devicefarm:CreateRemoteAccessSession${hint}`,
    ],
    [
      Object.assign(new Error("Could not load credentials from any providers"), { name: "CredentialsProviderError" }),
      `Device Farm 拒绝建立远程访问会话：CredentialsProviderError: Could not load credentials from any providers${hint}`,
    ],
  ];
  for (const [error, message] of errors) {
    const h = setup({ deviceArn: "arn:aws:devicefarm:us-west-2::device:FIXED" });
    h.farm.createImpl = async () => { throw error; };
    const choice = { deviceArn: "arn:aws:devicefarm:us-west-2::device:FIXED", model: null, osVersion: null };
    assert.deepStrictEqual(await rejected(h.clock.run(h.block.create(choice, h.budget))), plainError(message));
    assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1, "arn:aws:devicefarm:us-west-2::device:FIXED")], error.name);
    assert.deepStrictEqual(h.logs, [], error.name);
  }
});

test("指定 ARN 被拒的消息不说设备来自配置文件（ARN 也可能来自命令行选项）", () => {
  assert.equal(
    deviceArnRejectedMessage("Invalid device"),
    "Device Farm 拒绝为指定的设备建立远程访问会话：Invalid device；请确认设备 ARN 正确、这台设备仍在设备池里并支持远程访问，或换一台设备后重试",
  );
});

test("Create：直接给 ARN 时 session_opened.device 的机型与系统版本取 Create 返回的设备描述", async () => {
  const h = setup({ deviceArn: "arn:aws:devicefarm:us-west-2::device:FIXED" });
  h.farm.createImpl = async (input) => ({ arn: "arn:session:1", name: input.name, status: "PENDING", device: { model: "Pixel 8", os: "14" } });
  const got = await h.clock.run(h.block.create({ deviceArn: "arn:aws:devicefarm:us-west-2::device:FIXED", model: null, osVersion: null }, h.budget));
  const device = { platform: "ios", model: "Pixel 8", osVersion: "14", unit: null };
  assert.deepStrictEqual(got, createdOk("arn:session:1", 1, T0, device));
  assert.deepStrictEqual(h.emitted, [openedEvent(T0, "arn:session:1", nameOf(1), "created", device)]);
  assert.deepStrictEqual(h.logs, []);
});

test("Create：直接给 ARN 时 session_opened.device 的机型先取 Create 返回的设备描述里的机型（model），没有机型时取设备名（name）", async () => {
  const cases: [string, { model?: string; name: string; os: string }, string][] = [
    ["两项都有且不同", { model: "Pixel 8", name: "Google Pixel 8 Pro", os: "14" }, "Pixel 8"],
    ["只有设备名", { name: "Google Pixel 8 Pro", os: "14" }, "Google Pixel 8 Pro"],
  ];
  for (const [what, returned, model] of cases) {
    const h = setup({ deviceArn: "arn:aws:devicefarm:us-west-2::device:FIXED" });
    h.farm.createImpl = async (input) => ({ arn: "arn:session:1", name: input.name, status: "PENDING", device: returned });
    const got = await h.clock.run(h.block.create({ deviceArn: "arn:aws:devicefarm:us-west-2::device:FIXED", model: null, osVersion: null }, h.budget));
    const device = { platform: "ios", model, osVersion: "14", unit: null };
    assert.deepStrictEqual(got, createdOk("arn:session:1", 1, T0, device), what);
    assert.deepStrictEqual(h.emitted, [openedEvent(T0, "arn:session:1", nameOf(1), "created", device)], what);
    assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1, "arn:aws:devicefarm:us-west-2::device:FIXED")], what);
    assert.deepStrictEqual(h.logs, [], what);
  }
});

test("Create：按条件选出的设备与 Create 返回的设备描述给出不同的机型与系统版本时，session_opened.device 取选中设备的两项", async () => {
  const h = setup();
  h.farm.createImpl = async (input) => ({
    arn: "arn:session:1", name: input.name, status: "PENDING", device: { model: "iPhone 15", name: "Apple iPhone 15 Pro", os: "17.5" },
  });
  const got = await h.clock.run(h.block.create(CHOICE, h.budget));
  assert.deepStrictEqual(got, createdOk("arn:session:1", 1, T0, DEVICE_A_INFO));
  assert.deepStrictEqual(h.emitted, [openedEvent(T0, "arn:session:1", nameOf(1), "created", DEVICE_A_INFO)]);
  assert.deepStrictEqual(h.logs, []);
});

test("Create：重试等待中预算中止即停，不再发新的 Create", async () => {
  const h = setup();
  h.farm.createImpl = async () => { throw sdkError("ThrottlingException", 429); };
  const pending = h.block.create(CHOICE, h.budget);
  await settle();
  h.budget.abort();
  assert.deepStrictEqual(await rejected(h.clock.run(pending)), plainError(BUDGET_SPENT));
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1)]);
  assert.deepStrictEqual(h.logs, [logThrottled("ThrottlingException: ThrottlingException")]);
});

// ---- 等到 RUNNING、查状态、换台 ----

test("waitRunning：排队与准备中继续等，RUNNING 且端点可用才返回，设备单元取 instanceArn；查询偶发失败不中断等待", async () => {
  const h = setup();
  const created = await h.clock.run(h.block.create(CHOICE, h.budget));
  assert.ok(created.ok);
  if (!created.ok) return;
  const endpoint = "https://devicefarm-interactive-global.us-west-2.api.aws/remote-endpoint/TOKEN";
  const replies: Array<RemoteAccessSession | Error> = [
    { status: "PENDING_CONCURRENCY" },
    sdkError("InternalServiceException", 500),
    sdkError("ServiceUnavailableException", 503),                          // 查询收到 5xx 照常重试，只有 Create 把 5xx 归结果未知
    { status: "PREPARING" },
    { status: "RUNNING" },                                                    // 端点还没出现
    { status: "RUNNING", endpoints: { remoteDriverEndpoint: endpoint }, instanceArn: "arn:unit:7" },
  ];
  h.farm.getImpl = async () => { const r = replies.shift()!; if (r instanceof Error) throw r; return r; };
  const got = await h.clock.run(h.block.waitRunning(created.value, h.budget));
  assert.deepEqual(got, { ok: true, value: { endpoint, unit: "arn:unit:7" } });
  // 每 2 秒查一次，共六次
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), ...[0, 2_000, 4_000, 6_000, 8_000, 10_000].map((t) => getCall(T0 + t, SESSION_1))]);
  assert.deepStrictEqual(h.logs, []);  // 偶发的查询失败照常重试，不记日志
});

test("waitRunning：就绪之前读到 STOPPING / COMPLETED 即按会话丢失终止——消息用准备阶段那句，状态与 Device Farm 的说明只进 worker 日志，不再查询、不发 Stop，在会话登记里记下确认的时刻与设备分钟", async () => {
  for (const status of ["STOPPING", "COMPLETED"] as const) {
    const h = setup();
    const created = await h.clock.run(h.block.create(CHOICE, h.budget));
    assert.ok(created.ok);
    if (!created.ok) return;
    const minutes = { total: 0.4, metered: 0.4, unmetered: 0 };
    h.farm.getImpl = (_arn, signal) => h.clock.timers.sleep(700, signal)
      .then(() => ({ status, result: "ERRORED", message: "device setup failed", deviceMinutes: minutes }));
    const got = await h.clock.run(h.block.waitRunning(created.value, h.budget));
    assert.deepEqual(got, { ok: false, termination: { errorType: "session_lost", message: LOST_BEFORE_START_MESSAGE } }, status);
    // 查一次即停，已是停止状态，Stop 规则不发 Stop
    assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), getCall(T0, SESSION_1)], status);
    // 确认与设备分钟记在登记里，释放阶段据此不再查询（session_closed 仍归终结）
    const tracked = h.block.registry.sessions.get(created.value.arn)!;
    assert.equal(tracked.confirmedAt, T0 + 700, status);
    assert.equal(tracked.stopSentAt, null, status);
    assert.deepEqual(tracked.providerMinutes, minutes, status);
    assert.deepStrictEqual(h.emitted, [openedEvent(T0, SESSION_1, nameOf(1), "created", DEVICE_A_INFO)], status);
    assert.deepStrictEqual(h.logs, [`worker: 远程访问会话 ${SESSION_1} 在就绪之前就结束了（状态 ${status}，结果 ERRORED：device setup failed）`], status);
  }
});

test("waitRunning：就绪之前读到 COMPLETED 且 result 为 SKIPPED / FAILED 即服务商没有安排设备——归 precheck_failed、消息带服务端说明；确认与设备分钟照样记进登记、不发 Stop；STOPPING 时不论 result 都仍按会话丢失", async () => {
  const reason = "Unable to schedule your run. Please make sure you have purchased unmetered device slots";
  const minutes = { total: 0, metered: 0, unmetered: 0 };
  for (const result of ["SKIPPED", "FAILED"] as const) {
    const h = setup();
    const created = await h.clock.run(h.block.create(CHOICE, h.budget));
    assert.ok(created.ok);
    if (!created.ok) return;
    h.farm.getImpl = (_arn, signal) => h.clock.timers.sleep(300, signal)
      .then(() => ({ status: "COMPLETED", result, message: reason, deviceMinutes: minutes }));
    const got = await h.clock.run(h.block.waitRunning(created.value, h.budget));
    assert.deepEqual(got, {
      ok: false,
      termination: {
        errorType: "precheck_failed",
        message: `Device Farm 没有安排设备就结束了会话：${reason}；请按说明核对配置（不计量方式需要账号里有对应平台的不计量设备槽位）与设备可用性，然后重新运行`,
      },
    }, result);
    assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), getCall(T0, SESSION_1)], result);
    const tracked = h.block.registry.sessions.get(created.value.arn)!;
    assert.equal(tracked.confirmedAt, T0 + 300, result);
    assert.deepEqual(tracked.providerMinutes, minutes, result);
    assert.deepStrictEqual(h.logs, [`worker: 远程访问会话 ${SESSION_1} 在就绪之前就结束了（状态 COMPLETED，结果 ${result}：${reason}）`], result);
  }
  // 还在 STOPPING：结果字段再像「没有安排」也不算，服务商还没给出最终结论，仍按会话丢失那句
  for (const result of ["SKIPPED", "FAILED"] as const) {
    const h = setup();
    const created = await h.clock.run(h.block.create(CHOICE, h.budget));
    assert.ok(created.ok);
    if (!created.ok) return;
    h.farm.getImpl = (_arn, signal) => h.clock.timers.sleep(300, signal).then(() => ({ status: "STOPPING", result, message: reason }));
    const got = await h.clock.run(h.block.waitRunning(created.value, h.budget));
    assert.deepEqual(got, { ok: false, termination: { errorType: "session_lost", message: LOST_BEFORE_START_MESSAGE } }, `STOPPING+${result}`);
    assert.deepStrictEqual(h.logs, [`worker: 远程访问会话 ${SESSION_1} 在就绪之前就结束了（状态 STOPPING，结果 ${result}：${reason}）`], `STOPPING+${result}`);
  }
});

test("waitRunning：预算中止即停（停止信号穿透查询之间的等待）", async () => {
  const h = setup();
  const created = await h.clock.run(h.block.create(CHOICE, h.budget));
  assert.ok(created.ok);
  if (!created.ok) return;
  h.farm.getImpl = async () => ({ status: "PENDING_CONCURRENCY" });
  const pending = h.block.waitRunning(created.value, h.budget);
  await settle();
  h.budget.abort();
  assert.deepStrictEqual(await rejected(h.clock.run(pending)), plainError(BUDGET_SPENT));
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), getCall(T0, SESSION_1)]);
  assert.deepStrictEqual(h.logs, []);
});

test("status：返回 Get 的状态值，请求带 10 秒超时；查询失败返回 null", async () => {
  const h = setup();
  h.farm.getImpl = async () => ({ status: "STOPPING" });
  assert.equal(await h.clock.run(h.block.status("arn:session:1")), "STOPPING");
  h.farm.getImpl = (_arn, signal) => hang(signal);
  const started = h.clock.t;
  assert.equal(await h.clock.run(h.block.status("arn:session:1")), null);
  assert.equal(h.clock.t - started, 10_000);
  assert.deepStrictEqual(h.logs, []);  // 查询失败只交回 null，不记日志
});

test("换台：被替换的会话按 Stop 规则先 Get，仍在运行即发一次 Stop（3 秒超时）、出错补查一次 Get，不重试、不等到确认；再按同一规则重新解析与 Create，两个会话都留在待清理集", async () => {
  const h = setup();
  h.farm.devicePages = [[dev("A", "18.6", "AVAILABLE")]];
  const choice1 = await h.clock.run(h.block.resolve(h.budget));
  assert.ok(choice1.ok);
  if (!choice1.ok) return;
  const first = await h.clock.run(h.block.create(choice1.value, h.budget));
  assert.ok(first.ok);
  if (!first.ok) return;
  h.farm.stopImpl = (_arn, signal) => hang(signal);
  const retireAt = h.clock.t;
  await h.clock.run(h.block.retire(first.value.arn));
  assert.equal(h.clock.t - retireAt, 3_000);
  const choice2 = await h.clock.run(h.block.resolve(h.budget));
  assert.ok(choice2.ok);
  if (!choice2.ok) return;
  const second = await h.clock.run(h.block.create(choice2.value, h.budget));
  const session2 = "arn:aws:devicefarm:us-west-2:123456789012:session:p/r/00002";
  assert.deepStrictEqual(second, createdOk(session2, 2, T0 + 3_000));
  // Stop 等满 3 秒的超时，补查一次 Get，之后重新解析与 Create
  assert.deepStrictEqual(h.farm.calls, [
    listDevicesCall(T0), createCall(T0, 1), getCall(T0, SESSION_1), stopCall(T0, SESSION_1), getCall(T0 + 3_000, SESSION_1),
    listDevicesCall(T0 + 3_000), createCall(T0 + 3_000, 2),
  ]);
  assert.deepEqual([...h.block.registry.sessions.keys()], [SESSION_1, session2]);
  assert.equal(h.block.registry.sessions.get(first.value.arn)!.stopSentAt, retireAt);
  assert.equal(h.block.registry.sessions.get(first.value.arn)!.confirmedAt, null);
  assert.equal(h.block.registry.current?.arn, session2);
  assert.deepStrictEqual(h.logs, [
    `worker: 停止被替换的远程访问会话 ${SESSION_1} 时出错，补查一次状态：TimeoutError: The operation was aborted due to timeout`,
    `worker: 被替换的远程访问会话 ${SESSION_1} 还没有确认停止，收尾时会再核对一次`,
  ]);
});

test("换台：Get 读到 STOPPING / COMPLETED 即确认，不发 Stop", async () => {
  for (const status of ["STOPPING", "COMPLETED"] as const) {
    const h = setup();
    const first = await h.clock.run(h.block.create(CHOICE, h.budget));
    assert.ok(first.ok);
    if (!first.ok) return;
    h.farm.getImpl = async (arn) => ({ arn, status, deviceMinutes: { total: 1.5 } });
    await h.clock.run(h.block.retire(first.value.arn));
    assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), getCall(T0, SESSION_1)], status);
    const tracked = h.block.registry.sessions.get(first.value.arn)!;
    assert.equal(tracked.confirmedAt, T0, status);  // Get 返回即确认
    assert.equal(tracked.stopSentAt, null, status);
    assert.deepEqual(tracked.providerMinutes, { total: 1.5 }, status);
    assert.deepStrictEqual(h.logs, [], status);
  }
});

test("换台：Get 失败时照常发 Stop，Stop 的返回体已是 STOPPING 即确认、不再补查（确认只认状态）", async () => {
  const h = setup();
  const first = await h.clock.run(h.block.create(CHOICE, h.budget));
  assert.ok(first.ok);
  if (!first.ok) return;
  h.farm.getImpl = (_arn, signal) => hang(signal);
  h.farm.stopImpl = async (arn) => ({ arn, status: "STOPPING" });
  await h.clock.run(h.block.retire(first.value.arn));
  // Get 等满 10 秒的单次超时，随后发 Stop
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), getCall(T0, SESSION_1), stopCall(T0 + 10_000, SESSION_1)]);
  // Stop 的返回体是 STOPPING，返回即确认
  assert.equal(h.block.registry.sessions.get(first.value.arn)!.confirmedAt, T0 + 10_000);
  assert.deepStrictEqual(h.logs, []);  // Get 失败不记日志，照常发 Stop
});

test("换台：Get 读到运行中的状态即发 Stop，返回体为 STOPPING 时确认", async () => {
  const h = setup();
  const first = await h.clock.run(h.block.create(CHOICE, h.budget));
  assert.ok(first.ok);
  if (!first.ok) return;
  h.farm.stopImpl = async (arn) => ({ arn, status: "STOPPING" });
  await h.clock.run(h.block.retire(first.value.arn));
  assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), getCall(T0, SESSION_1), stopCall(T0, SESSION_1)]);
  assert.equal(h.block.registry.sessions.get(first.value.arn)!.confirmedAt, T0);  // Stop 返回即确认
  assert.deepStrictEqual(h.logs, []);
});

test("换台：Stop 报错或返回体不是 STOPPING / COMPLETED 时补查一次 Get，读到 COMPLETED 即确认；补查仍在运行则留给收尾，不再发 Stop", async () => {
  const stopFailedLog = `worker: 停止被替换的远程访问会话 ${SESSION_1} 时出错，补查一次状态：InternalServiceException: InternalServiceException`;
  const stops: Array<[() => Promise<RemoteAccessSession>, string[]]> = [
    [async () => { throw sdkError("InternalServiceException", 500); }, [stopFailedLog]],
    [async () => ({ status: "RUNNING" }), []],
  ];
  for (const [stop, stopLogs] of stops) {
    for (const [after, confirmed] of [["COMPLETED", true], ["RUNNING", false]] as const) {
      const h = setup();
      const first = await h.clock.run(h.block.create(CHOICE, h.budget));
      assert.ok(first.ok);
      if (!first.ok) return;
      const statuses: RemoteAccessSession["status"][] = ["RUNNING", after];
      h.farm.getImpl = async (arn) => ({ arn, status: statuses.shift() });
      h.farm.stopImpl = stop;
      await h.clock.run(h.block.retire(first.value.arn));
      assert.deepStrictEqual(h.farm.calls, [createCall(T0, 1), getCall(T0, SESSION_1), stopCall(T0, SESSION_1), getCall(T0, SESSION_1)], after);
      assert.equal(h.block.registry.sessions.get(first.value.arn)!.confirmedAt !== null, confirmed, after);
      // 补查仍在运行时日志说明留给收尾
      const notYet = confirmed ? [] : [`worker: 被替换的远程访问会话 ${SESSION_1} 还没有确认停止，收尾时会再核对一次`];
      assert.deepStrictEqual(h.logs, [...stopLogs, ...notYet], after);
    }
  }
});

// ---- 构造 ----

test("构造：缺 RUN_ID 时同步报错（会话名不能缺本次运行的编号）", () => {
  const saved = process.env[RUN_ID_ENV];
  process.env[RUN_ID_ENV] = "run-from-process";  // 进程 env 有值也不顶替：会话块只读部件环境的 processEnv
  try {
    const clock = new FakeClock();
    const env: DevicePartsEnv = {
      job: makeJob({ osVersion: "18" }), log: () => {}, events: sessionEventSink(SCOPE_ID, async () => {}), now: clock.now,
      processEnv: {},
    };
    assert.deepStrictEqual(thrown(() => createDeviceFarmSessions(env, { api: new FakeFarm(clock).api, timers: clock.timers })), plainError(
      "缺少环境变量 RUN_ID（本次运行的编号），无法为浏览器会话或远程访问会话命名。worker 应由 gherkai 命令行工具或云端后端启动，两者都会设置该变量。",
    ));
  } finally {
    if (saved === undefined) delete process.env[RUN_ID_ENV]; else process.env[RUN_ID_ENV] = saved;
  }
});

// ---- 错误归类 ----

/** 两种归类在 5xx 以外的输入上相同：没有 HTTP 响应或响应体没读完为结果未知，限流可重试，其余 4xx 与凭证解析失败为明确拒绝。 */
function assertCommonClassification(classify: (e: unknown) => string): void {
  assert.equal(classify(timeoutReason()), "unknown");
  assert.equal(classify(connectionReset()), "unknown");
  // 响应头已到（SDK 把 200 写进 $metadata）而响应体没读完：服务端可能已经执行了请求
  assert.equal(classify(Object.assign(new Error("aborted"), { name: "AbortError", $metadata: { httpStatusCode: 200 } })), "unknown");
  assert.equal(classify(Object.assign(connectionReset(), { $metadata: { httpStatusCode: 200 } })), "unknown");
  assert.equal(classify(sdkError("ThrottlingException", 400)), "retryable");
  assert.equal(classify(sdkError("LimitExceededException", 400)), "retryable");
  assert.equal(classify(sdkError("TooManyRequestsException", 429)), "retryable");
  assert.equal(classify(sdkError("ArgumentException", 400)), "definitive");
  assert.equal(classify(sdkError("NotFoundException", 400)), "definitive");
  assert.equal(classify(sdkError("AccessDeniedException", 400)), "definitive");
  assert.equal(classify(Object.assign(new Error("no creds"), { name: "CredentialsProviderError" })), "definitive");
}

test("等待就绪的 Get 与设备列举的失败归类：没有 HTTP 响应或响应体没读完为结果未知，限流与任何 5xx 可重试，其余 4xx 为明确拒绝", () => {
  assertCommonClassification(classifyCallFailure);
  assert.equal(classifyCallFailure(sdkError("InternalServiceException", 500)), "retryable");
  assert.equal(classifyCallFailure(sdkError("UnknownError", 502)), "retryable");
  assert.equal(classifyCallFailure(sdkError("ServiceUnavailable", 503)), "retryable");
  assert.equal(classifyCallFailure(sdkError("UnknownError", 504)), "retryable");
  assert.equal(classifyCallFailure(sdkError("ThrottlingException", 503)), "retryable");
});

test("Create 的失败归类：任何 5xx 都为结果未知（带限流类错误名也一样），其余与等待就绪的 Get、设备列举的归类相同", () => {
  assertCommonClassification(classifyCreateFailure);
  assert.equal(classifyCreateFailure(sdkError("InternalServiceException", 500)), "unknown");
  assert.equal(classifyCreateFailure(sdkError("UnknownError", 502)), "unknown");
  assert.equal(classifyCreateFailure(sdkError("ServiceUnavailable", 503)), "unknown");
  assert.equal(classifyCreateFailure(sdkError("UnknownError", 504)), "unknown");
  assert.equal(classifyCreateFailure(sdkError("UnknownError", 501)), "unknown");
  // 只看状态码：5xx 带限流类错误名也归结果未知
  assert.equal(classifyCreateFailure(sdkError("ThrottlingException", 503)), "unknown");
  assert.equal(classifyCreateFailure(sdkError("ThrottlingException", 500)), "unknown");
});

// ---- 真的 DeviceFarmClient，网络层换成本地处理器 ----

interface SeenRequest { hostname: string; target: string; body: Record<string, unknown> }

/** 网络层收到的请求记进 seen；交给网络层的中止信号另记进 signals（与 seen 逐项对应），它是 SDK 交来的对象、按要素核对。 */
function offlineHandler(seen: SeenRequest[], reply: (target: string) => { status: number; body: unknown }, signals: unknown[] = []) {
  return {
    handle: async (req: { hostname: string; headers: Record<string, string>; body?: Uint8Array | string }, opts?: { abortSignal?: unknown }) => {
      const target = req.headers["x-amz-target"] ?? req.headers["X-Amz-Target"] ?? "";
      // JSON 协议的请求体是字节数组：按 UTF-8 严格解码，再按与 jsonLines 相同的规则读成一个 JSON 值（缺省的 TextDecoder 把坏字节换成
      // U+FFFD、去掉开头的 U+FEFF，JSON.parse 接受首尾空白与重复的键）；请求体不是字节时抛出，用例因此失败
      if (!(req.body instanceof Uint8Array)) throw new Error(`${target} 的请求体不是字节：${typeof req.body}`);
      const body = jsonValue(decodeText(req.body, `${target} 的请求体`)) as Record<string, unknown>;
      seen.push({ hostname: req.hostname, target, body });
      signals.push(opts?.abortSignal);
      const r = reply(target);
      return {
        response: {
          statusCode: r.status,
          headers: { "content-type": "application/x-amz-json-1.1" },
          body: Readable.from([Buffer.from(JSON.stringify(r.body))]),
        },
      };
    },
  };
}

const FAKE_CREDS = { accessKeyId: "AKIDEXAMPLE", secretAccessKey: "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY" };
const FARM_HOST = "devicefarm.us-west-2.amazonaws.com";
/** 只尝试一次的调用在 SDK 错误上记下的整份 $metadata（离线处理器不给请求标识）。 */
const oneAttempt = (httpStatusCode: number) =>
  ({ httpStatusCode, requestId: undefined, extendedRequestId: undefined, cfId: undefined, attempts: 1, totalRetryDelay: 0 });

test("Device Farm 客户端：区域固定 us-west-2，五种调用的命令与参数形态，每次调用都把中止信号交给网络层", async () => {
  assert.equal(DEVICE_FARM_REGION, "us-west-2");
  const seen: SeenRequest[] = [];
  const signals: unknown[] = [];
  const api = deviceFarmApi({
    requestHandler: offlineHandler(seen, (target) => {
      if (target.endsWith("ListDevices")) return { status: 200, body: { devices: [{ arn: "arn:d", os: "18.6" }], nextToken: "n2" } };
      if (target.endsWith("ListRemoteAccessSessions")) return { status: 200, body: { remoteAccessSessions: [{ arn: "arn:s", name: "x" }] } };
      return { status: 200, body: { remoteAccessSession: { arn: "arn:s", status: "STOPPING" } } };
    }, signals) as never,
    credentials: FAKE_CREDS,
  });
  const signal = AbortSignal.timeout(60_000);
  const session = { arn: "arn:s", status: "STOPPING" };
  assert.deepEqual(await api.listDevices("n1", signal), { devices: [{ arn: "arn:d", os: "18.6" }], nextToken: "n2" });
  assert.deepStrictEqual(await api.createRemoteAccessSession({ projectArn: PROJECT, deviceArn: "arn:d", name: "gherkai:r:h:1:s", billingMethod: "UNMETERED" }, signal), session);
  assert.deepStrictEqual(await api.getRemoteAccessSession("arn:s", signal), session);
  assert.deepStrictEqual(await api.stopRemoteAccessSession("arn:s", signal), session);
  assert.deepEqual(await api.listRemoteAccessSessions(PROJECT, "t1", signal), { remoteAccessSessions: [{ arn: "arn:s", name: "x" }], nextToken: undefined });
  // 会话参数 appium:version 固定为 2（ADR 0051 决策 3）：两种目标都传，由 SDK 边界加上，调用方的入参里没有它
  assert.equal(APPIUM_SERVER_MAJOR_VERSION, "2");
  assert.deepStrictEqual(seen, [
    { hostname: FARM_HOST, target: "DeviceFarm_20150623.ListDevices", body: { nextToken: "n1" } },
    {
      hostname: FARM_HOST, target: "DeviceFarm_20150623.CreateRemoteAccessSession",
      body: {
        projectArn: PROJECT, deviceArn: "arn:d", name: "gherkai:r:h:1:s",
        configuration: { billingMethod: "UNMETERED", parameters: { "appium:version": "2" } },
      },
    },
    { hostname: FARM_HOST, target: "DeviceFarm_20150623.GetRemoteAccessSession", body: { arn: "arn:s" } },
    { hostname: FARM_HOST, target: "DeviceFarm_20150623.StopRemoteAccessSession", body: { arn: "arn:s" } },
    { hostname: FARM_HOST, target: "DeviceFarm_20150623.ListRemoteAccessSessions", body: { arn: PROJECT, nextToken: "t1" } },
  ]);
  // 每次调用都把调用方给的中止信号原样交给网络层
  assert.deepStrictEqual(signals.map((s) => s === signal), [true, true, true, true, true]);
});

test("Device Farm 客户端：只尝试一次（服务端 500 不在 SDK 内重试），错误带状态码供归类", async () => {
  const seen: SeenRequest[] = [];
  const api = deviceFarmApi({
    requestHandler: offlineHandler(seen, () => ({ status: 500, body: { __type: "InternalServiceException", message: "boom" } })) as never,
    credentials: FAKE_CREDS,
  });
  const err = await api.getRemoteAccessSession("arn:s", AbortSignal.timeout(60_000)).then(() => null, (e: unknown) => e);
  assert.ok(err instanceof InternalServiceException);
  assert.deepStrictEqual({ type: err.constructor, name: err.name, message: err.message, metadata: err.$metadata }, {
    type: InternalServiceException, name: "InternalServiceException", message: "boom", metadata: oneAttempt(500),
  });
  assert.deepStrictEqual(seen, [{ hostname: FARM_HOST, target: "DeviceFarm_20150623.GetRemoteAccessSession", body: { arn: "arn:s" } }]);
  assert.equal(classifyCallFailure(err), "retryable");
  assert.equal(classifyCreateFailure(err), "unknown");

  const deniedSeen: SeenRequest[] = [];
  const api2 = deviceFarmApi({
    requestHandler: offlineHandler(deniedSeen, () => ({ status: 400, body: { __type: "ArgumentException", message: "Invalid parameter RemoteAccessSession" } })) as never,
    credentials: FAKE_CREDS,
  });
  const err2 = await api2.stopRemoteAccessSession("arn:s", AbortSignal.timeout(60_000)).then(() => null, (e: unknown) => e);
  assert.ok(err2 instanceof ArgumentException);
  assert.deepStrictEqual({ type: err2.constructor, name: err2.name, message: err2.message, metadata: err2.$metadata }, {
    type: ArgumentException, name: "ArgumentException", message: "Invalid parameter RemoteAccessSession", metadata: oneAttempt(400),
  });
  assert.equal(classifyCallFailure(err2), "definitive");
  assert.deepStrictEqual(deniedSeen, [{ hostname: FARM_HOST, target: "DeviceFarm_20150623.StopRemoteAccessSession", body: { arn: "arn:s" } }]);
});

test("Device Farm 客户端：Create 收到服务端的 500 与网关的 502（响应体不是 JSON）时都只尝试一次，错误带状态码、按 Create 的归类为结果未知", async () => {
  // 服务端的 500 带 JSON 错误体：错误的类型、名字与说明都出自这份回复，整份比。网关的 HTML 页上 SDK 抛的是 JSON 解析的
  // SyntaxError：说明文字出自 SDK 与运行时的 JSON 解析、随两者的版本而变，用例不比它，比错误的类型、名字与整份 $metadata
  const replies = [
    {
      status: 500, type: "application/x-amz-json-1.1", body: JSON.stringify({ __type: "InternalServiceException", message: "boom" }),
      want: { type: InternalServiceException, name: "InternalServiceException", message: "boom" },
    },
    { status: 502, type: "text/html", body: "<html><body><h1>502 Bad Gateway</h1></body></html>", want: { type: SyntaxError, name: "SyntaxError" } },
  ];
  for (const reply of replies) {
    const seen: string[] = [];
    const api = deviceFarmApi({
      requestHandler: {
        handle: async (req: { headers: Record<string, string> }) => {
          seen.push(req.headers["x-amz-target"] ?? req.headers["X-Amz-Target"] ?? "");
          const body = Readable.from([Buffer.from(reply.body)]);
          return { response: { statusCode: reply.status, headers: { "content-type": reply.type }, body } };
        },
      } as never,
      credentials: FAKE_CREDS,
    });
    const input = { projectArn: PROJECT, deviceArn: "arn:d", name: "gherkai:r:h:1:s", billingMethod: "METERED" };
    const err = await api.createRemoteAccessSession(input, AbortSignal.timeout(60_000)).then(() => null, (e: unknown) => e);
    assert.ok(err instanceof Error, String(reply.status));
    const got = { type: err.constructor, name: err.name, ...("message" in reply.want ? { message: err.message } : {}) };
    assert.deepStrictEqual({ ...got, metadata: (err as { $metadata?: unknown }).$metadata }, {
      ...reply.want, metadata: oneAttempt(reply.status),
    }, String(reply.status));
    assert.deepStrictEqual(seen, ["DeviceFarm_20150623.CreateRemoteAccessSession"], String(reply.status));
    assert.equal(classifyCreateFailure(err), "unknown", String(reply.status));
  }
});

/** 响应头为 200、响应体写到一半连接即被重置的网络层。 */
function truncatedBodyHandler(seen: string[]) {
  return {
    handle: async (req: { headers: Record<string, string> }) => {
      seen.push(req.headers["x-amz-target"] ?? req.headers["X-Amz-Target"] ?? "");
      const body = new PassThrough();
      body.write('{"remoteAccessSession":{"arn":"arn:aws:devicefarm:us-west-2:123456789012:session:p/r/0');
      setImmediate(() => body.destroy(connectionReset()));
      return { response: { statusCode: 200, headers: { "content-type": "application/x-amz-json-1.1" }, body } };
    },
  };
}

/** 按真实时间轮询，直到条件成立（真的 SDK 走真实 I/O，虚拟时钟推不动它）。 */
async function waitUntil(cond: () => boolean, limitMs = 5_000): Promise<void> {
  const end = Date.now() + limitMs;
  while (!cond()) {
    if (Date.now() > end) throw new Error("等待条件超时");
    await new Promise((r) => setTimeout(r, 5));
  }
}

test("Device Farm 客户端：Create 收到 200 响应头后读响应体时连接中断，错误带 200 状态码、归结果未知，这次尝试记为待核", async () => {
  const seen: string[] = [];
  const api = deviceFarmApi({ requestHandler: truncatedBodyHandler(seen) as never, credentials: FAKE_CREDS });
  const input = { projectArn: PROJECT, deviceArn: "arn:d", name: "gherkai:r:h:1:s", billingMethod: "METERED" };
  const err = await api.createRemoteAccessSession(input, AbortSignal.timeout(60_000)).then(() => null, (e: unknown) => e);
  // 说明文字的第一行是处理器给的 socket hang up，其后是 SDK 另起一行附的一句（随 SDK 的版本而变）：说明只比第一行，
  // 另比类型、名字、错误码与整份 $metadata
  assert.ok(err instanceof Error);
  assert.deepStrictEqual({
    type: err.constructor, name: err.name, firstLine: err.message.split("\n")[0], code: (err as { code?: unknown }).code,
    metadata: (err as { $metadata?: unknown }).$metadata,
  }, {
    type: Error, name: "Error", firstLine: "socket hang up", code: "ECONNRESET", metadata: oneAttempt(200),
  });
  assert.equal(classifyCreateFailure(err), "unknown");
  assert.deepStrictEqual(seen, ["DeviceFarm_20150623.CreateRemoteAccessSession"]);

  const h = setup();
  const block = createDeviceFarmSessions(h.env, {
    api: deviceFarmApi({ requestHandler: truncatedBodyHandler([]) as never, credentials: FAKE_CREDS }), timers: h.clock.timers, runId: RUN_ID,
  });
  const creating = block.create(CHOICE, h.budget).then(() => null, (e: unknown) => e);
  await waitUntil(() => block.registry.pending.size > 0);
  h.budget.abort();
  assert.deepStrictEqual(errorShape(await h.clock.run(creating)), plainError(BUDGET_SPENT));
  assert.deepEqual([...block.registry.pending.keys()], [nameOf(1)]);
  assert.equal(block.registry.sessions.size, 0);
  assert.deepStrictEqual(h.emitted, []);
  // 日志的原因只取说明的第一行（SDK 另起一行附的那一句不进日志）
  assert.deepStrictEqual(h.logs, [logUnknown(1, "Error: socket hang up")]);
});
