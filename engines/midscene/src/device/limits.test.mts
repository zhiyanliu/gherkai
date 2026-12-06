// 设备限值里唯一一个读 env 的函数：重规划上限的覆盖键（ADR 0044 决策 2；缺省值的依据见 ADR 0052 决策 6）；另把别的测试的期望
// 引用的时间上界与 ADR 里写定的数相比。运行：npx tsx --test src/device/limits.test.mts。由常量推出的会话上限与收尾之和在
// worker/no-device-deps.test.mts 里核对，那里同时守本文件所测模块的加载闭包零 SDK。
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  DELETE_SESSION_TIMEOUT_MS, DEVICE_FARM_CALL_TIMEOUT_MS, DEVICE_REPLANNING_CYCLE_LIMIT, EXEC_REQUEST_TIMEOUT_MS, FINALIZE_AWAIT_CREATE_MS,
  FINALIZE_GET_TIMEOUT_MS, FINALIZE_RECONCILE_MS, FINALIZE_RELEASE_MS, NEW_COMMAND_TIMEOUT_S, NEW_SESSION_TIMEOUT_FLOOR_MS,
  PAGE_LOAD_TIMEOUT_MS, PROBE_TIMEOUT_MS, REPLACE_DEVICE_MIN_REMAINING_MS, REPLANNING_LIMIT_ENV, STOP_CALL_TIMEOUT_MS,
  WEB_CONTEXT_RELIST_DELAY_MS, replanningCycleLimit,
} from "./limits.mjs";
import { readClassification } from "../worker/surface.mjs";
import { errorShape, plainError } from "../../testing/worker-exit.mjs";

/** 非法取值的整句：值按 JSON 字符串写进句中。 */
const invalidMessage = (raw: string): string =>
  `环境变量 MIDSCENE_REPLANNING_CYCLE_LIMIT 的值 ${JSON.stringify(raw)} 不是正整数；请改为正整数（设备目标上缺省为 12），或删除这个环境变量`;

/** assert.throws 的校验函数：抛出的恰是 Error（类与 name 都是 Error），消息是整句 message，没有自有可枚举属性，也没有归类标记（不可
 *  枚举，单独读出）。 */
const unclassified = (message: string) => (e: unknown): true => {
  assert.deepStrictEqual({ ...errorShape(e), classification: readClassification(e) }, { ...plainError(message), classification: null });
  return true;
};

test("覆盖键与 Midscene SDK 自己读的 env 同名，缺省值为 12（ADR 0044 决策 2、ADR 0052 决策 6）", () => {
  assert.equal(REPLANNING_LIMIT_ENV, "MIDSCENE_REPLANNING_CYCLE_LIMIT");
  assert.equal(DEVICE_REPLANNING_CYCLE_LIMIT, 12);
});

// 设备目标的时间上界在 ADR 0052 决策 6 的超时分层表里各有定值；别的测试的期望引用这些常量，取值在这里与表里的数相比。
// ② 会话上限由常量推出，连同推导在 worker/no-device-deps.test.mts 里核对。
test("超时分层表的各级上界与表里的数相同", () => {
  assert.deepStrictEqual({
    replaceDeviceMinRemainingMs: REPLACE_DEVICE_MIN_REMAINING_MS,
    deviceFarmCallTimeoutMs: DEVICE_FARM_CALL_TIMEOUT_MS,
    stopCallTimeoutMs: STOP_CALL_TIMEOUT_MS,
    finalizeGetTimeoutMs: FINALIZE_GET_TIMEOUT_MS,
    newSessionTimeoutFloorMs: NEW_SESSION_TIMEOUT_FLOOR_MS,
    execRequestTimeoutMs: EXEC_REQUEST_TIMEOUT_MS,
    pageLoadTimeoutMs: PAGE_LOAD_TIMEOUT_MS,
    newCommandTimeoutS: NEW_COMMAND_TIMEOUT_S,
    finalizeAwaitCreateMs: FINALIZE_AWAIT_CREATE_MS,
    finalizeReconcileMs: FINALIZE_RECONCILE_MS,
    finalizeReleaseMs: FINALIZE_RELEASE_MS,
    probeTimeoutMs: PROBE_TIMEOUT_MS,
  }, {
    replaceDeviceMinRemainingMs: 150_000,    // ③ 剩余获取预算不足 150 秒不再换台
    deviceFarmCallTimeoutMs: 10_000,         // ④ Create、Get、List 的请求超时
    stopCallTimeoutMs: 3_000,                // ④ Stop
    finalizeGetTimeoutMs: 5_000,             // ④ 终结期 Get
    newSessionTimeoutFloorMs: 305_000,       // ⑤ 不小于 4 分钟加 65 秒
    execRequestTimeoutMs: 180_000,           // ⑥ 执行期单请求超时
    pageLoadTimeoutMs: 150_000,              // ⑦ W3C pageLoad
    newCommandTimeoutS: 900,                 // ⑧ appium:newCommandTimeout，单位秒
    finalizeAwaitCreateMs: 10_000,           // ⑩ 阶段 1：等在途 Create
    finalizeReconcileMs: 5_000,              // ⑩ 阶段 2：终结核对
    finalizeReleaseMs: 25_000,               // ⑩ 阶段 3：释放
    probeTimeoutMs: 180_000,                 // ⑪ 探测实例单请求超时，与 ⑥ 同值
  });
});

// 正常收尾与执行前失败的出口调 deleteSession，它不在超时分层表里：表里的 ⑩ 是 SIGTERM 与进程级异常的终结四阶段，那两条路径不调它
test("正常收尾的 deleteSession 至多等 5 秒（ADR 0051 决策 5）", () => {
  assert.equal(DELETE_SESSION_TIMEOUT_MS, 5_000);
});

test("定位网页上下文时零候选等 2 秒再列一次（ADR 0052 决策 5）", () => {
  assert.equal(WEB_CONTEXT_RELIST_DELAY_MS, 2_000);
});

test("缺省：env 里没有这个键时取缺省值，别的键不影响取值", () => {
  assert.equal(replanningCycleLimit({}), 12);
  assert.equal(replanningCycleLimit({ MIDSCENE_MODEL_ID: "us.openai.gpt-6-astra" }), 12);
});

test("缺省参数读进程 env", () => {
  const saved = process.env[REPLANNING_LIMIT_ENV];
  try {
    delete process.env[REPLANNING_LIMIT_ENV];
    assert.equal(replanningCycleLimit(), 12);
    process.env[REPLANNING_LIMIT_ENV] = "7";
    assert.equal(replanningCycleLimit(), 7);
    process.env[REPLANNING_LIMIT_ENV] = "0";
    assert.throws(() => replanningCycleLimit(), unclassified(invalidMessage("0")));
  } finally {
    if (saved === undefined) delete process.env[REPLANNING_LIMIT_ENV]; else process.env[REPLANNING_LIMIT_ENV] = saved;
  }
});

test("合法：十进制正整数按值生效，首尾空白与前导零按 SDK 的读法忽略", () => {
  for (const [raw, want] of [["1", 1], ["12", 12], ["20", 20], ["100", 100], [" 8 ", 8], ["012", 12]] as const) {
    assert.equal(replanningCycleLimit({ [REPLANNING_LIMIT_ENV]: raw }), want, JSON.stringify(raw));
  }
});

test("非法：空串、零、负数、小数、指数写法、非数字与超出安全整数的值都抛出，消息点名该键、给出原值并说清怎么改", () => {
  for (const bad of ["", "   ", "0", "00", "-1", "+5", "1.5", "12.0", "1e3", "0x10", "abc", "12abc", "Infinity", "99999999999999999999"]) {
    assert.throws(() => replanningCycleLimit({ [REPLANNING_LIMIT_ENV]: bad }), unclassified(invalidMessage(bad)), JSON.stringify(bad));
  }
});
