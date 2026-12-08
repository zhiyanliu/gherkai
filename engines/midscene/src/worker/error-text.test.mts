// lib/error-text.mts 的一行原因文本的边界单测（ADR 0042 决策一映射表 `act.error` / 决策三 `step_done.message`）。
// 运行：npm test（只执行本文件的命令见 DEVELOPMENT.md「测试」节）。
//
// 一行化规则本身由跨语言夹具 engines/fixtures/one-line-text-cases.json 锁住（ADR 0042 决策一「一行化规则」）：oneLineError 是
// Midscene 唯一一份一行化实现，本文件对它的夹具测试与 Nova 两份实现的测试读同一个文件、按各条的取行与封顶逐条相等。主路径（多行超长 → 首个非空行 + 折叠空白 + 封顶）在
// run-scope.test.mts 与 evidence.test.mts 各锁住一条；这里另锁那两条照不出的抛出物形态与截断边界，逐条对称 Nova 侧
// `_error_text` 的同名断言——两引擎格式相同是 ADR 0042 的要求（同一份 feature 在两侧运行，「原因」不该一侧一行、另一侧
// 上千字符），退回 `${name}: ${message}` 的朴素写法时这些语义要有一条变红。
import { test } from "node:test";
import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import { errorText, oneLineError, type OneLineLines } from "../lib/error-text.mjs";
import { redactSecrets } from "../lib/redact.mjs";
import "../../testing/preload-check.mjs";

const FIXTURES = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../../fixtures");
const CASES = (JSON.parse(fs.readFileSync(path.join(FIXTURES, "one-line-text-cases.json"), "utf-8")) as {
  cases: Array<{ input: string; lines: OneLineLines; max: number | null; expected: string }>;
}).cases;
const REDACTION_CASES = (JSON.parse(fs.readFileSync(path.join(FIXTURES, "redaction-cases.json"), "utf-8")) as {
  cases: Array<[string, string]>;
}).cases;

test("夹具的取行只有两种写法（写错的取行字段会被当作另一种取法、悄悄比对通过）", () => {
  assert.deepStrictEqual(new Set(CASES.map((c) => c.lines)), new Set(["first", "all"]));
});

test("oneLineError: 跨语言夹具逐条相等（两引擎每份一行化实现读同一个文件）", () => {
  assert.ok(CASES.length > 0);
  for (const c of CASES) {
    assert.equal(oneLineError(c.input, c.max, c.lines), c.expected, `输入 ${JSON.stringify(c.input)}，取行 ${c.lines}，封顶 ${c.max}`);
  }
});

for (const lines of ["first", "all"] as const) {
  test(`oneLineError: 先对整段原文脱敏、再分行与折叠（取行 ${lines}，不截断）`, () => {
    // 脱敏夹具的每条样本一行化之后恰是夹具里写出的脱敏结果（样本都是一行、没有要折叠的空白，脱敏结果就是一行化的整份结果）：令牌或
    // 签名参数的值里带 U+0085、U+FEFF 一类字符的样本因此整段盖住（先折叠时它们变成空格，令牌的后半段露在外面）。对一行化夹具的每条
    // 输入，一行化原文与一行化脱敏之后的原文相同；结果再脱敏不变
    for (const [raw, redacted] of REDACTION_CASES) {
      assert.equal(oneLineError(raw, null, lines), redacted, JSON.stringify(raw));
    }
    for (const text of [...REDACTION_CASES.map(([raw]) => raw), ...CASES.map((c) => c.input)]) {
      const got = oneLineError(text, null, lines);
      assert.equal(got, oneLineError(redactSecrets(text), null, lines), JSON.stringify(text));
      assert.equal(redactSecrets(got), got, JSON.stringify(text));
    }
  });
}

test("夹具的期望值交给 JS 缺省的空白折叠后不变（输出只有词间的单个空格，对两种语言都是一行）", () => {
  for (const c of CASES) {
    assert.equal(c.expected.trim().split(/\s+/).join(" "), c.expected, `期望 ${JSON.stringify(c.expected)}`);
    assert.deepEqual(c.expected.split(/\r\n|\r|\n/), [c.expected]);
  }
});

test("errorText: 类型名按一行化规则取全部行、不截断地折成一行（不用 trim()：U+0085 不在 JS 的 trim 集合里）", () => {
  const e = Object.assign(new Error("boom"), { name: "\u0085TimeoutError\ufeff " });
  assert.equal(errorText(e), "TimeoutError: boom");
  // name 可以被代码设成带换行的文字：拼上前缀之后整段仍是一行（与 Nova 的 `_error_text` 对 type() 建的类同一规则）
  assert.equal(errorText(Object.assign(new Error("boom\nCall log: ..."), { name: "Plugin\nFailure" })), "Plugin Failure: boom");
  assert.equal(errorText(Object.assign(new Error(""), { name: "Plugin\nFailure" })), "Plugin Failure");
  assert.equal(errorText(Object.assign(new Error("boom"), { name: "\u0085Timeout\u2028Error\ufeff " })), "Timeout Error: boom");
  assert.equal(errorText(Object.assign(new Error("boom"), { name: "E".repeat(400) })), `${"E".repeat(400)}: boom`);
  assert.equal(errorText(Object.assign(new Error("boom"), { name: "\u001f\u3000" })), "boom", "类型名全由 W 组成时按无类型处理，只留信息");
  assert.equal(errorText(Object.assign(new Error(""), { name: "\u001f\u3000" })), "Error", "信息也为空时写 Error");
});

test("errorText: message 为空 → 只留类型（不留悬着的冒号）", () => {
  assert.equal(errorText(Object.assign(new Error(""), { name: "TimeoutError" })), "TimeoutError");
});

test("errorText: 不是 Error 的抛出物（字符串 / 裸对象）→ 整体压成一行", () => {
  assert.equal(errorText("boom"), "boom");
  assert.equal(errorText("boom\n第二行细节"), "boom");            // 没有 name 也照压一行
  assert.equal(errorText({ toString: () => "plain object" }), "plain object");
});

test("errorText: null / undefined → \"Error\"（message 字段不留空）", () => {
  assert.equal(errorText(null), "Error");
  assert.equal(errorText(undefined), "Error");
});

test("errorText: 超长 message 截到上界，类型前缀不占额度（同 Nova 的 first[:300]）", () => {
  assert.equal(errorText(new Error("x".repeat(500))), "Error: " + "x".repeat(300));
});

test("oneLineError: 截断按码点——非 BMP 字符压在边界上也不会被切成孤立代理项", () => {
  // 按码元截（String.prototype.slice）时第 300 个码元正好是代理对的前半：切出的孤立代理项会一路传到
  // core，落 jobs/*.json 与报告页时 utf-8 编码直接抛，该 job 的判定明细/报告整体写不下去。
  // 上界按码点算：299 个 x 加整个 😀 恰是 300 个码点，边界上的字符整个留下，结果里没有孤立代理项
  assert.equal(oneLineError("x".repeat(299) + "😀" + "尾巴"), "x".repeat(299) + "😀");
});

test("oneLineError: 隧道地址落在截断边界上也先脱敏再截（截在 userinfo 中间会丢掉 @、出口处的规则就抓不到）", () => {
  const pad = "x".repeat(280);
  // userinfo 整段换成 ***、两段凭据都不出现，再截到 300 个码点
  assert.equal(oneLineError(`${pad} https://Ab12Cd34:XyZ09PqRsTuVw@h.ngrok.example/?lang=en`), `${pad} https://***@h.ngrok`);
});
