// 确定性注册表单测（ADR 0022）——node:test via tsx，不连 AWS、不起浏览器。
// 运行：npm test（node --import tsx --test "src/**/*.test.mts"）
import { test, beforeEach } from "node:test";
import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import { midsceneWorkerExit } from "../../testing/worker-exit.mjs";  // 匹配查询的真入口（真子进程）
import { ADDRESS_PATTERN, injectDeviceNavigate } from "./deterministic.steps.mjs";  // 内建导航条目的模式（import 副作用注册的条目被 beforeEach 清掉）
import type { Keyword } from "./deterministic.mjs";
import {
  deterministic,
  registerBuiltin,
  match,
  matchBatch,
  matchQuery,
  MatchInputError,
  MATCH_INPUT_MISMATCH,
  selectHandler,
  _clear,
  _snapshot,
  _restore,
  DeterministicConflict,
  DeterministicAssertion,
  DeterministicKeywordMismatch,
  listRegistry,
} from "./deterministic.mjs";
import { WORKER_PROTOCOL_VERSION } from "../lib/job-source.mjs";

// import 副作用注册的内建条目：模块求值时（第一个 beforeEach 清表之前）取快照，内建条目的用例按需还原。
const BUILTIN = _snapshot();

beforeEach(() => _clear());

test("注册并命中，返回 handler + 具名组", () => {
  const calls: Array<Record<string, string>> = [];
  deterministic('页面地址匹配 "(?<pattern>.+)"', (_ctx, groups) => {
    calls.push(groups);
  }, { description: "测试", example: "Then 测试" });
  const hit = match('页面地址匹配 "/wiki/OpenAI"');
  assert.ok(hit, "应命中");
  // 具名组取自正则的匹配结果，按语言规定是没有原型的对象
  assert.deepEqual(hit!.groups, Object.assign(Object.create(null), { pattern: "/wiki/OpenAI" }));
});

test("未命中返回 null（走 AI catch-all）", () => {
  deterministic('页面地址匹配 "(?<pattern>.+)"', () => {}, { description: "测试", example: "Then 测试" });
  assert.equal(match("搜索 OpenAI"), null);
});

test("命中多条 → DeterministicConflict（ADR 0022：最多一条）", () => {
  deterministic("地址(?<a>.+)", () => {}, { description: "测试", example: "Then 测试" });
  deterministic("(?<b>地址.+)", () => {}, { description: "测试", example: "Then 测试" });
  assert.throws(() => match("地址匹配 x"), DeterministicConflict);
});

test("handler 抛 DeterministicAssertion 可被识别为 failed", () => {
  deterministic("必假", () => {
    throw new DeterministicAssertion("故意失败");
  }, { description: "测试", example: "Then 测试" });
  const hit = match("必假");
  assert.ok(hit);
  const sel = selectHandler(hit!, { device: "desktop", uiKind: "web" });
  assert.equal(sel?.kind, "playwright");
  assert.throws(() => (sel as any).fn({ page: {} as any }, hit!.groups), DeterministicAssertion);
});

test("无具名组 → groups 为空对象", () => {
  deterministic("固定文本", () => {}, { description: "测试", example: "Then 测试" });
  const hit = match("固定文本");
  assert.deepEqual(hit!.groups, {});
});

test("缺元数据注册 fail-loud（ADR 0036：能力必须可发现）", () => {
  assert.throws(() => deterministic("x", () => {}, undefined as any), /description\/example/);
  assert.throws(() => deterministic("x", () => {}, { description: "", example: "y" }), /description\/example/);
});

test("listRegistry 自述含 pattern/description/example（ADR 0036）", () => {
  deterministic('页面地址匹配 "(?<p>.+)"', () => {}, { description: "断言 URL", example: 'Then 页面地址匹配 "/x"' });
  assert.deepEqual(listRegistry(), [
    { pattern: '页面地址匹配 "(?<p>.+)"', description: "断言 URL", example: 'Then 页面地址匹配 "/x"', keywords: ["Given", "When", "Then"],
      targets: [{ device: "desktop", ui_kinds: ["web"] }] },  // 缺省接受全部关键字；只有 playwright 句柄 → 桌面网页（ADR 0050 决策 1）
  ]);
});

test("keywords 声明：封闭集合、非空、不重复，自述按规范顺序（ADR 0050 决策 1）", () => {
  deterministic("仅 Then", () => {}, { description: "x", example: "y", keywords: ["Then"] });
  deterministic("先 When 后 Given", () => {}, { description: "x", example: "y", keywords: ["When", "Given"] });
  assert.deepEqual(listRegistry().map((e) => e.keywords), [["Then"], ["Given", "When"]]);
  assert.throws(() => deterministic("a", () => {}, { description: "x", example: "y", keywords: [] }), /不能为空/);
  assert.throws(() => deterministic("b", () => {}, { description: "x", example: "y", keywords: ["And" as any] }), /未知取值/);
  assert.throws(() => deterministic("c", () => {}, { description: "x", example: "y", keywords: ["Then", "Then"] }), /重复/);
  assert.throws(() => deterministic("d", () => {}, { description: "x", example: "y", keywords: null as any }), /不是数组/);
  assert.throws(() => deterministic("e", () => {}, { description: "x", example: "y", keywords: "Then" as any }), /不是数组/);
});

test("match 在命中后核对关键字：不符 → DeterministicKeywordMismatch；不传关键字不核对（兼容）", () => {
  deterministic("仅给定", () => {}, { description: "x", example: "y", keywords: ["Given"] });
  assert.ok(match("仅给定", "Given"));
  assert.ok(match("仅给定"));
  assert.throws(() => match("仅给定", "Then"), (e: any) =>
    e instanceof DeterministicKeywordMismatch && /只在 Given 下有意义/.test(e.message) && /当前关键字是 Then/.test(e.message)
    && e.pattern === "仅给定" && JSON.stringify(e.keywords) === JSON.stringify(["Given"]));
});

test("matchBatch 的每项是 {keyword, text}：命中但不符 → keyword_mismatch；keyword 为 null 不核对", () => {
  deterministic("仅给定", () => {}, { description: "x", example: "y", keywords: ["Given"] });
  const got = matchBatch([{ keyword: "Given", text: "仅给定" }, { keyword: "Then", text: "仅给定" },
    { keyword: "Then", text: "没命中" }, { keyword: null, text: "仅给定" }]);
  assert.deepEqual(got[0], { pattern: "仅给定", description: "x" });
  assert.deepEqual(got[1], { keyword_mismatch: "仅给定", keywords: ["Given"] });
  assert.equal(got[2], null);
  assert.deepEqual(got[3], { pattern: "仅给定", description: "x" });
});

test("matchBatch 只接受 {keyword, text} 对象（ADR 0036 决策 4）：任一处不合即整批抛 MatchInputError，消息是输入不合协议版本形态的那一句", () => {
  deterministic("仅给定", () => {}, { description: "x", example: "y", keywords: ["Given"] });
  const bad: unknown[] = [
    ["仅给定"],                                                // 裸字符串（1.4 命令行工具的形态）
    [{ keyword: "Given", text: "仅给定" }, "仅给定"],          // 混在合法条目之后：整批拒绝、不出部分结果
    [{ text: "仅给定" }],                                      // 缺 keyword 键（null 才表示不核对）
    [{ keyword: "Given" }],                                    // 缺 text 键
    [{ keyword: "Given", text: 1 }],                           // text 不是字符串
    [{ keyword: 1, text: "仅给定" }],                          // keyword 既不是字符串也不是 null
    [null], [["Given", "仅给定"]],                              // 条目不是对象
    { keyword: "Given", text: "仅给定" },                      // 不是数组
  ];
  for (const items of bad) {
    assert.throws(() => matchBatch(items), (e: unknown) =>
      e instanceof MatchInputError && e.message === MATCH_INPUT_MISMATCH,
      JSON.stringify(items));
  }
});

interface MatchInputCase { name: string; input?: string; input_hex?: string; nested_arrays?: number; long_integer?: number; accepted: boolean }
const MATCH_CASES = (JSON.parse(fs.readFileSync(path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../../fixtures/worker-refusals.json"), "utf-8")) as {
  match_input_cases: MatchInputCase[];
}).match_input_cases;

/** 夹具里的一份匹配查询输入 → 原始字节（写法见夹具的 _comment）：input_hex 是原始字节，否则把 input 里的两种占位换成给定层数的嵌套空
 *  数组、给定位数的整数。 */
function matchInput(c: MatchInputCase): Buffer {
  if (c.input_hex !== undefined) return Buffer.from(c.input_hex, "hex");
  const depth = c.nested_arrays ?? 0;
  const text = c.input!.replace('"@@nested_arrays@@"', () => "[".repeat(depth) + "]".repeat(depth))
    .replace('"@@long_integer@@"', () => "1".repeat(c.long_integer ?? 0));
  return Buffer.from(text, "utf-8");
}

function matchCase(name: string): MatchInputCase {
  const c = MATCH_CASES.find((x) => x.name === name);
  assert.ok(c, name);
  return c;
}

test("夹具里上限两侧的几份输入确实到了原始字节：层数从顶层数组算起（条目对象是第 2 层），未知键里的 30 层与 31 层嵌套即整份 32 层与 33 层；数字字面量是给定的字符数；5000 位的整数写成了 5000 个 1", () => {
  const item = (note: string) => `[{"keyword": "Given", "text": "x", "note": ${note}}]`;
  assert.equal(matchInput(matchCase("nesting_32_levels_in_unknown_key")).toString("utf-8"), item("[".repeat(30) + "]".repeat(30)));
  assert.equal(matchInput(matchCase("nesting_33_levels_in_unknown_key")).toString("utf-8"), item("[".repeat(31) + "]".repeat(31)));
  assert.equal(matchInput(matchCase("nesting_33_levels_of_arrays")).toString("utf-8"), "[".repeat(33) + "]".repeat(33));
  assert.equal(matchInput(matchCase("number_64_chars_integer_in_unknown_key")).toString("utf-8"), item("1".repeat(64)));
  assert.equal(matchInput(matchCase("number_65_chars_integer_in_unknown_key")).toString("utf-8"), item("1".repeat(65)));
  assert.equal(matchInput(matchCase("integer_5000_digits_in_unknown_key")).toString("utf-8"), item("1".repeat(5000)));
});

test("匹配查询入口的读法：原始字节按 UTF-8 严格解码，过与 job 行相同的文本预检（嵌套至多 32 层、数字字面量至多 64 个字符），再按标准 JSON 解析；不是 UTF-8 文本、超出文本预检的上限（含 5000 位的数字与十万层的嵌套）、不是 JSON（NaN、Infinity、-Infinity 出现在任何位置）都整批拒绝，恰在上限之内的输入照形态回答或拒绝，命令行工具写出的输入照常回答（字符串里的括号、数字与反斜杠不计入预检）；用例与 Nova 侧共用跨语言夹具，两个 worker 对同一份输入给同一结论（ADR 0036 决策 4）", () => {
  deterministic("打开 (?<url>.+)", () => {}, { description: "x", example: "y" });
  assert.ok(MATCH_CASES.length > 0);
  for (const c of MATCH_CASES) {
    const raw = matchInput(c);
    if (c.accepted) {
      assert.deepEqual(matchQuery(raw), matchBatch(JSON.parse(raw.toString("utf-8"))), c.name);
    } else {
      assert.throws(() => matchQuery(raw), (e: unknown) => e instanceof MatchInputError && e.message === MATCH_INPUT_MISMATCH, c.name);
    }
  }
});

/** 匹配查询的输入整批被拒时 worker 写到标准错误的整份内容（这个 worker 的协议版本是 2） */
const MATCH_REFUSAL_STDERR = "worker: 匹配查询的输入不合这个 worker 的 worker 协议版本 2 的形态，没有回答。\n";

// 内建导航条目在 Midscene 一侧的模式（命名组写作 (?<…>)）与说明，照 worker 写出的原文抄录
const NAVIGATION_PATTERN = String.raw`^[ \t\r\n\f\v\u00a0\u3000]*(?![^" \t\r\n\f\v\u00a0\u3000]*[.,;:!?)\]}。，、；：！？）】」』〉》］｝〕．…”’〗]`
  + String.raw`[ \t\r\n\f\v\u00a0\u3000]*$)(?<q1>"?)(?<url>[A-Za-z][A-Za-z0-9+.\-]*://[^" \t\r\n\f\v\u00a0\u3000]+)(?<q2>")?`
  + String.raw`[ \t\r\n\f\v\u00a0\u3000]*$`;
const NAVIGATION_DESCRIPTION = "内建导航：整句只是一个地址时直接打开它（网页目标只接受 http(s) 地址；应用目标上经 DeepLink 交给被测应用）";

/** 夹具里照常回答的每一份输入，真入口写到标准输出的整份内容（紧凑写法）：只有内建条目时，带引号的地址那一条命中内建导航，其余都没有命中 */
const ANSWERED_STDOUT: Record<string, string> = {
  written_by_the_cli: "[null,null]\n",
  written_by_the_cli_with_quotes_backslashes_brackets_and_digits_in_text:
    `[{"pattern":"${NAVIGATION_PATTERN.replaceAll("\\", "\\\\").replaceAll('"', '\\"')}","description":"${NAVIGATION_DESCRIPTION}"},null,null,null,null]\n`,
  trailing_newline: "[null]\n",
  escaped_surrogate_pair: "[null]\n",
  nesting_32_levels_in_unknown_key: "[null]\n",
  number_64_chars_integer_in_unknown_key: "[null]\n",
  number_64_chars_fraction_exponent_in_unknown_key: "[null]\n",
};

test("--match-steps 真入口（真子进程）：跨语言夹具里的每一份输入交给真入口。整批拒绝的（含嵌套 33 层、65 个字符的数字、5000 位的数字与十万层的嵌套）以 2 退出、stdout 为空，stderr 恰是输入不合形态那一行、不带堆栈；照常回答的（含恰在上限之内的输入与命令行工具写出的输入）以 0 退出、stderr 为空，stdout 恰是 ANSWERED_STDOUT 里写出的那一行；Nova 侧 test_deterministic.py 在它的真入口上对同一份夹具做同样的核对（ADR 0036 决策 4）", async () => {
  // 不设 GHERKAI_STEPS_DIR（workerEnv 不继承它）：子进程里只有内建条目
  for (const c of MATCH_CASES) {
    const expected = c.accepted
      ? { code: 0, signal: null, stdout: ANSWERED_STDOUT[c.name], stderr: "" }
      : { code: 2, signal: null, stdout: "", stderr: MATCH_REFUSAL_STDERR };
    assert.ok(expected.stdout !== undefined, `${c.name}：照常回答的输入要在 ANSWERED_STDOUT 里写出期望`);
    assert.deepStrictEqual(await midsceneWorkerExit(["--match-steps"], { stdin: matchInput(c) }), expected, c.name);
  }
});

test("输入不合形态的那一句只陈述这个 worker 一边的协议版本、不说该升级哪一边，与 Nova worker 逐字相同（跨语言夹具）", () => {
  const fx = JSON.parse(fs.readFileSync(path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../../fixtures/worker-refusals.json"), "utf-8"));
  assert.strictEqual(MATCH_INPUT_MISMATCH, fx.match_input_mismatch);
  // 协议版本按类型严格比：assert.equal 按 == 比，常量写成 "2" 时 "2" == 2 照样成立
  assert.strictEqual(WORKER_PROTOCOL_VERSION, 2);
  assert.strictEqual(fx.worker_protocol_version, 2);
});


test("matchBatch：命中/未命中/冲突结构化返回（ADR 0036 决策 4，冲突不抛）", () => {
  deterministic('页面地址匹配 "(?<p>[^"]+)"', () => {}, { description: "断言 URL", example: "Then …" });
  deterministic("地址(?<a>.+)", () => {}, { description: "x", example: "y" });
  const got = matchBatch(['页面地址匹配 "x"', "无关文本", "地址什么的"].map((text) => ({ keyword: null, text })));
  assert.deepEqual(got[0], { conflict: ['页面地址匹配 "(?<p>[^"]+)"', "地址(?<a>.+)"] });
  assert.equal(got[1], null);
  assert.deepEqual(got[2], { pattern: "地址(?<a>.+)", description: "x" });
});

test("内建导航模式的跨语言对拍：engines/fixtures 的用例集在 JS 侧给出相同的命中与 url 组（ADR 0020 第 3 条）", () => {
  // 用例集只有一份（engines/fixtures/navigation-address-cases.json），Nova 侧的 test_deterministic.py 读同一个文件。
  const file = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../../fixtures/navigation-address-cases.json");
  const { cases } = JSON.parse(fs.readFileSync(file, "utf8")) as { cases: Array<{ text: string; hit: boolean; url?: string }> };
  assert.ok(cases.length >= 10);
  const re = new RegExp(ADDRESS_PATTERN);
  for (const c of cases) {
    const m = re.exec(c.text);
    assert.equal(m !== null, c.hit, JSON.stringify(c));
    if (m) assert.equal(m.groups?.url, c.url, JSON.stringify(c));
  }
});

test("注册表语义的跨语言对拍：同一组注册输入，清单的 keywords 与 matchBatch 对探针的回答与 Nova 侧一致（ADR 0050 决策 1、0022 冲突规则）", () => {
  // 夹具的 pattern 用 Python 具名组写法，这里换成 JS 方言；<NAV> 代入内建导航的 ADDRESS_PATTERN。
  const file = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../../fixtures/navigation-address-cases.json");
  const reg = JSON.parse(fs.readFileSync(file, "utf8")).registry as {
    entries: Array<{ pattern: string; description: string; example: string; keywords?: Keyword[] }>;
    expected_keywords: string[][];
    probes: Array<{ keyword: string | null; text: string; expect: unknown }>;
  };
  const sub = (v: unknown): unknown => {
    if (typeof v === "string") return v === "<NAV>" ? ADDRESS_PATTERN : v.replace(/\(\?P</g, "(?<");
    if (Array.isArray(v)) return v.map(sub);
    if (v && typeof v === "object") return Object.fromEntries(Object.entries(v).map(([k, x]) => [k, sub(x)]));
    return v;
  };
  _clear();
  for (const e of reg.entries) {
    deterministic(sub(e.pattern) as string, () => {}, { description: e.description, example: e.example, keywords: e.keywords });
  }
  assert.deepEqual(listRegistry().map((e) => e.keywords), reg.expected_keywords);
  for (const p of reg.probes) {
    assert.ok("keyword" in p, `探针须带 keyword 键（可为 null）：${JSON.stringify(p)}`);
    assert.deepEqual(matchBatch([{ keyword: p.keyword, text: p.text }]), [sub(p.expect)], JSON.stringify(p));
  }
});

// ---- 多句柄注册面（ADR 0050 决策 1）：跨语言 fixture、单函数兼容、按目标选句柄、不顺延 ----

const HANDLES_FIXTURE = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../../fixtures/deterministic-handles.json");
const META = { description: "d", example: "Given e" };

/** fixture 的 handlers 是协议面方言（snake_case、<fn> 占位）：换成 TS 注册面的形态。 */
function toHandlers(v: unknown): any {
  if (v === "<fn>") return () => {};
  if (v === "<not-a-function>") return 42;
  if (Array.isArray(v)) return v.map(toHandlers);
  if (v && typeof v === "object") {
    return Object.fromEntries(Object.entries(v).map(([k, x]) => [k === "ui_kinds" ? "uiKinds" : k, toHandlers(x)]));
  }
  return v;
}

test("多句柄注册的跨语言对拍：同一组注册输入推出的 targets 与 Nova 侧逐字节一致；非法输入两侧都在注册期失败（ADR 0050 决策 1）", () => {
  const fx = JSON.parse(fs.readFileSync(HANDLES_FIXTURE, "utf8")) as {
    valid: Array<{ name: string; handlers: unknown; targets: unknown }>;
    invalid: Array<{ name: string; handlers: unknown; error_contains: string }>;
  };
  for (const c of fx.valid) {
    _clear();
    deterministic("p", toHandlers(c.handlers), META);
    assert.deepEqual(listRegistry()[0].targets, c.targets, c.name);
  }
  for (const c of fx.invalid) {
    _clear();
    assert.throws(() => deterministic("p", toHandlers(c.handlers), META),
      (e: Error) => e.message.includes(c.error_contains), `${c.name}：消息应含「${c.error_contains}」`);
    assert.equal(listRegistry().length, 0, `${c.name}：注册失败不该留下条目`);
  }
});

test("单函数写法保持有效：targets 恰为 desktop/web，selectHandler(desktop/web) 返回它本身（ADR 0050 决策 1；0049 决策 2）", () => {
  const fn = () => {};
  deterministic("单函数", fn, META);
  assert.deepEqual(listRegistry()[0].targets, [{ device: "desktop", ui_kinds: ["web"] }]);
  const hit = match("单函数")!;
  assert.deepEqual(selectHandler(hit, { device: "desktop", uiKind: "web" }), { kind: "playwright", fn });
  assert.equal(selectHandler(hit, { device: "desktop", uiKind: "app" }), null);  // 桌面只有网页：别的界面类型取不到 playwright 句柄
  assert.equal(selectHandler(hit, { device: "android", uiKind: "web" }), null);
});

test("不顺延红线：命中与目标无关——只写 webdriver 的 A 与写 playwright 的 B 同时命中仍是冲突；只命中 A 时桌面上取不到句柄返回 null、不回落到 B；matchBatch 形态不变", () => {
  deterministic("地址(?<a>.+)", { webdriver: { uiKinds: ["app"], devices: ["android"], handler: () => {} } }, META);
  deterministic("(?<b>地址.+)", () => {}, META);
  assert.throws(() => match("地址匹配 x"), DeterministicConflict);
  _clear();
  deterministic("地址(?<a>.+)", { webdriver: { uiKinds: ["app"], devices: ["android"], handler: () => {} } }, META);
  deterministic("别的(?<b>.+)", () => {}, META);
  const hit = match("地址匹配 x")!;
  assert.equal(selectHandler(hit, { device: "desktop", uiKind: "web" }), null);
  assert.equal(selectHandler(hit, { device: "android", uiKind: "web" }), null);  // 条目只覆盖 android/app
  assert.equal(selectHandler(hit, { device: "ios", uiKind: "app" }), null);
  assert.equal(selectHandler(hit, { device: "android", uiKind: "app" })?.kind, "webdriver");
  assert.deepEqual(matchBatch([{ keyword: "When", text: "地址匹配 x" }]), [{ pattern: "地址(?<a>.+)", description: "d" }]);  // 无 targets 字段
});

test("地址核对的 webdriver 写法：requires web_context 的条目推出 desktop 无前提加 android / ios 带前提；用伪 ctx 调 handler 两向判定（ADR 0050 决策 1、2）", async () => {
  deterministic('页面地址匹配 "(?<pattern>[^"]+)"', {
    playwright: ({ page }, { pattern }) => { if (!new RegExp(pattern).test(page.url())) throw new DeterministicAssertion("地址不匹配"); },
    webdriver: [{ uiKinds: ["web"], requires: ["web_context"], handler: async (ctx, { pattern }) => ctx.withWebContext(async () => {
      const url = await ctx.driver.getUrl();
      if (!new RegExp(pattern).test(url)) throw new DeterministicAssertion(`地址 ${url} 不匹配 ${pattern}`);
    }) }],
  }, { description: "核对当前页面地址", example: 'Then 页面地址匹配 "/wiki/OpenAI"', keywords: ["Then"] });
  assert.deepEqual(listRegistry()[0].targets, [
    { device: "desktop", ui_kinds: ["web"] },
    { device: "android", ui_kinds: ["web"], requires: ["web_context"] },
    { device: "ios", ui_kinds: ["web"], requires: ["web_context"] },
  ]);
  const hit = match('页面地址匹配 "/wiki/OpenAI"', "Then")!;
  const sel = selectHandler(hit, { device: "android", uiKind: "web" });
  assert.equal(sel?.kind, "webdriver");
  assert.deepEqual((sel as any).requires, ["web_context"]);
  assert.equal(selectHandler(hit, { device: "android", uiKind: "app" }), null);
  const entered: string[] = [];
  const ctx = (url: string) => ({
    driver: { getUrl: async () => url } as any, device: { platform: "android", osVersion: "14", scale: 1 }, uiKind: "web", appId: null, app: null,
    log: () => {}, withWebContext: async <T,>(fn: () => Promise<T> | T) => { entered.push("in"); try { return await fn(); } finally { entered.push("out"); } },
  });
  await (sel as any).fn(ctx("https://x.example/wiki/OpenAI"), hit.groups);
  assert.deepEqual(entered, ["in", "out"]);
  await assert.rejects(() => (sel as any).fn(ctx("https://x.example/other"), hit.groups), DeterministicAssertion);
  assert.deepEqual(entered, ["in", "out", "in", "out"]);  // 抛错也切回
});

// ---- 内建条目的标记与内建导航的设备句柄（ADR 0050 决策 1；0048 决策 7；0020 第 3 条）----

// ADR 0020 第 3 条给出的 Midscene 说明原文（Nova Act 的说明没有分号后的应用目标一句）。
const NAV_DESCRIPTION = "内建导航：整句只是一个地址时直接打开它（网页目标只接受 http(s) 地址；应用目标上经 DeepLink 交给被测应用）";

test("内建导航条目带导航标记、使用方条目不带；标记只在命中结果里，不进自述清单与 matchBatch 的形态（ADR 0050 决策 1）", async () => {
  _restore(BUILTIN);
  deterministic("^使用方条目$", () => {}, META);
  assert.equal(match('"https://x.example/"', "Given")!.builtin, "navigation");
  assert.equal(match("https://x.example/", "When")!.builtin, "navigation");
  assert.equal(match("使用方条目")!.builtin, null);  // 使用方 handler 里自己调导航，这条 step 仍不是导航 step
  for (const e of listRegistry()) {
    assert.deepEqual(Object.keys(e).sort(), ["description", "example", "keywords", "pattern", "targets"], JSON.stringify(e));
  }
  assert.deepEqual(matchBatch([{ keyword: "Given", text: '"https://x.example/"' }]), [{ pattern: ADDRESS_PATTERN, description: NAV_DESCRIPTION }]);
  // 标记取值是封闭集合；内建条目的注册入口与注入通道都不在使用方 import 的公开导出面上
  assert.throws(() => registerBuiltin("assertion" as any, "^x$", () => {}, META), /内建标记/);
  const pub = await import("../index.mjs");
  assert.ok(!("registerBuiltin" in pub) && !("injectDeviceNavigate" in pub), Object.keys(pub).join(","));
});

test("内建导航的目标：桌面网页加 Android、iOS 的网页与应用；说明文字逐字取 ADR 0020 第 3 条的 Midscene 版本；目标都在 worker 自述的 targets 里", async () => {
  _restore(BUILTIN);
  const [nav, ...rest] = listRegistry();
  assert.equal(rest.length, 0, "脚手架只有内建导航一条");
  assert.equal(nav.pattern, ADDRESS_PATTERN);
  assert.deepEqual(nav.targets, [
    { device: "desktop", ui_kinds: ["web"] },
    { device: "android", ui_kinds: ["web", "app"] },
    { device: "ios", ui_kinds: ["web", "app"] },
  ]);
  assert.equal(nav.description, NAV_DESCRIPTION);
  assert.deepEqual(nav.keywords, ["Given", "When"]);
  const { WORKER_TARGETS } = await import("./run-scope.mjs");
  for (const t of nav.targets) {
    const top = WORKER_TARGETS.find((w) => w.device === t.device);
    assert.ok(top && t.ui_kinds.every((k) => top.ui_kinds.includes(k)), `${JSON.stringify(t)} 不在 ${JSON.stringify(WORKER_TARGETS)} 里`);
  }
});

test("WORKER_TARGETS：桌面网页加 Android、iOS 的网页与应用；设备条目的 max_session_s 取自设备常量模块，桌面不带（ADR 0049 决策 1、2、4）", async () => {
  const { WORKER_TARGETS } = await import("./run-scope.mjs");
  const { MAX_SESSION_S } = await import("../device/limits.mjs");
  assert.deepEqual(WORKER_TARGETS, [
    { device: "desktop", ui_kinds: ["web"] },
    { device: "android", ui_kinds: ["web", "app"], max_session_s: MAX_SESSION_S },
    { device: "ios", ui_kinds: ["web", "app"], max_session_s: MAX_SESSION_S },
  ]);
});

/** 任何属性读取都抛错的 ctx：证明内建导航的 webdriver 句柄不经 ctx 取导航原语（ADR 0050 决策 2：ctx 只有七字段）。 */
const UNTOUCHABLE_CTX = new Proxy({}, { get: (_t, k) => { throw new Error(`内建导航不该读 ctx.${String(k)}`); } }) as any;

async function runDeviceNavigation(text: string, device: string, uiKind: string): Promise<void> {
  const hit = match(text, "Given")!;
  const sel = selectHandler(hit, { device, uiKind });
  assert.equal(sel?.kind, "webdriver", `${device}/${uiKind}`);
  assert.deepEqual((sel as any).requires, []);  // 导航不声明前提：网页目标的择路由接缝按探测结论定
  await (sel as any).fn(UNTOUCHABLE_CTX, hit.groups);
}

test("设备上的内建导航经注入通道把地址交给接缝的导航原语、不读 ctx：应用目标任意 scheme 原样交出，网页目标只交 http(s)（ADR 0050 决策 1、0048 决策 7、0020 第 3 条）", async () => {
  _restore(BUILTIN);
  const calls: string[] = [];
  const dispose = injectDeviceNavigate(async (address) => { calls.push(address); });
  try {
    await runDeviceNavigation('"myapp://item/42"', "android", "app");
    await runDeviceNavigation("https://x.example/a", "ios", "app");  // 应用目标上 http(s) 同样经 DeepLink 交给被测应用
    await runDeviceNavigation('"https://x.example/b"', "android", "web");
    await runDeviceNavigation("http://x.example/c", "ios", "web");
    assert.deepEqual(calls, ["myapp://item/42", "https://x.example/a", "https://x.example/b", "http://x.example/c"]);
    await assert.rejects(() => runDeviceNavigation("myapp://item/42", "ios", "web"), /网页目标只能打开 http\(s\) 地址/);
    await assert.rejects(() => runDeviceNavigation('"myapp://item/42', "android", "app"), /引号不配对/);
    assert.equal(calls.length, 4, "被拒的两步都不该交给接缝");
  } finally {
    dispose();
  }
});

test("桌面句柄不经注入通道：内建导航在桌面网页上仍调 ctx.navigate，非 http(s) 地址照旧拒绝", async () => {
  _restore(BUILTIN);
  const device: string[] = [];
  const dispose = injectDeviceNavigate(async (address) => { device.push(address); });
  try {
    const opened: string[] = [];
    const hit = match('"https://x.example/"', "Given")!;
    const sel = selectHandler(hit, { device: "desktop", uiKind: "web" });
    assert.equal(sel?.kind, "playwright");
    const ctx = { page: {} as any, navigate: async (url: string) => { opened.push(url); } };
    await (sel as any).fn(ctx, hit.groups);
    assert.deepEqual(opened, ["https://x.example/"]);
    const bad = match("myapp://item/42", "Given")!;
    await assert.rejects(async () => (selectHandler(bad, { device: "desktop", uiKind: "web" }) as any).fn(ctx, bad.groups), /网页目标只能打开 http\(s\) 地址/);
    assert.deepEqual(device, []);
  } finally {
    dispose();
  }
});

test("注入通道：未注入时设备上的导航记 error、消息是产品语言；同一时刻只认一个接缝；撤销可重复、撤销后回到未注入", async () => {
  _restore(BUILTIN);
  const notReady = (e: Error) => e.message.includes("远程访问会话") && !/ADR|inject|接缝|通道|undefined|null/.test(e.message);
  await assert.rejects(() => runDeviceNavigation('"myapp://x/"', "android", "app"), notReady);
  const dispose = injectDeviceNavigate(async () => {});
  assert.throws(() => injectDeviceNavigate(async () => {}), (e: Error) => !/ADR|inject|接缝|通道/.test(e.message));
  dispose();
  dispose();  // 重复撤销无害
  await assert.rejects(() => runDeviceNavigation('"myapp://x/"', "ios", "app"), notReady);
  const stale = injectDeviceNavigate(async () => {});
  stale();
  const calls: string[] = [];
  const current = injectDeviceNavigate(async (address) => { calls.push(address); });
  stale();  // 旧接缝的撤销函数不撤销后来者
  await runDeviceNavigation('"myapp://y/"', "android", "app");
  assert.deepEqual(calls, ["myapp://y/"]);
  current();
});
