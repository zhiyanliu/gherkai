// 会话名编码的单测（ADR 0051 决策 3；桌面请求名的长度上限见决策 4）。运行：npx tsx --test src/device/session-name.test.mts。
// 期望是整个会话名：期望值里的哈希是用 shasum 另算后写死的字面量，不经被测模块复算，防止「哈希了编码段或截断后的串」这类错与
// 实现一起漂；不从名字里切出某一段再比。run_id 段 RUN 有 23 个字符，固定四段因此共 51 个字符，下面按这个数写出编码段的长度。
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  AGENTCORE_SESSION_NAME_MAX, DEVICE_FARM_SESSION_NAME_MAX, RUN_ID_ENV, encode, runIdFromEnv, scopeHash,
} from "./session-name.mjs";
import { readClassification } from "../worker/surface.mjs";
import { errorShape, plainError, type ThrownShape } from "../../testing/worker-exit.mjs";

const RUN = "20260629T141207Z-a3f9c1";
const CHECKOUT_HASH = "c7761e58969f7edd";                    // sha256("checkout") 的前 16 位
const CJK_SCOPE = "登录 流程/a~b:c";
const CJK_HASH = "ab5bc226428ff117";                         // sha256(UTF-8 "登录 流程/a~b:c") 的前 16 位
const CJK_ENCODED = "%E7%99%BB%E5%BD%95%20%E6%B5%81%E7%A8%8B%2Fa%7Eb%3Ac";

/** assert.throws 的校验函数：抛出物的可比形态恰是 shape（类名、name、整句、自有可枚举属性），没有归类标记（不可枚举，单独读出）。 */
const unclassified = (shape: ThrownShape) => (e: unknown): true => {
  assert.deepStrictEqual({ ...errorShape(e), classification: readClassification(e) }, { ...shape, classification: null });
  return true;
};
const rangeError = (message: string) => unclassified({ type: "RangeError", name: "RangeError", message, fields: {} });
const RUN_ID_MISSING = "缺少环境变量 RUN_ID（本次运行的编号），无法为浏览器会话或远程访问会话命名。" +
  "worker 应由 gherkai 命令行工具或云端后端启动，两者都会设置该变量。";

test("格式与段序：gherkai、run_id、scope 哈希、尝试序号、scope_id 编码，冒号分隔", () => {
  assert.equal(encode(RUN, "checkout", 1), `gherkai:${RUN}:${CHECKOUT_HASH}:1:checkout`);
  assert.equal(encode(RUN, "checkout", 0), `gherkai:${RUN}:${CHECKOUT_HASH}:0:checkout`);
  assert.equal(encode(RUN, "checkout", 27), `gherkai:${RUN}:${CHECKOUT_HASH}:27:checkout`);
});

test("scope 哈希：完整 scope_id 按 UTF-8 求 SHA-256，取前 16 位小写十六进制", () => {
  assert.equal(scopeHash("checkout"), CHECKOUT_HASH);
  assert.equal(scopeHash(CJK_SCOPE), CJK_HASH);
  assert.equal(encode(RUN, CJK_SCOPE, 2), `gherkai:${RUN}:${CJK_HASH}:2:${CJK_ENCODED}`);
});

test("百分号编码：A-Z a-z 0-9 . _ - 原样保留，其余字符按 UTF-8 字节编成大写 %XX", () => {
  assert.equal(encode(RUN, "AZaz09._-", 1), `gherkai:${RUN}:818b2b25e08455f1:1:AZaz09._-`);
  // encodeURIComponent 放行的 ! ' ( ) * ~ 在这里一律编码；冒号与百分号本身也编码，编码段因此不含分隔符
  assert.equal(encode(RUN, "!'()*~", 1), `gherkai:${RUN}:d7378687593e54f0:1:%21%27%28%29%2A%7E`);
  assert.equal(encode(RUN, "a:b%c d+e/f", 1), `gherkai:${RUN}:728d0e645e27d84d:1:a%3Ab%25c%20d%2Be%2Ff`);
  assert.equal(encode(RUN, "é", 1), `gherkai:${RUN}:4a99557e4033c353:1:%C3%A9`);
  // 四字节字符（JS 里是代理对）按码点整体编码
  assert.equal(encode(RUN, "😀", 1), `gherkai:${RUN}:f0443a342c5ef547:1:%F0%9F%98%80`);
  assert.equal(encode(RUN, CJK_SCOPE, 1), `gherkai:${RUN}:${CJK_HASH}:1:${CJK_ENCODED}`);
});

test("长度上限：缺省 256，桌面请求名用 100", () => {
  assert.equal(DEVICE_FARM_SESSION_NAME_MAX, 256);
  assert.equal(AGENTCORE_SESSION_NAME_MAX, 100);
  const long = "s".repeat(400);
  // sha256("s" × 400) 的前 16 位；编码段在 256 下余 205 个字符，在 100 下余 49 个
  assert.equal(encode(RUN, long, 1), `gherkai:${RUN}:52c18dd0ed33ab63:1:${"s".repeat(205)}`);
  assert.equal(encode(RUN, long, 1, { maxLength: AGENTCORE_SESSION_NAME_MAX }), `gherkai:${RUN}:52c18dd0ed33ab63:1:${"s".repeat(49)}`);
});

test("超长只截最后一段：其余四段原样保留，编码段是完整编码的前缀", () => {
  const long = "scope-".repeat(80);
  // sha256("scope-" × 80) 的前 16 位；编码段是 long 的前 205 个、前 49 个字符
  assert.deepStrictEqual([DEVICE_FARM_SESSION_NAME_MAX, AGENTCORE_SESSION_NAME_MAX].map((maxLength) => encode(RUN, long, 3, { maxLength })), [
    `gherkai:${RUN}:1b2aa8effa57ca39:3:${"scope-".repeat(34)}s`,
    `gherkai:${RUN}:1b2aa8effa57ca39:3:${"scope-".repeat(8)}s`,
  ]);
  // 恰好等于上限时不截
  const head = `gherkai:${RUN}:${scopeHash("x")}:1:`;
  const exact = "a".repeat(AGENTCORE_SESSION_NAME_MAX - head.length);
  // sha256("a" × 49) 的前 16 位
  assert.equal(encode(RUN, exact, 1, { maxLength: AGENTCORE_SESSION_NAME_MAX }), `gherkai:${RUN}:8f9bec6a62dd28eb:1:${"a".repeat(49)}`);
});

test("截断按完整字符的编码单元进行，不切开 %XX，截后的编码段仍能解码成 scope_id 的前缀", () => {
  const scopeId = "流程".repeat(60);                             // 每个字符编码成 9 个字符
  const pair = "%E6%B5%81%E7%A8%8B";                            // 「流程」两个字符的编码
  // sha256("流程" × 60) 的前 16 位；256 下余 205 个字符，放得下 22 个字符的编码（198 个）；100 下余 49 个，放得下 5 个（45 个）
  assert.deepStrictEqual([DEVICE_FARM_SESSION_NAME_MAX, AGENTCORE_SESSION_NAME_MAX].map((maxLength) => encode(RUN, scopeId, 1, { maxLength })), [
    `gherkai:${RUN}:b0ae8f9f4918940f:1:${pair.repeat(11)}`,
    `gherkai:${RUN}:b0ae8f9f4918940f:1:${pair.repeat(2)}%E6%B5%81`,
  ]);
  // 截断点落在一个四字节字符中间时整字符舍去：上限是固定四段加 5 个字符，😀 的编码有 12 个字符
  const head = `gherkai:${RUN}:${scopeHash("ab😀")}:1:`;
  assert.equal(encode(RUN, "ab😀", 1, { maxLength: head.length + 5 }), `gherkai:${RUN}:3f081536ae8da48f:1:ab`);
});

test("哈希始终取完整 scope_id：截断只影响编码段", () => {
  const a = "x".repeat(300) + "-a";
  const b = "x".repeat(300) + "-b";
  // 截断后编码段相同（都是 205 个 x），哈希是完整 scope_id 的 sha256 前 16 位、仍能区分
  assert.deepStrictEqual([encode(RUN, a, 1), encode(RUN, b, 1)], [
    `gherkai:${RUN}:452794ce8cd56fcc:1:${"x".repeat(205)}`,
    `gherkai:${RUN}:19226012e94dd937:1:${"x".repeat(205)}`,
  ]);
});

test("固定四段放不下时报错，不截其余四段", () => {
  const longRun = "r".repeat(120);
  assert.throws(() => encode(longRun, "checkout", 1, { maxLength: AGENTCORE_SESSION_NAME_MAX }),
    rangeError("本次运行的编号过长（120 个字符），会话名超过 100 个字符的上限"));
  // 固定四段恰好占满上限时编码段为空，仍可用
  const head = `gherkai:${RUN}:${CHECKOUT_HASH}:1:`;
  assert.equal(encode(RUN, "checkout", 1, { maxLength: head.length }), `gherkai:${RUN}:${CHECKOUT_HASH}:1:`);
});

test("参数校验：run_id 为空、尝试序号不是非负整数、上限不是正整数都报错", () => {
  assert.throws(() => encode("", "checkout", 1), rangeError("会话名缺少本次运行的编号"));
  for (const bad of [-1, 1.5, Number.NaN, Number.POSITIVE_INFINITY]) {
    assert.throws(() => encode(RUN, "checkout", bad), rangeError(`会话名的尝试序号须为非负整数，收到 ${bad}`), `${bad}`);
  }
  for (const bad of [0, -5, 2.5]) {
    assert.throws(() => encode(RUN, "checkout", 1, { maxLength: bad }), rangeError(`会话名长度上限须为正整数，收到 ${bad}`), `${bad}`);
  }
});

test("长度上限不同时，被截断的名字不相等；没被截断的名字与上限无关", () => {
  const long = "s".repeat(400);
  assert.deepStrictEqual([encode(RUN, long, 1, { maxLength: AGENTCORE_SESSION_NAME_MAX }), encode(RUN, long, 1)], [
    `gherkai:${RUN}:52c18dd0ed33ab63:1:${"s".repeat(49)}`,
    `gherkai:${RUN}:52c18dd0ed33ab63:1:${"s".repeat(205)}`,
  ]);
  assert.deepStrictEqual([encode(RUN, "checkout", 1, { maxLength: AGENTCORE_SESSION_NAME_MAX }), encode(RUN, "checkout", 1)], [
    `gherkai:${RUN}:${CHECKOUT_HASH}:1:checkout`,
    `gherkai:${RUN}:${CHECKOUT_HASH}:1:checkout`,
  ]);
});

test("同一 run 内不同 scope 的名字不同，不同 run 的同一 scope 名字也不同", () => {
  // sha256("login") 的前 16 位是 428821350e969149
  assert.deepStrictEqual([encode(RUN, "checkout", 1), encode(RUN, "login", 1), encode("20260629T141207Z-ffffff", "checkout", 1)], [
    `gherkai:${RUN}:${CHECKOUT_HASH}:1:checkout`,
    `gherkai:${RUN}:428821350e969149:1:login`,
    `gherkai:20260629T141207Z-ffffff:${CHECKOUT_HASH}:1:checkout`,
  ]);
  // 前缀相同、截断后编码段相同的两个长 scope 名字不同，见上「哈希始终取完整 scope_id」一条
});

test(`runIdFromEnv：读 ${RUN_ID_ENV}；缺失或为空时报错，消息说明原因与处置、不带内部指代`, () => {
  assert.equal(RUN_ID_ENV, "RUN_ID");
  assert.equal(runIdFromEnv({ RUN_ID: RUN }), RUN);
  for (const env of [{}, { RUN_ID: "" }]) {
    // 整句说明缺了什么与 worker 应由谁启动（两条启动途径各是一项事实）；装配错误与版本无关，不引使用者去对齐版本
    assert.throws(() => runIdFromEnv(env), unclassified(plainError(RUN_ID_MISSING)));
  }
});

test("runIdFromEnv：缺省读 process.env", () => {
  const saved = process.env.RUN_ID;
  try {
    process.env.RUN_ID = "run-from-env";
    assert.equal(runIdFromEnv(), "run-from-env");
    delete process.env.RUN_ID;
    assert.throws(() => runIdFromEnv(), unclassified(plainError(RUN_ID_MISSING)));
  } finally {
    if (saved === undefined) delete process.env.RUN_ID; else process.env.RUN_ID = saved;
  }
});
