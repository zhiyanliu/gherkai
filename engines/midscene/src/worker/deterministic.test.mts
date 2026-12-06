// 确定性注册表单测（ADR 0022）——node:test via tsx，不连 AWS、不起浏览器。
// 运行：npm test（node --import tsx --test "src/**/*.test.mts"）
import { test, beforeEach } from "node:test";
import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import { midsceneWorkerExit } from "../../testing/worker-exit.mjs";  // 匹配查询的真入口（真子进程）
import { ADDRESS_PATTERN, injectDeviceNavigate } from "./deterministic.steps.mjs";  // 内建导航条目的模式（import 副作用注册的条目被 beforeEach 清掉）
import type { Keyword, WebdriverHandler } from "./deterministic.mjs";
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

/** 抛出物的确切类型、说明与可枚举的自有属性，供与写出的期望整份相比。 */
function described(e: unknown): unknown {
  return e instanceof Error ? { ...e, type: e.constructor, message: e.message } : { thrown: e };
}
/** assert.throws 与 assert.rejects 的校验函数：抛出物与 expected 整份相等。 */
const exactly = (expected: unknown) => (e: unknown): true => {
  assert.deepStrictEqual(described(e), expected);
  return true;
};

/** 具名组的期望：取自正则的匹配结果，按语言规定是没有原型的对象。 */
const groupsOf = (groups: Record<string, string | undefined>): Record<string, string> => Object.assign(Object.create(null), groups);

/** 只有一个 playwright 句柄的条目命中时的句柄集合。 */
const playwrightOnly = (fn: unknown): unknown => ({ playwright: fn, webdriver: [] });

// 内建导航条目的句柄集合：三个句柄函数定义在 deterministic.steps.mts 里、不导出，按引用取自模块求值时的注册表快照，其余逐项写出
const NAV_ENTRY = BUILTIN[0] as { handles: { playwright: unknown; webdriver: Array<{ handler: unknown }> } };
const NAV_HANDLES = {
  playwright: NAV_ENTRY.handles.playwright,
  webdriver: [
    { uiKinds: ["web"], devices: ["android", "ios"], requires: [], handler: NAV_ENTRY.handles.webdriver[0].handler },
    { uiKinds: ["app"], devices: ["android", "ios"], requires: [], handler: NAV_ENTRY.handles.webdriver[1].handler },
  ],
};

test("注册并命中，返回 handler + 具名组", () => {
  const calls: Array<Record<string, string>> = [];
  const handler = (_ctx: unknown, groups: Record<string, string>) => {
    calls.push(groups);
  };
  deterministic('页面地址匹配 "(?<pattern>.+)"', handler, { description: "测试", example: "Then 测试" });
  assert.deepStrictEqual(match('页面地址匹配 "/wiki/OpenAI"'),
    { handles: playwrightOnly(handler), groups: groupsOf({ pattern: "/wiki/OpenAI" }), builtin: null });
});

test("未命中返回 null（走 AI catch-all）", () => {
  deterministic('页面地址匹配 "(?<pattern>.+)"', () => {}, { description: "测试", example: "Then 测试" });
  assert.equal(match("搜索 OpenAI"), null);
});

test("命中多条 → DeterministicConflict（ADR 0022：最多一条）", () => {
  deterministic("地址(?<a>.+)", () => {}, { description: "测试", example: "Then 测试" });
  deterministic("(?<b>地址.+)", () => {}, { description: "测试", example: "Then 测试" });
  assert.throws(() => match("地址匹配 x"), exactly({
    type: DeterministicConflict,
    message: 'step "地址匹配 x" 命中多条确定性模式 ["地址(?<a>.+)", "(?<b>地址.+)"]：一个 step 只能命中一条，请收紧模式',
  }));
});

test("handler 抛 DeterministicAssertion 可被识别为 failed", () => {
  const handler = () => {
    throw new DeterministicAssertion("故意失败");
  };
  deterministic("必假", handler, { description: "测试", example: "Then 测试" });
  const hit = match("必假");
  assert.deepStrictEqual(hit, { handles: playwrightOnly(handler), groups: {}, builtin: null });
  const sel = selectHandler(hit!, { device: "desktop", uiKind: "web" });
  assert.deepStrictEqual(sel, { kind: "playwright", fn: handler });
  assert.throws(() => (sel as any).fn({ page: {} as any }, hit!.groups), exactly({ type: DeterministicAssertion, message: "故意失败" }));
});

test("无具名组 → groups 为空对象", () => {
  const handler = () => {};
  deterministic("固定文本", handler, { description: "测试", example: "Then 测试" });
  assert.deepStrictEqual(match("固定文本"), { handles: playwrightOnly(handler), groups: {}, builtin: null });
});

test("缺元数据注册 fail-loud（ADR 0036：能力必须可发现）", () => {
  const missing = exactly({
    type: Error,
    message: 'deterministic("x") 注册缺 description/example：两者必填——缺了这条 step 不会出现在能力清单里，feature 作者发现不了它',
  });
  assert.throws(() => deterministic("x", () => {}, undefined as any), missing);
  assert.throws(() => deterministic("x", () => {}, { description: "", example: "y" }), missing);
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
  assert.deepStrictEqual(listRegistry(), [
    { pattern: "仅 Then", description: "x", example: "y", keywords: ["Then"], targets: [{ device: "desktop", ui_kinds: ["web"] }] },
    { pattern: "先 When 后 Given", description: "x", example: "y", keywords: ["Given", "When"], targets: [{ device: "desktop", ui_kinds: ["web"] }] },
  ]);
  assert.throws(() => deterministic("a", () => {}, { description: "x", example: "y", keywords: [] }),
    exactly({ type: Error, message: 'deterministic("a") 的 keywords 不能为空：缺省（不传）即接受全部关键字' }));
  assert.throws(() => deterministic("b", () => {}, { description: "x", example: "y", keywords: ["And" as any] }),
    exactly({ type: Error, message: 'deterministic("b") 的 keywords 含未知取值 ["And"]：只能是 ["Given","When","Then"]' }));
  assert.throws(() => deterministic("c", () => {}, { description: "x", example: "y", keywords: ["Then", "Then"] }),
    exactly({ type: Error, message: 'deterministic("c") 的 keywords 有重复：["Then","Then"]' }));
  assert.throws(() => deterministic("d", () => {}, { description: "x", example: "y", keywords: null as any }),
    exactly({ type: Error, message: 'deterministic("d") 的 keywords 不是数组（null 也不行：缺省就不要给这个字段）' }));
  assert.throws(() => deterministic("e", () => {}, { description: "x", example: "y", keywords: "Then" as any }),
    exactly({ type: Error, message: 'deterministic("e") 的 keywords 不是数组（null 也不行：缺省就不要给这个字段）' }));
});

test("match 在命中后核对关键字：不符 → DeterministicKeywordMismatch；不传关键字不核对（兼容）", () => {
  const handler = () => {};
  deterministic("仅给定", handler, { description: "x", example: "y", keywords: ["Given"] });
  const hit = { handles: playwrightOnly(handler), groups: {}, builtin: null };
  assert.deepStrictEqual(match("仅给定", "Given"), hit);
  assert.deepStrictEqual(match("仅给定"), hit);
  assert.throws(() => match("仅给定", "Then"), exactly({
    type: DeterministicKeywordMismatch,
    message: 'step "仅给定" 命中确定性 step「x」，但这条写法只在 Given 下有意义（当前关键字是 Then）：改用这些关键字之一，或改写这一步',
    pattern: "仅给定",
    keywords: ["Given"],
  }));
});

test("matchBatch 的每项是 {keyword, text}：命中但不符 → keyword_mismatch；keyword 为 null 不核对", () => {
  deterministic("仅给定", () => {}, { description: "x", example: "y", keywords: ["Given"] });
  const got = matchBatch([{ keyword: "Given", text: "仅给定" }, { keyword: "Then", text: "仅给定" },
    { keyword: "Then", text: "没命中" }, { keyword: null, text: "仅给定" }]);
  assert.deepStrictEqual(got, [
    { pattern: "仅给定", description: "x" }, { keyword_mismatch: "仅给定", keywords: ["Given"] }, null, { pattern: "仅给定", description: "x" },
  ]);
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
    assert.throws(() => matchBatch(items), exactly({ type: MatchInputError, message: MATCH_INPUT_MISMATCH, name: "MatchInputError" }),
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

/** 夹具里照常回答的每一份输入在本进程里交给 matchQuery 的整份结果（注册表里只有「打开 (?<url>.+)」一条）：命令行工具写出的第一份输入
 *  里「打开 …」那一条命中，其余都没有命中 */
const ANSWERED_IN_PROCESS: Record<string, unknown> = {
  written_by_the_cli: [{ pattern: "打开 (?<url>.+)", description: "x" }, null],
  written_by_the_cli_with_quotes_backslashes_brackets_and_digits_in_text: [null, null, null, null, null],
  trailing_newline: [null],
  escaped_surrogate_pair: [null],
  nesting_32_levels_in_unknown_key: [null],
  number_64_chars_integer_in_unknown_key: [null],
  number_64_chars_fraction_exponent_in_unknown_key: [null],
};

test("匹配查询入口的读法：原始字节按 UTF-8 严格解码，过与 job 行相同的文本预检（嵌套至多 32 层、数字字面量至多 64 个字符），再按标准 JSON 解析；不是 UTF-8 文本、超出文本预检的上限（含 5000 位的数字与十万层的嵌套）、不是 JSON（NaN、Infinity、-Infinity 出现在任何位置）都整批拒绝，恰在上限之内的输入照形态回答或拒绝，命令行工具写出的输入照常回答（字符串里的括号、数字与反斜杠不计入预检）；用例与 Nova 侧共用跨语言夹具，两个 worker 对同一份输入给同一结论（ADR 0036 决策 4）", () => {
  deterministic("打开 (?<url>.+)", () => {}, { description: "x", example: "y" });
  assert.ok(MATCH_CASES.length > 0);
  for (const c of MATCH_CASES) {
    const raw = matchInput(c);
    if (c.accepted) {
      assert.ok(c.name in ANSWERED_IN_PROCESS, `${c.name}：照常回答的输入要在 ANSWERED_IN_PROCESS 里写出期望`);
      assert.deepStrictEqual(matchQuery(raw), ANSWERED_IN_PROCESS[c.name], c.name);
    } else {
      assert.throws(() => matchQuery(raw), exactly({ type: MatchInputError, message: MATCH_INPUT_MISMATCH, name: "MatchInputError" }), c.name);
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
  // 那一句与协议版本只写这一份：本侧的两个常量与夹具（Nova 侧把它的常量与夹具相比）都与它相比，一侧改了而另一侧没跟上时，改这份
  // 字面量只能让其中一侧通过。本文件其余用例引用 MATCH_INPUT_MISMATCH，字面值在这里钉住。协议版本按类型严格比：常量写成 "2" 时不相等
  const refusal = { match_input_mismatch: "匹配查询的输入不合这个 worker 的 worker 协议版本 2 的形态，没有回答。", worker_protocol_version: 2 };
  assert.deepStrictEqual({ match_input_mismatch: MATCH_INPUT_MISMATCH, worker_protocol_version: WORKER_PROTOCOL_VERSION }, refusal);
  assert.deepStrictEqual({ match_input_mismatch: fx.match_input_mismatch, worker_protocol_version: fx.worker_protocol_version }, refusal);
});


test("matchBatch：命中/未命中/冲突结构化返回（ADR 0036 决策 4，冲突不抛）", () => {
  deterministic('页面地址匹配 "(?<p>[^"]+)"', () => {}, { description: "断言 URL", example: "Then …" });
  deterministic("地址(?<a>.+)", () => {}, { description: "x", example: "y" });
  const got = matchBatch(['页面地址匹配 "x"', "无关文本", "地址什么的"].map((text) => ({ keyword: null, text })));
  assert.deepStrictEqual(got, [
    { conflict: ['页面地址匹配 "(?<p>[^"]+)"', "地址(?<a>.+)"] }, null, { pattern: "地址(?<a>.+)", description: "x" },
  ]);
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
  // 清单整份：模式、说明与示例是注册时给的，keywords 取夹具写出的规范顺序，条目只有 playwright 句柄、目标是桌面网页
  assert.deepStrictEqual(listRegistry(), reg.entries.map((e, i) => ({
    pattern: sub(e.pattern), description: e.description, example: e.example, keywords: reg.expected_keywords[i],
    targets: [{ device: "desktop", ui_kinds: ["web"] }],
  })));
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

/** 跨语言夹具里每条非法注册在这一侧报出的整句（模式是 "p"；字段名是 TS 注册面的写法，如 uiKinds）。 */
const HANDLES_REFUSED: Record<string, string> = {
  "未知句柄种类": 'deterministic("p") 的 handlers 含未知句柄种类 ["puppeteer"]：只能是 ["playwright","webdriver"]',
  "空 handlers": 'deterministic("p") 的 handlers 没有任何句柄：至少给 playwright 或 webdriver 之一',
  "playwright 不是函数": 'deterministic("p") 的 playwright 句柄不是函数',
  "webdriver 空列表": 'deterministic("p") 的 webdriver 条目列表不能为空：缺省（不给 webdriver 键）即没有设备句柄',
  "条目含未知字段": 'deterministic("p") 的 webdriver 条目含未知字段 ["platform"]：只能是 ["uiKinds","devices","requires","handler"]',
  "条目缺 handler": 'deterministic("p") 的 webdriver 条目缺 handler 或 handler 不是函数',
  "条目 handler 不是函数": 'deterministic("p") 的 webdriver 条目缺 handler 或 handler 不是函数',
  "ui_kinds 未知取值": 'deterministic("p") 的 webdriver 条目 uiKinds 含未知取值 ["desktop"]：只能是 ["web","app"]',
  "devices 未知取值": 'deterministic("p") 的 webdriver 条目 devices 含未知取值 ["desktop"]：只能是 ["android","ios"]',
  "requires 未知取值": 'deterministic("p") 的 webdriver 条目 requires 含未知取值 ["gps"]：只能是 ["web_context"]',
  "ui_kinds 空列表": 'deterministic("p") 的 webdriver 条目 uiKinds 不能为空：缺省（不给）即全部取值',
  "devices 有重复": 'deterministic("p") 的 webdriver 条目 devices 有重复：["ios","ios"]',
  "web_context 配 app": 'deterministic("p") 的 webdriver 条目声明了 requires web_context，uiKinds 必须恰为 ["web"]（应用目标固定原生上下文，前提没有定义）',
  "web_context 配缺省 ui_kinds":
    'deterministic("p") 的 webdriver 条目声明了 requires web_context，uiKinds 必须恰为 ["web"]（应用目标固定原生上下文，前提没有定义）',
  "两个条目覆盖同一组合（requires 相同）": 'deterministic("p") 的两个 webdriver 条目覆盖同一个（设备, 界面类型）组合 android/web：'
    + "一个 step 在一个目标上只能有一份实现，不论 requires 是否相同",
  "两个条目覆盖同一组合（requires 不同也拒：不是带前提加兜底）": 'deterministic("p") 的两个 webdriver 条目覆盖同一个（设备, 界面类型）组合 android/web：'
    + "一个 step 在一个目标上只能有一份实现，不论 requires 是否相同",
  "ui_kinds 显式 null 不是缺省": 'deterministic("p") 的 webdriver 条目 uiKinds 不是数组（null 也不行：缺省就不要给这个字段）',
  "devices 显式 null 不是缺省": 'deterministic("p") 的 webdriver 条目 devices 不是数组（null 也不行：缺省就不要给这个字段）',
  "requires 显式 null 不是缺省": 'deterministic("p") 的 webdriver 条目 requires 不是数组（null 也不行：缺省就不要给这个字段）',
  "devices 空列表": 'deterministic("p") 的 webdriver 条目 devices 不能为空：缺省（不给）即全部取值',
  "ui_kinds 有重复": 'deterministic("p") 的 webdriver 条目 uiKinds 有重复：["web","web"]',
  "requires 有重复": 'deterministic("p") 的 webdriver 条目 requires 有重复：["web_context","web_context"]',
};

test("多句柄注册的跨语言对拍：同一组注册输入推出的 targets 与 Nova 侧逐字节一致；非法输入两侧都在注册期失败（ADR 0050 决策 1）", () => {
  const fx = JSON.parse(fs.readFileSync(HANDLES_FIXTURE, "utf8")) as {
    valid: Array<{ name: string; handlers: unknown; targets: unknown }>;
    invalid: Array<{ name: string; handlers: unknown; error_contains: string }>;
  };
  for (const c of fx.valid) {
    _clear();
    deterministic("p", toHandlers(c.handlers), META);
    assert.deepStrictEqual(listRegistry(),
      [{ pattern: "p", description: "d", example: "Given e", keywords: ["Given", "When", "Then"], targets: c.targets }], c.name);
  }
  // 夹具只给出与字段名方言无关的片段（两侧共用）；这一侧的整句逐条写在 HANDLES_REFUSED 里，并核对它含夹具的片段
  assert.deepStrictEqual(Object.keys(HANDLES_REFUSED).sort(), fx.invalid.map((c) => c.name).sort(), "每条非法输入都要写出整句");
  for (const c of fx.invalid) {
    assert.ok(HANDLES_REFUSED[c.name].includes(c.error_contains), `${c.name}：写出的整句应含夹具的片段「${c.error_contains}」`);
    _clear();
    assert.throws(() => deterministic("p", toHandlers(c.handlers), META),
      exactly({ type: Error, message: HANDLES_REFUSED[c.name] }), c.name);
    assert.deepStrictEqual(listRegistry(), [], `${c.name}：注册失败不该留下条目`);
  }
});

test("单函数写法保持有效：targets 恰为 desktop/web，selectHandler(desktop/web) 返回它本身（ADR 0050 决策 1；0049 决策 2）", () => {
  const fn = () => {};
  deterministic("单函数", fn, META);
  assert.deepStrictEqual(listRegistry(),
    [{ pattern: "单函数", description: "d", example: "Given e", keywords: ["Given", "When", "Then"], targets: [{ device: "desktop", ui_kinds: ["web"] }] }]);
  const hit = match("单函数")!;
  assert.deepEqual(selectHandler(hit, { device: "desktop", uiKind: "web" }), { kind: "playwright", fn });
  assert.equal(selectHandler(hit, { device: "desktop", uiKind: "app" }), null);  // 桌面只有网页：别的界面类型取不到 playwright 句柄
  assert.equal(selectHandler(hit, { device: "android", uiKind: "web" }), null);
});

test("不顺延红线：命中与目标无关——只写 webdriver 的 A 与写 playwright 的 B 同时命中仍是冲突；只命中 A 时桌面上取不到句柄返回 null、不回落到 B；matchBatch 形态不变", () => {
  deterministic("地址(?<a>.+)", { webdriver: { uiKinds: ["app"], devices: ["android"], handler: () => {} } }, META);
  deterministic("(?<b>地址.+)", () => {}, META);
  assert.throws(() => match("地址匹配 x"), exactly({
    type: DeterministicConflict,
    message: 'step "地址匹配 x" 命中多条确定性模式 ["地址(?<a>.+)", "(?<b>地址.+)"]：一个 step 只能命中一条，请收紧模式',
  }));
  _clear();
  const onlyAndroidApp = () => {};
  deterministic("地址(?<a>.+)", { webdriver: { uiKinds: ["app"], devices: ["android"], handler: onlyAndroidApp } }, META);
  deterministic("别的(?<b>.+)", () => {}, META);
  const hit = match("地址匹配 x")!;
  assert.equal(selectHandler(hit, { device: "desktop", uiKind: "web" }), null);
  assert.equal(selectHandler(hit, { device: "android", uiKind: "web" }), null);  // 条目只覆盖 android/app
  assert.equal(selectHandler(hit, { device: "ios", uiKind: "app" }), null);
  assert.deepStrictEqual(selectHandler(hit, { device: "android", uiKind: "app" }), { kind: "webdriver", fn: onlyAndroidApp, requires: [] });
  assert.deepEqual(matchBatch([{ keyword: "When", text: "地址匹配 x" }]), [{ pattern: "地址(?<a>.+)", description: "d" }]);  // 无 targets 字段
});

test("地址核对的 webdriver 写法：requires web_context 的条目推出 desktop 无前提加 android / ios 带前提；用伪 ctx 调 handler 两向判定（ADR 0050 决策 1、2）", async () => {
  const onDevice: WebdriverHandler = async (ctx, { pattern }) => ctx.withWebContext(async () => {
    const url = await ctx.driver.getUrl();
    if (!new RegExp(pattern).test(url)) throw new DeterministicAssertion(`地址 ${url} 不匹配 ${pattern}`);
  });
  deterministic('页面地址匹配 "(?<pattern>[^"]+)"', {
    playwright: ({ page }, { pattern }) => { if (!new RegExp(pattern).test(page.url())) throw new DeterministicAssertion("地址不匹配"); },
    webdriver: [{ uiKinds: ["web"], requires: ["web_context"], handler: onDevice }],
  }, { description: "核对当前页面地址", example: 'Then 页面地址匹配 "/wiki/OpenAI"', keywords: ["Then"] });
  assert.deepStrictEqual(listRegistry(), [{
    pattern: '页面地址匹配 "(?<pattern>[^"]+)"', description: "核对当前页面地址", example: 'Then 页面地址匹配 "/wiki/OpenAI"', keywords: ["Then"],
    targets: [
      { device: "desktop", ui_kinds: ["web"] },
      { device: "android", ui_kinds: ["web"], requires: ["web_context"] },
      { device: "ios", ui_kinds: ["web"], requires: ["web_context"] },
    ],
  }]);
  const hit = match('页面地址匹配 "/wiki/OpenAI"', "Then")!;
  const sel = selectHandler(hit, { device: "android", uiKind: "web" });
  assert.deepStrictEqual(sel, { kind: "webdriver", fn: onDevice, requires: ["web_context"] });
  assert.equal(selectHandler(hit, { device: "android", uiKind: "app" }), null);
  const entered: string[] = [];
  const ctx = (url: string) => ({
    driver: { getUrl: async () => url } as any, device: { platform: "android", osVersion: "14", scale: 1 }, uiKind: "web", appId: null, app: null,
    log: () => {}, withWebContext: async <T,>(fn: () => Promise<T> | T) => { entered.push("in"); try { return await fn(); } finally { entered.push("out"); } },
  });
  await (sel as any).fn(ctx("https://x.example/wiki/OpenAI"), hit.groups);
  assert.deepEqual(entered, ["in", "out"]);
  await assert.rejects(() => (sel as any).fn(ctx("https://x.example/other"), hit.groups),
    exactly({ type: DeterministicAssertion, message: "地址 https://x.example/other 不匹配 /wiki/OpenAI" }));
  assert.deepEqual(entered, ["in", "out", "in", "out"]);  // 抛错也切回
});

// ---- 内建条目的标记与内建导航的设备句柄（ADR 0050 决策 1；0048 决策 7；0020 第 3 条）----

// ADR 0020 第 3 条给出的 Midscene 说明原文（Nova Act 的说明没有分号后的应用目标一句）。
const NAV_DESCRIPTION = "内建导航：整句只是一个地址时直接打开它（网页目标只接受 http(s) 地址；应用目标上经 DeepLink 交给被测应用）";

// 内建导航的目标与 worker 自述的顶层 targets 是同一组目标与界面类型，只写这一份：内建导航的自述条目与 WORKER_TARGETS 都与它相比。
// worker 增减目标而内建导航没有跟上（或者反过来）时，改这份字面量只能让其中一侧通过
const NAVIGATION_TARGETS = [
  { device: "desktop", ui_kinds: ["web"] },
  { device: "android", ui_kinds: ["web", "app"] },
  { device: "ios", ui_kinds: ["web", "app"] },
];

test("内建导航条目带导航标记、使用方条目不带；标记只在命中结果里，不进自述清单与 matchBatch 的形态（ADR 0050 决策 1）", async () => {
  _restore(BUILTIN);
  const userHandler = () => {};
  deterministic("^使用方条目$", userHandler, META);
  assert.deepStrictEqual(match('"https://x.example/"', "Given"),
    { handles: NAV_HANDLES, groups: groupsOf({ q1: '"', url: "https://x.example/", q2: '"' }), builtin: "navigation" });
  assert.deepStrictEqual(match("https://x.example/", "When"),
    { handles: NAV_HANDLES, groups: groupsOf({ q1: "", url: "https://x.example/", q2: undefined }), builtin: "navigation" });
  // 使用方 handler 里自己调导航，这条 step 仍不是导航 step
  assert.deepStrictEqual(match("使用方条目"), { handles: playwrightOnly(userHandler), groups: {}, builtin: null });
  // 自述清单里只有五个键，不带内建标记
  assert.deepStrictEqual(listRegistry(), [
    { pattern: NAVIGATION_PATTERN, description: NAV_DESCRIPTION, example: 'Given "https://www.wikipedia.org/"', keywords: ["Given", "When"],
      targets: NAVIGATION_TARGETS },
    { pattern: "^使用方条目$", description: "d", example: "Given e", keywords: ["Given", "When", "Then"], targets: [{ device: "desktop", ui_kinds: ["web"] }] },
  ]);
  assert.deepStrictEqual(matchBatch([{ keyword: "Given", text: '"https://x.example/"' }]), [{ pattern: NAVIGATION_PATTERN, description: NAV_DESCRIPTION }]);
  // 标记取值是封闭集合；内建条目的注册入口与注入通道都不在使用方 import 的公开导出面上（导出面恰是这两个名字）
  assert.throws(() => registerBuiltin("assertion" as any, "^x$", () => {}, META),
    exactly({ type: Error, message: '内建条目的内建标记 "assertion" 不是已知取值：只能是 ["navigation"]' }));
  const pub = await import("../index.mjs");
  assert.deepStrictEqual(Object.keys(pub).sort(), ["DeterministicAssertion", "deterministic"]);
});

test("内建导航的目标：桌面网页加 Android、iOS 的网页与应用；说明文字逐字取 ADR 0020 第 3 条的 Midscene 版本；目标都在 worker 自述的 targets 里", async () => {
  _restore(BUILTIN);
  // 脚手架只有内建导航一条；它的目标与下一条用例里 WORKER_TARGETS 的目标都与 NAVIGATION_TARGETS 相比，所以都在 worker 自述的 targets 里
  assert.deepStrictEqual(listRegistry(), [{
    pattern: NAVIGATION_PATTERN, description: NAV_DESCRIPTION, example: 'Given "https://www.wikipedia.org/"', keywords: ["Given", "When"],
    targets: NAVIGATION_TARGETS,
  }]);
});

test("WORKER_TARGETS：桌面网页加 Android、iOS 的网页与应用；设备条目的 max_session_s 取自设备常量模块，桌面不带（ADR 0049 决策 1、2、4）", async () => {
  const { WORKER_TARGETS } = await import("./run-scope.mjs");
  const { MAX_SESSION_S } = await import("../device/limits.mjs");
  // 目标与界面类型取 NAVIGATION_TARGETS（与内建导航的目标同一份字面量），设备条目另带会话上限
  assert.deepStrictEqual(WORKER_TARGETS,
    NAVIGATION_TARGETS.map((t) => (t.device === "desktop" ? t : { ...t, max_session_s: MAX_SESSION_S })));
});

/** 任何属性读取都抛错的 ctx：证明内建导航的 webdriver 句柄不经 ctx 取导航原语（ADR 0050 决策 2：ctx 只有七字段）。 */
const UNTOUCHABLE_CTX = new Proxy({}, { get: (_t, k) => { throw new Error(`内建导航不该读 ctx.${String(k)}`); } }) as any;

async function runDeviceNavigation(text: string, device: string, uiKind: string): Promise<void> {
  const hit = match(text, "Given")!;
  const sel = selectHandler(hit, { device, uiKind });
  // 取的是这个界面类型的那个 webdriver 条目；导航不声明前提：网页目标的择路由接缝按探测结论定
  const entry = NAV_HANDLES.webdriver[uiKind === "web" ? 0 : 1];
  assert.deepStrictEqual(sel, { kind: "webdriver", fn: entry.handler, requires: [] }, `${device}/${uiKind}`);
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
    await assert.rejects(() => runDeviceNavigation("myapp://item/42", "ios", "web"),
      exactly({ type: Error, message: '网页目标只能打开 http(s) 地址，这一步写的是 myapp:// 地址："myapp://item/42"' }));
    await assert.rejects(() => runDeviceNavigation('"myapp://item/42', "android", "app"),
      exactly({ type: Error, message: '地址两侧的引号不配对："\\"myapp://item/42"——要么都加双引号，要么都不加' }));
    // 被拒的两步都不该交给接缝
    assert.deepStrictEqual(calls, ["myapp://item/42", "https://x.example/a", "https://x.example/b", "http://x.example/c"]);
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
    assert.deepStrictEqual(sel, { kind: "playwright", fn: NAV_HANDLES.playwright });
    const ctx = { page: {} as any, navigate: async (url: string) => { opened.push(url); } };
    await (sel as any).fn(ctx, hit.groups);
    assert.deepEqual(opened, ["https://x.example/"]);
    const bad = match("myapp://item/42", "Given")!;
    await assert.rejects(async () => (selectHandler(bad, { device: "desktop", uiKind: "web" }) as any).fn(ctx, bad.groups),
      exactly({ type: Error, message: '网页目标只能打开 http(s) 地址，这一步写的是 myapp:// 地址："myapp://item/42"' }));
    assert.deepEqual(device, []);
  } finally {
    dispose();
  }
});

test("注入通道：未注入时设备上的导航记 error、消息是产品语言；同一时刻只认一个接缝；撤销可重复、撤销后回到未注入", async () => {
  _restore(BUILTIN);
  // 说明是产品语言的整句：说远程访问会话与地址，不带内部机制名
  const notReady = exactly({ type: Error, message: '当前没有可用的远程访问会话，无法打开地址："myapp://x/"' });
  await assert.rejects(() => runDeviceNavigation('"myapp://x/"', "android", "app"), notReady);
  const dispose = injectDeviceNavigate(async () => {});
  assert.throws(() => injectDeviceNavigate(async () => {}),
    exactly({ type: Error, message: "这个 worker 进程已经连着一个远程访问会话，不能再接入第二个" }));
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
