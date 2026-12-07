// evidence 单测（ADR 0042 决策一/二/六，对称 Nova 的 fixture 映射测试）：
// ① 引擎映射对**真产物裁成的 fixture**（sdkVersion 1.9.8 的 ReportActionDump，两个 execution：Act 与 Boolean）
//    ——格式漂移在升 @midscene/web 后运行测试时变红（决策六第 2 道防线）；
// ② 截图：路径由 id + 扩展名拼、`after-calling` 优先、按 id 去重、上界 K/M；
// ③ scenario 键派生（确定性 + 不二次撞名）；
// ④ best-effort（决策二）：落盘/上传抛 → step_done 照发、无 evidence ref、status 不变；不传 logFn 时失败日志的缺省出口
//    写出前脱敏（ADR 0035 决策 5）；
// ⑤ 截图字节的时机（决策一「上传时机分两类」）：引用到的截图路径随 ref 一起回传，runStep 在 step_done
//    **emit 之后**才交给上传器的后台队列（顺序反了就等于把字节压回判定前面）；
// ⑥ 设备目标的例外（ADR 0051 决策 8；ADR 0042 决策一）：界面快照的键落到 evidence 顶层，确定性与导航 step 在
//    failed / error 时也产（acts 为空数组）、passed 不产，原始控件树的 URI 由 refFor 算出、文件随截图一起回传入队；
//    桌面快照不带设备键，桌面 evidence 与引入快照之前逐字节一致。
// 纯逻辑 + 本地临时目录，不起浏览器、不连 AWS。运行：npm test（只执行本文件的命令见 DEVELOPMENT.md「测试」节）。
import { test } from "node:test";
import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";

import {
  buildEvidence, scenarioKey, evidenceFile, screenshotsDir, executionsLength,
  stepEvidenceRef,
  type EvidenceDoc, type EvidenceHook, type EvidenceUploader,
} from "./evidence.mjs";
import type { Snapshot } from "./surface.mjs";
import { captureStderr, jsonValue, readText } from "../../testing/worker-exit.mjs";

// ---- 夹具与工具 ----

const FIXTURE = JSON.parse(
  fs.readFileSync(new URL("./fixtures/midscene_dump.json", import.meta.url), "utf-8"),
) as { executions: unknown[] };

const RUN_DIR = "/tmp/run/midscene-run";  // 只参与拼路径，不落盘（映射是纯函数）
const STEP = { index: 2, keyword: "Then", text: "页面上出现『订单提交成功』字样" };
// 桌面接缝给的快照：只有地址两键（AI step 末的 page.url()），不带 step_kind，evidence 因此不加设备键。
const DESKTOP_SNAP: Snapshot = { url: "https://shop.example.com/cart", url_missing: null };

// 截图 uri：本机后端上传器就是这么拼的（file:// + 绝对路径），这里写法相同以便断言路径本身。
function fileRef(p: string): string {
  return `file://${p}`;
}

function build(over: Partial<Parameters<typeof buildEvidence>[0]> = {}): EvidenceDoc {
  return buildEvidence({
    scopeId: "features/order.feature:6",
    scenarioId: "features/order.feature:12",
    step: STEP,
    status: "passed",
    message: null,
    executions: [],
    prompt: "页面上出现『订单提交成功』字样",
    votes: [],
    snapshot: DESKTOP_SNAP,
    error: null,
    runDir: RUN_DIR,
    refFor: fileRef,
    ...over,
  });
}

// 合成 task：只带映射用到的字段（结构类型即契约）。shot=id → 该 task 的「动作前」截图；after=id → recorder 的「动作后」截图。
function task(o: {
  type?: string; subType?: string; param?: unknown; thought?: string; output?: unknown;
  errorMessage?: string; shot?: string; after?: string; ext?: string;
} = {}): unknown {
  const mk = (id: string) => ({ type: "midscene_screenshot_ref", id, mimeType: o.ext === "png" ? "image/png" : "image/jpeg" });
  return {
    type: o.type ?? "Planning", subType: o.subType ?? "Plan", param: o.param, thought: o.thought,
    output: o.output, errorMessage: o.errorMessage,
    uiContext: o.shot ? { screenshot: mk(o.shot) } : undefined,
    recorder: o.after ? [{ type: "screenshot", timing: "after-calling", screenshot: mk(o.after) }] : undefined,
  };
}
const exec = (...tasks: unknown[]) => ({ name: "Act - x", tasks });

const shotPath = (id: string, ext = "jpeg") => path.join(RUN_DIR, "report", "screenshots", `${id}.${ext}`);

// ---- 期望的整份文档：字面量的骨架，各键取 build() 的缺省输入，用例只写出与缺省不同的那几项 ----

function frame(o: Record<string, unknown> = {}): Record<string, unknown> {
  return { url: null, thought: null, actions: [], screenshot: null, ...o };
}

function act(o: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    index: 0, prompt: "页面上出现『订单提交成功』字样", vote: null, url: "https://shop.example.com/cart",
    frames: [], result: null, error: null, time_worked_s: null, ...o,
  };
}

function docOf(o: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    schema_version: 1, engine: "midscene", scope_id: "features/order.feature:6", scenario_id: "features/order.feature:12",
    step_index: 2, step: { keyword: "Then", text: "页面上出现『订单提交成功』字样" }, status: "passed", message: null, acts: [], ...o,
  };
}

/** 合成 task 缺省的 actions：名取 type/subType（Planning/Plan），没有 param 时 args 为 null。 */
const plan = [{ name: "Planning/Plan", args: null }];

// 真产物 fixture 映射出的两个 act（字面量，取自 fixture 的 task）：Act 的四个 task 是 Planning/Plan、Planning/Locate、
// Action Space/Tap、Planning/Plan，Boolean 一个 task。thought 按值判：两个 Plan 的推理在 output.thought，Locate 的 thought 是空串、
// Tap 没有 thought，都为 null；Boolean 取 task.thought。args 是 param 原样。result 取末个 task 的 output。
const ACT_SHOT_FIRST = "0c9037e6-a712-437c-adfb-c49f08c34108";   // Act 首个 task 的动作前截图
const ACT_SHOT_LAST = "c1b23df2-e0ea-435c-9e1e-7bf0b6dbeb9c";    // Act 末个 task 的动作后截图（与它的动作前截图不同）
const BOOLEAN_SHOT = "70fca642-ba3e-449d-83b0-635becdd6ec3";
const PLAN_THOUGHT = 'The user instruction is to click the "提交订单" button. I can see this button clearly in the screenshot, located '
  + "at the top left of the interface. Since this is the first action to be executed and there are no previous actions to consider, "
  + "I will proceed with clicking this button as instructed.";
const DONE_THOUGHT = 'The user\'s instruction was to click the "提交订单" button. According to the screenshot, the button has been '
  + 'successfully clicked, as indicated by the message "订单提交成功" (Order submitted successfully) displayed on the screen. '
  + "This confirms that the task has been completed as requested. No further actions are required.";
const BOOLEAN_THOUGHT = 'The screenshot clearly displays the text "订单提交成功" on the page. This matches the condition specified in '
  + 'the DATA_DEMAND, which asks whether the phrase "订单提交成功" appears on the page. Since it is visibly present, the Boolean '
  + "value should be true.";
const PLAN_ARGS = { userInstruction: "点击『提交订单』按钮", imagesIncludeCount: 1, deepThink: false };
const TAP_TARGET = { rect: { left: 7, top: 129, width: 67, height: 23 }, center: [40, 140], description: "提交订单 button" };

interface FixtureActOpts {
  index?: number;
  vote?: boolean | null;
  url?: string | null;
  /** failed / error 的截图上界：Act 的首帧（首个含 thought 的帧）也配截图；passed 只留各 act 的末帧。 */
  failed?: boolean;
  /** 截图 id → 写进文档的 uri；缺省是 RUN_DIR 下的 file:// */
  shot?: (id: string) => string;
  error?: string | null;
}

/** fixture 第一个 execution（Act）映射出的 act。 */
function fixtureActAct(o: FixtureActOpts = {}): Record<string, unknown> {
  const shot = o.shot ?? ((id: string) => fileRef(shotPath(id)));
  return act({
    index: o.index ?? 0, vote: o.vote ?? null, url: o.url === undefined ? "https://shop.example.com/cart" : o.url,
    frames: [
      frame({ thought: PLAN_THOUGHT, actions: [{ name: "Planning/Plan", args: PLAN_ARGS }], screenshot: o.failed ? shot(ACT_SHOT_FIRST) : null }),
      frame({ actions: [{ name: "Planning/Locate", args: { prompt: "提交订单 button", bbox: [5, 177, 50, 207], locatedPixelBbox: [7, 129, 73, 151] } }] }),
      frame({ actions: [{ name: "Action Space/Tap", args: { locate: TAP_TARGET } }] }),
      frame({ thought: DONE_THOUGHT, actions: [{ name: "Planning/Plan", args: PLAN_ARGS }], screenshot: shot(ACT_SHOT_LAST) }),
    ],
    result: { actions: [], log: "", thought: DONE_THOUGHT, yamlFlow: [], output: "订单已成功提交", shouldContinuePlanning: false },
    error: o.error ?? null,
  });
}

/** fixture 第二个 execution（Boolean）映射出的 act。 */
function fixtureBooleanAct(o: FixtureActOpts = {}): Record<string, unknown> {
  const shot = o.shot ?? ((id: string) => fileRef(shotPath(id)));
  return act({
    index: o.index ?? 1, vote: o.vote ?? null, url: o.url === undefined ? "https://shop.example.com/cart" : o.url,
    frames: [frame({
      thought: BOOLEAN_THOUGHT,
      actions: [{ name: "Insight/Boolean", args: { domIncluded: false, dataDemand: "页面上出现『订单提交成功』字样" } }],
      screenshot: shot(BOOLEAN_SHOT),
    })],
    result: true, error: o.error ?? null,
  });
}

/** fixture 两个 execution 映射出的两个 act；votes 是两个 act 各自的票。 */
function fixtureActs(o: Omit<FixtureActOpts, "index" | "vote"> & { votes?: [boolean | null, boolean | null] } = {}): unknown[] {
  return [fixtureActAct({ ...o, vote: o.votes?.[0] ?? null }), fixtureBooleanAct({ ...o, vote: o.votes?.[1] ?? null })];
}

// ---- ① 引擎映射（真产物 fixture）----

test("映射：fixture 两个 execution → 两个 act，文档骨架按 schema 填齐", () => {
  const doc = build({ executions: FIXTURE.executions, status: "failed", message: "AI 断言未过多数票（0/1）：…", votes: [null, false] });
  // prompt 取 worker 自己构造的指令，**不取** execution.name（那是 SDK 展示名「Act - …」/「Boolean - …」）；time_worked_s 在 Midscene
  // 恒 null（per-task timing 是另一种量）；动作 act 无票、断言 act 那一票
  assert.deepStrictEqual(doc, docOf({
    status: "failed", message: "AI 断言未过多数票（0/1）：…", acts: fixtureActs({ votes: [null, false], failed: true }),
  }));
});

test("映射：act 的 frames 逐 task 一条，actions 名取 type/subType，args 是 param 原样；thought 按值判——Insight/Boolean 取 task.thought，Planning/Plan 回落 output.thought，Locate 空串 / Tap 无 → null；result 取末个 task 的 output（Boolean 的 output 即那一票的布尔）", () => {
  const doc = build({ executions: FIXTURE.executions });
  // args 原样透传（内部键随 SDK、不属本契约）；逐 frame URL 仅 Nova 有，Midscene 恒 null；Plan 的推理在 output.thought（实际运行核出）；
  // Act 的末 task 是 Planning/Plan，其 output 原样（含 actions/log/thought）
  assert.deepStrictEqual(doc, docOf({ acts: fixtureActs() }));
});

test("映射：output=false 不被 ?? 吞成 null（判否那一票的 result 必须是 false）", () => {
  const doc = build({ executions: [exec(task({ type: "Insight", subType: "Boolean", output: false, thought: "no" }))] });
  assert.deepStrictEqual(doc, docOf({
    acts: [act({ frames: [frame({ thought: "no", actions: [{ name: "Insight/Boolean", args: null }] })], result: false })],
  }));
});

test("映射：error 取首个非空 errorMessage；无 errorMessage 时末个 act 兜住抛出的异常", () => {
  const boom = exec(task({ subType: "Plan" }), task({ subType: "Locate", errorMessage: "Element not found" }), task({ errorMessage: "后一个不该被取" }));
  const doc = build({ status: "error", executions: [exec(task()), boom], error: "ActError: timeout", votes: [] });
  // 首个非空 errorMessage 优先于抛出的异常文本；非末 act 且自身无 errorMessage 时为 null（不把异常抄给已完成的前一票）
  assert.deepStrictEqual(doc, docOf({
    status: "error",
    acts: [
      act({ frames: [frame({ actions: plan })] }),
      act({
        index: 1,
        frames: [frame({ actions: plan }), frame({ actions: [{ name: "Planning/Locate", args: null }] }), frame({ actions: plan })],
        error: "Element not found",
      }),
    ],
  }));
  // 全无 errorMessage 时：只有**末** act 兜住抛出的异常（抛的那一刻正在运行的就是它）
  const doc2 = build({ status: "error", executions: [exec(task()), exec(task())], error: "ActError: timeout" });
  assert.deepStrictEqual(doc2, docOf({
    status: "error",
    acts: [act({ frames: [frame({ actions: plan })] }), act({ index: 1, frames: [frame({ actions: plan })], error: "ActError: timeout" })],
  }));
});

test("映射：多行超长 errorMessage 压成一行有界文本（与 step_done.message 格式相同）", () => {
  // SDK 的 errorMessage 与抛出异常的 message 同源（Playwright 的「一句原因 + 多行 call log」），act.error
  // 无论从哪条来源填，形状都必须一样——否则 explain / 报告页的「原因」会因来源不同而一行 / 上千字符不定。
  const firstLine = "Element not found：等" + "候元素可见".repeat(100);  // 首行本身就超上界
  const raw = `\n  ${firstLine}  \n=========== logs ===========\n  waiting for locator("#x")\n`;
  const doc = build({ status: "error", executions: [exec(task({ errorMessage: raw }))], error: "TimeoutError: x", votes: [] });
  // 原因是一行：首个非空行去掉首尾空白、封顶 300 个字符，之后的 call log 不进 error
  assert.deepStrictEqual(doc, docOf({ status: "error", acts: [act({ frames: [frame({ actions: plan })], error: firstLine.slice(0, 300) })] }));
});

test("映射：errorMessage 压成一行后为空串即判空——act.error 取异常兜底、该帧不算出错帧", () => {
  // U+0085 不在 JS 的 `\s` 里、trim() 不去它，但它在一行化规则的空白字符集 W 里：按 trim() 判非空会把它当原因、
  // 与 Nova 对同一段文本的判据（压成一行后是否为空串）分叉（ADR 0042 决策一「一行化规则」）
  for (const blank of ["\u0085", " \u2028\ufeff", "\u001f\n\u3000"]) {
    const doc = build({ status: "error", executions: [exec(task({ errorMessage: blank }))], error: "ActError: timeout", votes: [] });
    assert.deepStrictEqual(doc, docOf({ status: "error", acts: [act({ frames: [frame({ actions: plan })], error: "ActError: timeout" })] }),
      `errorMessage ${JSON.stringify(blank)} 判空，末个 act 兜住抛出的异常`);
    const failed = build({
      status: "failed",
      executions: [exec(task({ shot: "s0" }), task({ shot: "s1", errorMessage: blank }), task({ shot: "s2" }))],
    });
    // 判空的帧不作出错帧配截图：只有末帧一张
    assert.deepStrictEqual(failed, docOf({
      status: "failed",
      acts: [act({ frames: [frame({ actions: plan }), frame({ actions: plan }), frame({ actions: plan, screenshot: fileRef(shotPath("s2")) })] })],
    }), JSON.stringify(blank));
  }
});

test("映射：抛错早于任何 execution 落账 → 仍留一条只带 error 的 act（frames 空是 SDK 事实）", () => {
  const doc = build({ status: "error", executions: [], error: "TargetClosedError: closed", votes: [] });
  assert.deepStrictEqual(doc, docOf({ status: "error", acts: [act({ error: "TargetClosedError: closed" })] }));
});

test("映射：容缺——execution 缺 tasks / task 缺全部字段都不抛", () => {
  const doc = build({ executions: [{}, { tasks: [{}] }, null] });
  assert.deepStrictEqual(doc, docOf({
    acts: [act(), act({ index: 1, frames: [{ url: null, thought: null, actions: [], screenshot: null }] }), act({ index: 2 })],
  }));
});

// ---- ② 截图：路径、after-calling 优先、去重、上界 ----

test("截图：路径是 <run 目录>/report/screenshots/<id>.<扩展名>，jpeg / png 各按其 mime", () => {
  assert.equal(screenshotsDir(RUN_DIR), "/tmp/run/midscene-run/report/screenshots");
  const jpg = build({ executions: [exec(task({ shot: "aaa" }))] });
  assert.deepStrictEqual(jpg, docOf({
    acts: [act({ frames: [frame({ actions: plan, screenshot: "file:///tmp/run/midscene-run/report/screenshots/aaa.jpeg" })] })],
  }));
  const png = build({ executions: [exec(task({ shot: "bbb", ext: "png" }))] });
  assert.deepStrictEqual(png, docOf({
    acts: [act({ frames: [frame({ actions: plan, screenshot: "file:///tmp/run/midscene-run/report/screenshots/bbb.png" })] })],
  }));
});

test("截图：内存态对象的 extension getter 优先于 mimeType 回落", () => {
  const shot = { id: "ccc", extension: "jpeg", mimeType: "image/png" };  // 两者矛盾时以 extension 为准
  const doc = build({ executions: [{ tasks: [{ type: "Planning", subType: "Plan", uiContext: { screenshot: shot } }] }] });
  assert.deepStrictEqual(doc, docOf({ acts: [act({ frames: [frame({ actions: plan, screenshot: fileRef(shotPath("ccc")) })] })] }));
});

test("截图：优先 recorder 的 after-calling（动作后），无则回落 uiContext（动作前）", () => {
  // 同一 task 两张都有 → 取 after-calling 那张
  const one = (screenshot: string | null) => docOf({ acts: [act({ frames: [frame({ actions: plan, screenshot })] })] });
  const both = build({ executions: [exec(task({ shot: "before", after: "after" }))] });
  assert.deepStrictEqual(both, one(fileRef(shotPath("after"))));
  // 只有 uiContext（真产物里 Planning/Locate 就是这样）→ 回落
  const only = build({ executions: [exec(task({ shot: "before" }))] });
  assert.deepStrictEqual(only, one(fileRef(shotPath("before"))));
  // 两者都无 → null（容缺，不拼假路径）
  const none = build({ executions: [exec(task())] });
  assert.deepStrictEqual(none, one(null));
  // 真产物：Act 末 frame 的 after-calling 与其 uiContext 是**不同**两张，取前者（ACT_SHOT_LAST）
  const real = build({ executions: FIXTURE.executions });
  assert.deepStrictEqual(real, docOf({ acts: fixtureActs() }));
});

test("截图：同一张跨 task 共享 → 多个 frame 指同一 uri、只算一次额度", () => {
  const calls: string[] = [];
  const doc = build({
    status: "failed",
    // 三个 task 共享同一张截图：首个含 thought、第二个出错、末个是末帧 → 三格都被选中
    executions: [exec(task({ shot: "same", thought: "t" }), task({ shot: "same", errorMessage: "boom" }), task({ shot: "same" }))],
    refFor: (p) => { calls.push(p); return fileRef(p); },
  });
  const same = fileRef(shotPath("same"));
  assert.deepStrictEqual(doc, docOf({
    status: "failed",
    acts: [act({
      frames: [frame({ thought: "t", actions: plan, screenshot: same }), frame({ actions: plan, screenshot: same }), frame({ actions: plan, screenshot: same })],
      error: "boom",
    })],
  }));
  assert.deepStrictEqual(calls, [shotPath("same")], "按截图 id 去重后计：同一张只算一次");
});

test("截图上界：passed → 每 act 只留末帧一张", () => {
  const doc = build({
    status: "passed",
    executions: [exec(task({ shot: "s0", thought: "t" }), task({ shot: "s1" }), task({ shot: "s2" }))],
  });
  assert.deepStrictEqual(doc, docOf({
    acts: [act({ frames: [frame({ thought: "t", actions: plan }), frame({ actions: plan }), frame({ actions: plan, screenshot: fileRef(shotPath("s2")) })] })],
  }));
});

test("截图上界：failed / error → 每 act 最多三张（末帧、首个含 thought 的帧、出错帧）", () => {
  const doc = build({
    status: "failed",
    executions: [exec(
      task({ shot: "s0" }),
      task({ shot: "s1", thought: "首个含 thought" }),
      task({ shot: "s2", thought: "第二个含 thought（不该被选）" }),
      task({ shot: "s3", errorMessage: "出错帧" }),
      task({ shot: "s4" }),
      task({ shot: "s5" }),                                  // 末帧
    )],
  });
  // 只选首个 thought 帧 / 出错帧 / 末帧；文本不受限：全部 frame 的 thought / actions 都在
  assert.deepStrictEqual(doc, docOf({
    status: "failed",
    acts: [act({
      frames: [
        frame({ actions: plan }),
        frame({ thought: "首个含 thought", actions: plan, screenshot: fileRef(shotPath("s1")) }),
        frame({ thought: "第二个含 thought（不该被选）", actions: plan }),
        frame({ actions: plan, screenshot: fileRef(shotPath("s3")) }),
        frame({ actions: plan }),
        frame({ actions: plan, screenshot: fileRef(shotPath("s5")) }),
      ],
      error: "出错帧",
    })],
  }));
});

test("截图上界：每 step 总数封顶（超出的 frame 只丢 screenshot、thought 照留）", () => {
  // 5 个 act 各 3 张互不相同的截图、共 15 张候选 → 只有前 12 张拿到 uri
  const acts = Array.from({ length: 5 }, (_, a) => exec(
    task({ shot: `a${a}-0`, thought: "t" }),
    task({ shot: `a${a}-1`, errorMessage: "boom" }),
    task({ shot: `a${a}-2` }),
  ));
  const doc = build({ status: "error", executions: acts, error: null });
  // 前四个 act 的 12 张互不相同的截图都拿到 uri；预算耗尽落在最后一个 act 上，但它的 thought 仍在
  assert.deepStrictEqual(doc, docOf({ status: "error", acts: cappedActs((p) => fileRef(p), "https://shop.example.com/cart") }));
});

/** 5 个 act 各 3 张互不相同的截图（首帧含 thought、第二帧出错、末帧）在每 step 12 张的上界下映射出的 act：前四个 act 的三帧都配截图，
 *  第五个一张也没有。shot 把截图路径写成 uri，url 是各 act 的地址。 */
function cappedActs(shot: (p: string) => string, url: string | null): unknown[] {
  return Array.from({ length: 5 }, (_, a) => act({
    index: a, url,
    frames: [
      frame({ thought: "t", actions: plan, screenshot: a < 4 ? shot(shotPath(`a${a}-0`)) : null }),
      frame({ actions: plan, screenshot: a < 4 ? shot(shotPath(`a${a}-1`)) : null }),
      frame({ actions: plan, screenshot: a < 4 ? shot(shotPath(`a${a}-2`)) : null }),
    ],
    error: "boom",
  }));
}

// ---- ③ scenario 键与落点 ----

test("scenario 键：由 id 派生（转义分隔符 + 尾附短哈希）、确定性", () => {
  // 键由两段接成：把 / 与 : 换成 _ 的可读部分，与 id 的 SHA-1 摘要的前 8 位（十六进制）；能当单个目录名，同一 id 恒得同一键
  assert.deepStrictEqual([scenarioKey("features/login.feature:12"), scenarioKey("features/login.feature:12")],
    ["features_login.feature_12-073231f9", "features_login.feature_12-073231f9"]);
});

test("scenario 键：转义后可读部分相同的两条 id 仍不撞名（哈希兜住）", () => {
  // features:login.feature:12 转义后的可读部分与 features/login.feature:12 相同：撞名的表现是证据静默互相覆盖，必须由哈希区分。
  // Outline 的 example 行、超长 uri（可读部分截断到 80 个字符，键要短到能当路径分量）都不撞
  const long = "features/" + "x".repeat(200) + ".feature:";
  const ids = ["features/login.feature:12", "features:login.feature:12", "features/login.feature:13", "f.feature:12:20", "f.feature:12:21",
    long + "12", long + "13"];
  assert.deepStrictEqual(ids.map(scenarioKey), [
    "features_login.feature_12-073231f9", "features_login.feature_12-bc5c0663", "features_login.feature_13-5990113c",
    "f.feature_12_20-3891dcd5", "f.feature_12_21-6a9a903d",
    `features_${"x".repeat(71)}-abc45f56`, `features_${"x".repeat(71)}-4955fe9d`,
  ]);
});

test("scenario 键：非 ASCII 标题/路径不进键（仍靠哈希唯一）", () => {
  // 非 ASCII 的一段连同前面的 / 换成一个 _，两条 id 的可读部分相同、哈希不同
  assert.deepStrictEqual([scenarioKey("features/登录.feature:12"), scenarioKey("features/注册.feature:12")],
    ["features_.feature_12-0dc64a2a", "features_.feature_12-5ab938a5"]);
});

test("落点：<run 目录>/evidence/<scenario 键>/step-<n>/evidence.json", () => {
  assert.equal(evidenceFile(RUN_DIR, "features/login.feature:12", 3),
    "/tmp/run/midscene-run/evidence/features_login.feature_12-073231f9/step-3/evidence.json");
});

// ---- executionsLength（step 起点标记）----

test("executionsLength：读 agent.dump.executions；读不到 / getter 抛 → 0（不让记起点冒泡）", () => {
  assert.equal(executionsLength({ dump: { executions: [1, 2, 3] } }), 3);
  assert.equal(executionsLength({}), 0);
  assert.equal(executionsLength(undefined), 0);
  assert.equal(executionsLength({ dump: { executions: "不是数组" } }), 0);
  assert.equal(executionsLength({ get dump(): any { throw new Error("boom"); } }), 0);
});

// ---- stepEvidenceRef：落盘 + 上传 + best-effort ----

function tmpRun(): string {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "evid-"));
  return path.join(d, "midscene-run");
}

/** evidence 依赖的替身：上传器按本机后端的行为形状，refFor 与 toReportRef 都报 file://，failUpload 时 toReportRef 记下这次调用之后抛出
 *  「s3 fail」；日志回调记下收到的每一行。calls 按发生的先后记下每一次调用——["refFor", 路径]、["toReportRef", 路径]、["enqueue", 平铺
 *  后的路径]与日志回调收到的 ["log", 行]——供整份比对：分得清「传了字节」（即时）、「只算 ref」与「入了后台队列」（截图字节），多发、
 *  少发与先后也都看得出。 */
function spyHook(runDir: string, scopeId: string, opts: { failUpload?: boolean } = {}): { hook: EvidenceHook; calls: unknown[][] } {
  const calls: unknown[][] = [];
  const uploader: EvidenceUploader = {
    toReportRef: async (p) => {
      calls.push(["toReportRef", p]);
      if (opts.failUpload) throw new Error("s3 fail");
      return fileRef(p);
    },
    refFor: (p) => { calls.push(["refFor", p]); return fileRef(p); },
    enqueue: (paths) => { calls.push(["enqueue", [...paths]]); },
  };
  return { hook: { runDir, scopeId, uploader, logFn: (m) => { calls.push(["log", m]); } }, calls };
}

const fixtureAgent = { dump: { executions: FIXTURE.executions } };

test("stepEvidenceRef：落盘到落点 + 经 toReportRef 即时上传拿 ref；截图只算 ref 不上传", async () => {
  const runDir = tmpRun();
  const { hook, calls } = spyHook(runDir, "features/order.feature:6");
  const produced = await stepEvidenceRef(
    hook,
    {
      scenarioId: "features/order.feature:12", step: STEP, status: "failed",
      message: "AI 断言未过多数票（0/1）：…", agent: fixtureAgent, execFrom: 1, snapshot: DESKTOP_SNAP,
      prompt: STEP.text, votes: [false], error: null,
    },
  );
  const file = path.join(runDir, "evidence", "features_order.feature_12-6063118b", "step-2", "evidence.json");
  const shot = path.join(runDir, "report", "screenshots", `${BOOLEAN_SHOT}.jpeg`);
  // evidence.json 即时上传（它的 ref 要随 step_done 走）；截图只算 ref、不进上传。引用到的截图路径随 ref 一起回传（ADR 0042
  // 决策一）：**与 refFor 被调的那几张逐字一致**——本模块自己不入队（那是 emit 之后的事），但「json 里引用了谁」必须原样交出去，
  // 否则调用方无从入队、URI 就悬空。stepEvidenceRef 自己绝不入队（入队排在 step_done emit 之后），成功时不记日志
  assert.deepStrictEqual({ produced, calls }, {
    produced: { ref: fileRef(file), screenshots: [shot] }, calls: [["refFor", shot], ["toReportRef", file]],
  });
  // execFrom=1 只切出本 step 新增的那个 execution
  assert.deepStrictEqual(jsonValue(readText(file)), docOf({
    status: "failed", message: "AI 断言未过多数票（0/1）：…",
    acts: [fixtureBooleanAct({ index: 0, vote: false, failed: true, shot: (id) => fileRef(path.join(runDir, "report", "screenshots", `${id}.jpeg`)) })],
  }));
});

test("stepEvidenceRef：无 hook（--no-report 方式 / 无产物落点）→ 直接不产", async () => {
  const produced = await stepEvidenceRef(undefined, {
    scenarioId: "s:1", step: STEP, status: "passed", message: null, agent: fixtureAgent,
    execFrom: 0, snapshot: DESKTOP_SNAP, prompt: STEP.text, votes: [], error: null,
  });
  assert.equal(produced, null);
});

test("stepEvidenceRef（桌面）：本 step 没调过 AI（无新 execution 且无指令）→ 不产，failed / error 也不产", async () => {
  const runDir = tmpRun();
  const { hook, calls } = spyHook(runDir, "sc");
  const produced: unknown[] = [];
  // 不传 logFn：日志的缺省出口是进程的标准错误，一并取回
  const stderr = await captureStderr(async () => {
    for (const status of ["passed", "failed", "error"]) {
      produced.push(await stepEvidenceRef({ runDir, scopeId: "sc", uploader: hook.uploader }, {
        scenarioId: "s:1", step: { index: 0, keyword: "Given", text: '打开 "https://x/"' }, status,
        message: status === "passed" ? null : "boom", agent: fixtureAgent, execFrom: 2,
        snapshot: { url: null, url_missing: null }, prompt: null, votes: [], error: status === "error" ? "E: boom" : null,
      }));
    }
  });
  // 桌面确定性 / 导航 step 三种状态都不产：不算 ref、不上传、不写日志，也不留空证据目录
  assert.deepStrictEqual({ produced, calls, stderr, evidenceDir: fs.existsSync(path.join(runDir, "evidence")) }, {
    produced: [null, null, null], calls: [], stderr: "", evidenceDir: false,
  });
});

test("stepEvidenceRef：落盘的 evidence.json 里隧道凭据已脱敏（ADR 0035 决策 5），仍是合法 JSON", async () => {
  // step 文本、AI 指令、页面地址、thought、消息都带凭据内嵌的地址：写出的文件里 userinfo 段一律换成 ***。
  const cred = "https://u1:p1@h.example/";
  const runDir = tmpRun();
  const { hook, calls } = spyHook(runDir, "sc");
  const agent = { dump: { executions: [exec(task({ type: "Insight", subType: "Boolean", output: false,
    thought: `已打开 ${cred}home`, shot: "s1" }))] } };
  const produced = await stepEvidenceRef(hook, {
    scenarioId: "s:1", step: { index: 0, keyword: "Then", text: `页面 ${cred}home 显示欢迎语` }, status: "failed",
    message: `页面停在 ${cred}home 未跳转`, agent, execFrom: 0, snapshot: { url: `${cred}home`, url_missing: null },
    prompt: `确认 ${cred}home 已加载`, votes: [false], error: null,
  });
  // 返回值整份比对：evidence.json 的 ref 与它引用的那一张截图；替身收到的调用依次是算截图的 ref、上传 evidence.json
  const file = path.join(runDir, "evidence", "s_1-a9a8751f", "step-0", "evidence.json");
  const shot = path.join(runDir, "report", "screenshots", "s1.jpeg");
  assert.deepStrictEqual({ produced, calls }, {
    produced: { ref: fileRef(file), screenshots: [shot] }, calls: [["refFor", shot], ["toReportRef", file]],
  });
  // 写出的文件整份比对（两个空格缩进、末尾没有换行）：五处地址的 userinfo 段都是 ***，原始凭据一个字也不在其中
  assert.strictEqual(readText(path.join(runDir, "evidence", "s_1-a9a8751f", "step-0", "evidence.json")), JSON.stringify({
    schema_version: 1, engine: "midscene", scope_id: "sc", scenario_id: "s:1", step_index: 0,
    step: { keyword: "Then", text: "页面 https://***@h.example/home 显示欢迎语" },
    status: "failed", message: "页面停在 https://***@h.example/home 未跳转",
    acts: [{
      index: 0, prompt: "确认 https://***@h.example/home 已加载", vote: false, url: "https://***@h.example/home",
      frames: [{
        url: null, thought: "已打开 https://***@h.example/home", actions: [{ name: "Insight/Boolean", args: null }],
        screenshot: fileRef(path.join(runDir, "report", "screenshots", "s1.jpeg")),
      }],
      result: false, error: null, time_worked_s: null,
    }],
  }, null, 2));
});

test("stepEvidenceRef：落盘失败 → 日志一行 + 返 null，绝不抛", async () => {
  // runDir 指到一个**文件**上 → mkdir 必失败（真失败，不打桩）
  const bogus = fs.mkdtempSync(path.join(os.tmpdir(), "evid-"));
  const asFile = path.join(bogus, "not-a-dir");
  fs.writeFileSync(asFile, "x");
  const { hook, calls } = spyHook(asFile, "sc");
  const produced = await stepEvidenceRef(hook, {
    scenarioId: "s:1", step: STEP, status: "failed", message: null, agent: fixtureAgent,
    execFrom: 1, snapshot: DESKTOP_SNAP, prompt: STEP.text, votes: [false], error: null,
  });
  // 截图的 ref 在落盘之前算过；落盘失败之后不上传，只记一行日志，原因是建目录时文件系统给出的那一句（路径以用例的临时目录拼出）
  assert.deepStrictEqual({ produced, calls }, {
    produced: null,
    calls: [
      ["refFor", path.join(asFile, "report", "screenshots", `${BOOLEAN_SHOT}.jpeg`)],
      ["log", "worker: 本步证据没能产出（已忽略，不影响本步判定结果；仍可看引擎原生报告）：ENOTDIR: not a directory, mkdir "
        + `'${path.join(asFile, "evidence", "s_1-a9a8751f", "step-2")}'`],
    ],
  });
});

test("stepEvidenceRef：上传失败 → 同样吞成 null（toReportRef 的失败即抛契约不动）", async () => {
  const runDir = tmpRun();
  const { hook, calls } = spyHook(runDir, "sc", { failUpload: true });
  const produced = await stepEvidenceRef(hook, {
    scenarioId: "s:1", step: STEP, status: "failed", message: null, agent: fixtureAgent,
    execFrom: 1, snapshot: DESKTOP_SNAP, prompt: STEP.text, votes: [false], error: null,
  });
  const file = path.join(runDir, "evidence", "s_1-a9a8751f", "step-2", "evidence.json");
  // 上传只试一次、不重试，失败记一行；json 已落盘（本地仍留证据，scope 末整目录 flush 兜）：读回整份
  assert.deepStrictEqual({ produced, calls, doc: jsonValue(readText(file)) }, {
    produced: null,
    calls: [
      ["refFor", path.join(runDir, "report", "screenshots", `${BOOLEAN_SHOT}.jpeg`)], ["toReportRef", file],
      ["log", "worker: 本步证据没能产出（已忽略，不影响本步判定结果；仍可看引擎原生报告）：s3 fail"],
    ],
    doc: docOf({
      scope_id: "sc", scenario_id: "s:1", status: "failed",
      acts: [fixtureBooleanAct({ index: 0, vote: false, failed: true, shot: (id) => fileRef(path.join(runDir, "report", "screenshots", `${id}.jpeg`)) })],
    }),
  });
});

// 缺省日志出口（不传 logFn）写出前脱敏（ADR 0035 决策 5）：失败日志带着异常文本，上传出错时它可能含预签名地址或设备端点令牌。
// 样本取跨语言用例表里输入与期望不同的条目，写出的文字要含期望的脱敏结果、不含原始输入。
const REDACTION_CASES = (JSON.parse(
  fs.readFileSync(new URL("../../../fixtures/redaction-cases.json", import.meta.url), "utf-8"),
) as { cases: Array<[string, string]> }).cases.filter(([input, expected]) => input !== expected);

test("stepEvidenceRef：不传 logFn 时缺省写 stderr，失败日志里的凭据在写出前脱敏", async () => {
  assert.ok(REDACTION_CASES.length > 5, "用例表里带凭据的样本不该被筛空");
  for (const [secret, masked] of REDACTION_CASES) {
    const runDir = tmpRun();
    const uploader: EvidenceUploader = {
      toReportRef: async () => { throw new Error(`上传 ${secret} 失败`); },
      refFor: fileRef,
      enqueue: () => {},
    };
    let produced: unknown = undefined;
    const out = await captureStderr(async () => {
      produced = await stepEvidenceRef({ runDir, scopeId: "sc", uploader }, {
        scenarioId: "s:1", step: STEP, status: "failed", message: null, agent: fixtureAgent,
        execFrom: 1, snapshot: DESKTOP_SNAP, prompt: STEP.text, votes: [false], error: null,
      });
    });
    assert.equal(produced, null);
    // 失败只写一行日志，说的是脱敏之后的异常文本，原始输入一个字也不在其中
    assert.strictEqual(out, `worker: 本步证据没能产出（已忽略，不影响本步判定结果；仍可看引擎原生报告）：上传 ${masked} 失败\n`);
  }
});

// ---- ④ runStep 里的 best-effort 不变量（ADR 0042 决策二）----
// 这几条锁住「evidence 任一环失败都不会改判定、不进 act 异常分类路径」——把 stepEvidenceRef 裸放进 runStep
// 的 try 里，一次上传抖动就会被 catch 归成 network_error / engine_error，把已成的 passed 判定翻掉。

async function importRunScope() {
  return await import("./run-scope.mjs");
}

function collector() {
  const events: any[] = [];
  return { events, sink: { emit: async (e: unknown) => { events.push(e); } } };
}

// fake agent：aiBoolean 按预设逐票回，且每次调用往 dump.executions 追加一个 execution（模拟 SDK 记账）。
function dumpAgent(boolSeq: boolean[] = [], newExec: () => unknown = () => exec(task({ shot: "s", thought: "t" }))) {
  const executions: unknown[] = [exec(task())];  // 前一个 step 留下的历史 execution（切片必须把它排除）
  let i = 0;
  return {
    executions,
    agent: {
      dump: { executions },
      aiBoolean: async () => { executions.push(newExec()); return boolSeq[i++] ?? false; },
      aiAct: async () => { executions.push(newExec()); },
    } as any,
  };
}
const stepPage = { url: () => "https://shop.example.com/cart", goto: async () => {} } as any;

/** runStep 发出的整份事件：一条 step_started、一条 step_done；done 是 step_done 在三个公共键之外的各键。 */
function stepEvents(scenarioId: string, stepIndex: number, done: Record<string, unknown>): unknown[] {
  return [{ type: "step_started", scenarioId, stepIndex }, { type: "step_done", scenarioId, stepIndex, ...done }];
}

/** step_done 的 reportRefs：指向 evidence.json 的那一条。 */
const evidenceRefs = (file: string) => [{ kind: "evidence", ref: fileRef(file), label: "evidence" }];

/** dumpAgent 缺省的新 execution 映射出的那一帧：含 thought、动作前截图 s（落在 runDir 下）。 */
const dumpFrame = (runDir: string) =>
  frame({ thought: "t", actions: plan, screenshot: fileRef(path.join(runDir, "report", "screenshots", "s.jpeg")) });

/** runStep 的第一个参数是界面接缝对象（ADR 0052 决策 2）：这里用真实的桌面实现，只换掉 AgentCore 控制面与 CDP 建连两处外部边界，
 *  桌面 evidence 因此经与生产相同的接缝路径产出（逐字节不变的前提）。 */
async function desktopSeam(agent: any, page: any = stepPage): Promise<any> {
  const { createDesktopSurface } = await import("./surface-desktop.mjs");
  const target = { device: "desktop", uiKind: "web" };
  const p = { evaluate: async () => undefined, ...page };
  const ctx = { pages: () => [p], newPage: async () => p, addInitScript: async () => {}, setExtraHTTPHeaders: async () => {} };
  const browser = { contexts: () => [ctx], newContext: async () => ctx, close: async () => {} };
  const surface = createDesktopSurface({
    job: { schemaVersion: 2, scope: { id: "sc", name: "sc" }, engine: "midscene", assertionVotes: 1, timeoutS: null, target, deviceRequest: null },
    emit: async () => {}, log: () => {}, agentOpts: {}, uploader: {} as any, artifactRoot: undefined, requestFinalization: () => {},
  } as any, {
    client: { send: async () => ({ sessionId: "sess-1", streams: { automationStream: { streamEndpoint: "wss://agentcore.test/1" } } }) } as any,
    signCdpUpgrade: async () => ({}), connectOverCDP: async () => browser as any,
    createAgent: () => agent, runId: "20260629T141207Z-a3f9c1",
  });
  const acquired = await surface.acquire();
  assert.ok(acquired.ready, "桌面接缝应就绪");
  return { surface, agent: acquired.agent, target, sessionLost: null, finalizing: () => false };
}

test("runStep：AI 断言 step 的 step_done 带 kind=evidence 的 step 级 ref（Midscene 首条）", async () => {
  const { runStep } = await importRunScope();
  const runDir = tmpRun();
  const { hook, calls } = spyHook(runDir, "features/order.feature:6");
  const { events, sink } = collector();
  const { agent } = dumpAgent([false]);
  const status = await runStep(await desktopSeam(agent), "features/order.feature:12",
    { index: 2, keyword: "Then", text: STEP.text }, 1, sink, hook);
  const file = path.join(runDir, "evidence", "features_order.feature_12-6063118b", "step-2", "evidence.json");
  const shot = path.join(runDir, "report", "screenshots", "s.jpeg");
  const message = "AI 断言未过多数票（0/1）：页面上出现『订单提交成功』字样";
  // 判定字段一个不少，另带恰一条 kind=evidence 的 ref；替身收到的调用依次是算截图的 ref、上传 evidence.json、截图入队，不记日志
  assert.deepStrictEqual({ status, events, calls }, {
    status: "failed",
    events: stepEvents("features/order.feature:12", 2, {
      status: "failed", votes: { yes: 0, total: 1 }, errorType: "assertion_failed", message, reportRefs: evidenceRefs(file),
    }),
    calls: [["refFor", shot], ["toReportRef", file], ["enqueue", [shot]]],
  });
  // 只切本 step 新增的 execution（历史那条不算）；文档里的消息与 step_done 的相同
  assert.deepStrictEqual(jsonValue(readText(file)), docOf({
    status: "failed", message, acts: [act({ vote: false, frames: [dumpFrame(runDir)] })],
  }));
});

test("runStep：N 票断言 → N 个 act，逐票 vote 落在各自 act 上", async () => {
  const { runStep } = await importRunScope();
  const runDir = tmpRun();
  const { hook, calls } = spyHook(runDir, "sc");
  const { events, sink } = collector();
  const { agent } = dumpAgent([true, false, false]);
  const status = await runStep(await desktopSeam(agent), "s:1", { index: 0, keyword: "Then", text: "对吗" }, 3, sink, hook);
  const file = path.join(runDir, "evidence", "s_1-a9a8751f", "step-0", "evidence.json");
  const shot = path.join(runDir, "report", "screenshots", "s.jpeg");
  const message = "AI 断言未过多数票（1/3）：对吗";
  // 三票引用同一张截图：它的 ref 只算一次、只入队一次
  assert.deepStrictEqual({ status, events, calls }, {
    status: "failed",
    events: stepEvents("s:1", 0, { status: "failed", votes: { yes: 1, total: 3 }, errorType: "assertion_failed", message, reportRefs: evidenceRefs(file) }),
    calls: [["refFor", shot], ["toReportRef", file], ["enqueue", [shot]]],
  });
  // 三票各一个 act，三个 act 引用同一张截图（按 id 去重，同一个 uri）
  assert.deepStrictEqual(jsonValue(readText(file)), docOf({
    scope_id: "sc", scenario_id: "s:1", step_index: 0, step: { keyword: "Then", text: "对吗" }, status: "failed", message,
    acts: [true, false, false].map((vote, index) => act({ index, prompt: "对吗", vote, frames: [dumpFrame(runDir)] })),
  }));
});

test("runStep：AI 动作 step（aiAct）也产 evidence，vote 恒 null", async () => {
  const { runStep } = await importRunScope();
  const runDir = tmpRun();
  const { hook, calls } = spyHook(runDir, "sc");
  const { events, sink } = collector();
  const { agent } = dumpAgent();
  await runStep(await desktopSeam(agent), "s:1", { index: 1, keyword: "When", text: "点击提交" }, 1, sink, hook);
  const file = path.join(runDir, "evidence", "s_1-a9a8751f", "step-1", "evidence.json");
  const shot = path.join(runDir, "report", "screenshots", "s.jpeg");
  assert.deepStrictEqual({ events, calls }, {
    events: stepEvents("s:1", 1, { status: "passed", reportRefs: evidenceRefs(file) }),
    calls: [["refFor", shot], ["toReportRef", file], ["enqueue", [shot]]],
  });
  assert.deepStrictEqual(jsonValue(readText(file)), docOf({
    scope_id: "sc", scenario_id: "s:1", step_index: 1, step: { keyword: "When", text: "点击提交" },
    acts: [act({ prompt: "点击提交", frames: [dumpFrame(runDir)] })],
  }));
});

test("runStep：act 抛错 → error/engine_error 照常，evidence 带上 error 与出错前的 frames", async () => {
  const { runStep } = await importRunScope();
  const runDir = tmpRun();
  const { hook, calls } = spyHook(runDir, "sc");
  const { events, sink } = collector();
  const executions: unknown[] = [];
  const agent = {
    dump: { executions },
    aiAct: async () => {
      executions.push(exec(task({ shot: "s0", thought: "想了想" }), task({ shot: "s1", errorMessage: "Element not found" })));
      throw new Error("AI boom");
    },
  } as any;
  const status = await runStep(await desktopSeam(agent), "s:1", { index: 0, keyword: "When", text: "点击提交" }, 1, sink, hook);
  const file = path.join(runDir, "evidence", "s_1-a9a8751f", "step-0", "evidence.json");
  const shotPathOf = (id: string) => path.join(runDir, "report", "screenshots", `${id}.jpeg`);
  // 出错前两帧的截图都算 ref、都入队
  assert.deepStrictEqual({ status, events, calls }, {
    status: "error",
    events: stepEvents("s:1", 0, { status: "error", errorType: "engine_error", message: "Error: AI boom", reportRefs: evidenceRefs(file) }),
    calls: [
      ["refFor", shotPathOf("s0")], ["refFor", shotPathOf("s1")], ["toReportRef", file], ["enqueue", [shotPathOf("s0"), shotPathOf("s1")]],
    ],
  });
  // task 自带的 errorMessage 优先于抛出的异常文本；出错前的两帧都在
  const shot = (id: string) => fileRef(shotPathOf(id));
  assert.deepStrictEqual(jsonValue(readText(file)), docOf({
    scope_id: "sc", scenario_id: "s:1", step_index: 0, step: { keyword: "When", text: "点击提交" }, status: "error", message: "Error: AI boom",
    acts: [act({
      prompt: "点击提交",
      frames: [frame({ thought: "想了想", actions: plan, screenshot: shot("s0") }), frame({ actions: plan, screenshot: shot("s1") })],
      error: "Element not found",
    })],
  }));
});

test("runStep（best-effort 不变量）：落盘失败 → passed 不变、step_done 无 evidence ref、字段照发", async () => {
  const { runStep } = await importRunScope();
  const bogus = fs.mkdtempSync(path.join(os.tmpdir(), "evid-"));
  const asFile = path.join(bogus, "not-a-dir");
  fs.writeFileSync(asFile, "x");           // runDir 指到文件上 → mkdir 真失败
  const { hook, calls } = spyHook(asFile, "sc");
  const { events, sink } = collector();
  const { agent } = dumpAgent([true]);
  const status = await runStep(await desktopSeam(agent), "s:1", { index: 0, keyword: "Then", text: "对吗" }, 1, sink, hook);
  // 证据失败绝不改判定（否则一次抖动把 passed 翻成 error）；没产出就不留空 reportRefs 键、不上传、不入队；失败记一行日志
  assert.deepStrictEqual({ status, events, calls }, {
    status: "passed",
    events: stepEvents("s:1", 0, { status: "passed", votes: { yes: 1, total: 1 } }),
    calls: [
      ["refFor", path.join(asFile, "report", "screenshots", "s.jpeg")],
      ["log", "worker: 本步证据没能产出（已忽略，不影响本步判定结果；仍可看引擎原生报告）：ENOTDIR: not a directory, mkdir "
        + `'${path.join(asFile, "evidence", "s_1-a9a8751f", "step-0")}'`],
    ],
  });
});

test("runStep（best-effort 不变量）：上传失败也不改判定、不走 act 异常分类", async () => {
  const { runStep } = await importRunScope();
  const runDir = tmpRun();
  const { hook, calls } = spyHook(runDir, "sc", { failUpload: true });
  const { events, sink } = collector();
  const { agent } = dumpAgent([true]);
  const status = await runStep(await desktopSeam(agent), "s:1", { index: 0, keyword: "Then", text: "对吗" }, 1, sink, hook);
  // 上传失败不该被归成 network_error / engine_error；没产出就不入队，失败记一行日志
  assert.deepStrictEqual({ status, events, calls }, {
    status: "passed",
    events: stepEvents("s:1", 0, { status: "passed", votes: { yes: 1, total: 1 } }),
    calls: [
      ["refFor", path.join(runDir, "report", "screenshots", "s.jpeg")],
      ["toReportRef", path.join(runDir, "evidence", "s_1-a9a8751f", "step-0", "evidence.json")],
      ["log", "worker: 本步证据没能产出（已忽略，不影响本步判定结果；仍可看引擎原生报告）：s3 fail"],
    ],
  });
});

test("runStep：不注入 evidence（--no-report 方式）→ 事件与此前逐字一致，无 reportRefs", async () => {
  const { runStep } = await importRunScope();
  const { events, sink } = collector();
  const { agent } = dumpAgent([true]);
  const status = await runStep(await desktopSeam(agent), "s:1", { index: 0, keyword: "Then", text: "对吗" }, 1, sink);
  assert.deepStrictEqual({ status, events }, { status: "passed", events: stepEvents("s:1", 0, { status: "passed", votes: { yes: 1, total: 1 } }) });
});

// ---- ⑤ 截图字节的时机（ADR 0042 决策一「上传时机分两类」）----
// 锁住「emit 先、入队后」这个顺序契约：入队排在 emit 之前，等于把 K × 票数次 PutObject 又压回判定前面
// （判定要等队列排到才发得出），正是决策一要避免的那件事；顺序只在真实调用序里看得见，故 sink.emit 与上传器三个方法、日志回调
// 记进同一份调用记录。
test("runStep：截图字节在 step_done emit **之后**才入队，且入的正是 json 里引用的那几张", async () => {
  const { runStep } = await importRunScope();
  const runDir = tmpRun();
  const { hook, calls } = spyHook(runDir, "sc");
  const events: any[] = [];
  const sink = { emit: async (e: any) => { events.push(e); calls.push(["emit", e.type]); } };
  const { agent } = dumpAgent([false]);
  await runStep(await desktopSeam(agent), "s:1", { index: 0, keyword: "Then", text: "对吗" }, 1, sink, hook);
  const file = path.join(runDir, "evidence", "s_1-a9a8751f", "step-0", "evidence.json");
  const shot = path.join(runDir, "report", "screenshots", "s.jpeg");
  // 先即时上传 evidence.json 拿到 ref，再发 step_done，之后才把截图交后台队列；入队的与 json 里写的 URI 同一批（否则 json 里的 URI 悬空、或传了
  // 没人引用的字节）：本 step 的 evidence 引用了截图 s，入队的正是它
  assert.deepStrictEqual({ calls, doc: jsonValue(readText(file)) }, {
    calls: [["emit", "step_started"], ["refFor", shot], ["toReportRef", file], ["emit", "step_done"], ["enqueue", [shot]]],
    doc: docOf({
      scope_id: "sc", scenario_id: "s:1", step_index: 0, step: { keyword: "Then", text: "对吗" }, status: "failed",
      message: "AI 断言未过多数票（0/1）：对吗", acts: [act({ prompt: "对吗", vote: false, frames: [dumpFrame(runDir)] })],
    }),
  });
});

test("runStep：本 step 的 evidence 没引用任何截图 → 不入队（不给队列塞空批）", async () => {
  const { runStep } = await importRunScope();
  const runDir = tmpRun();
  const { hook, calls } = spyHook(runDir, "sc");
  const { events, sink } = collector();
  // 新 execution 的 task 不带截图（如 SDK 未落盘 / 无 screenshot id）→ json 里 screenshot 全 null
  const { agent } = dumpAgent([true], () => exec(task({ thought: "想了想" })));
  await runStep(await desktopSeam(agent), "s:1", { index: 0, keyword: "Then", text: "对吗" }, 1, sink, hook);
  const file = path.join(runDir, "evidence", "s_1-a9a8751f", "step-0", "evidence.json");
  // 只上传 evidence.json：没有算 ref 的截图，也就不入队
  assert.deepStrictEqual({ events, calls }, {
    events: stepEvents("s:1", 0, { status: "passed", votes: { yes: 1, total: 1 }, reportRefs: evidenceRefs(file) }),
    calls: [["toReportRef", file]],
  });
});

test("runStep：URL 导航 step（不调 AI）→ 不产 evidence", async () => {
  const { runStep } = await importRunScope();
  const runDir = tmpRun();
  const { hook, calls } = spyHook(runDir, "sc");
  const { events, sink } = collector();
  const { agent } = dumpAgent();
  await runStep(await desktopSeam(agent), "s:1", { index: 0, keyword: "Given", text: '"https://shop.example.com/"' }, 1, sink, hook);
  assert.deepStrictEqual({ events, calls }, { events: stepEvents("s:1", 0, { status: "passed" }), calls: [] });
});

test("runStep：AI step 末页面已关（page.url() 抛）→ evidence 的 url 记 null，其余证据照产、判定不变", async () => {
  const { runStep } = await importRunScope();
  const runDir = tmpRun();
  const { hook, calls } = spyHook(runDir, "sc");
  const { events, sink } = collector();
  const { agent } = dumpAgent([false]);
  const closedPage = { url: () => { throw new Error("Target page, context or browser has been closed"); }, goto: async () => {} };
  const status = await runStep(await desktopSeam(agent, closedPage), "s:1", { index: 2, keyword: "Then", text: STEP.text }, 1, sink, hook);
  const file = path.join(runDir, "evidence", "s_1-a9a8751f", "step-2", "evidence.json");
  const shot = path.join(runDir, "report", "screenshots", "s.jpeg");
  const message = "AI 断言未过多数票（0/1）：页面上出现『订单提交成功』字样";
  // 读不到地址不改判定，也不记日志
  assert.deepStrictEqual({ status, events, calls }, {
    status: "failed",
    events: stepEvents("s:1", 2, { status: "failed", votes: { yes: 0, total: 1 }, errorType: "assertion_failed", message, reportRefs: evidenceRefs(file) }),
    calls: [["refFor", shot], ["toReportRef", file], ["enqueue", [shot]]],
  });
  // act 的 url 记 null；地址缺了不影响其余证据
  assert.deepStrictEqual(jsonValue(readText(file)), docOf({
    scope_id: "sc", scenario_id: "s:1", status: "failed", message, acts: [act({ vote: false, url: null, frames: [dumpFrame(runDir)] })],
  }));
});

// ---- ⑥ 设备目标的例外与桌面不变（ADR 0051 决策 8；ADR 0042 决策一）----
// 快照由界面接缝在 step 末采好交进来（evidence 保持纯映射、不发 WebDriver 命令，ADR 0052 决策 7）：快照带 step_kind
// 即设备实现给的，evidence 才加设备键；桌面快照只有地址两键，桌面 evidence 必须与引入快照之前逐字节一致。

// 引入快照之前的实现对下面这份输入写出的 evidence.json 原文（`<RUN_DIR>` 处换成本次的产物落点根即是期望）。桌面路径的消费方
// （explain、报告页、使用方脚本）按这份字节形态读，任何新键、键序变化或格式变化都会让本用例变红。
const DESKTOP_GOLDEN = `{
  "schema_version": 1,
  "engine": "midscene",
  "scope_id": "features/order.feature:6",
  "scenario_id": "features/order.feature:12",
  "step_index": 2,
  "step": {
    "keyword": "Then",
    "text": "页面显示成功"
  },
  "status": "failed",
  "message": "AI 断言未过多数票（0/1）：页面显示成功",
  "acts": [
    {
      "index": 0,
      "prompt": "页面显示成功",
      "vote": false,
      "url": "https://shop.example.com/cart",
      "frames": [
        {
          "url": null,
          "thought": "先看看",
          "actions": [
            {
              "name": "Planning/Plan",
              "args": null
            }
          ],
          "screenshot": "file://<RUN_DIR>/report/screenshots/s0.jpeg"
        },
        {
          "url": null,
          "thought": null,
          "actions": [
            {
              "name": "Action Space/Tap",
              "args": {
                "x": 1
              }
            }
          ],
          "screenshot": "file://<RUN_DIR>/report/screenshots/s1.jpeg"
        }
      ],
      "result": null,
      "error": "boom",
      "time_worked_s": null
    }
  ]
}`;

// 产出 DESKTOP_GOLDEN 的那份输入：前一个 step 留下一个 execution，本 step 一票断言、两个 task（含 thought、出错帧与「动作后」截图）。
function goldenInput(over: { snapshot?: Snapshot }) {
  const agent = { dump: { executions: [
    { name: "old", tasks: [] },
    exec(
      task({ type: "Planning", subType: "Plan", thought: "先看看", shot: "s0" }),
      task({ type: "Action Space", subType: "Tap", param: { x: 1 }, errorMessage: "boom\nmore", after: "s1" }),
    ),
  ] } };
  const base = {
    scenarioId: "features/order.feature:12", step: { index: 2, keyword: "Then", text: "页面显示成功" }, status: "failed",
    message: "AI 断言未过多数票（0/1）：页面显示成功", agent, execFrom: 1,
    prompt: "页面显示成功", votes: [false], error: null,
  };
  return { ...base, snapshot: over.snapshot ?? DESKTOP_SNAP };
}

test("桌面不变：桌面快照写出的 evidence.json 与引入快照之前逐字节一致", async () => {
  const runDir = tmpRun();
  const { hook, calls } = spyHook(runDir, "features/order.feature:6");
  const produced = await stepEvidenceRef(hook, goldenInput({ snapshot: DESKTOP_SNAP }));
  const file = path.join(runDir, "evidence", "features_order.feature_12-6063118b", "step-2", "evidence.json");
  // 返回值整份比对：evidence.json 的 ref 与它引用的两张截图（动作前、动作后）；写出的文件整段与原文相同，落点根按本次的临时目录拼进期望
  const shot = (id: string) => path.join(runDir, "report", "screenshots", `${id}.jpeg`);
  assert.deepStrictEqual({ produced, calls, text: readText(file) }, {
    produced: { ref: fileRef(file), screenshots: [shot("s0"), shot("s1")] },
    calls: [["refFor", shot("s0")], ["refFor", shot("s1")], ["toReportRef", file]],
    text: DESKTOP_GOLDEN.split("<RUN_DIR>").join(runDir),
  });
});

test("桌面不变：真产物 fixture 上，桌面 evidence 的顶层键与 act 键都与引入快照之前相同，不出现任何设备键", () => {
  const doc = build({ executions: FIXTURE.executions, status: "failed", votes: [null, false] });
  assert.deepEqual(Object.keys(doc), [
    "schema_version", "engine", "scope_id", "scenario_id", "step_index", "step", "status", "message", "acts",
  ]);
  for (const a of doc.acts) {
    assert.deepEqual(Object.keys(a), ["index", "prompt", "vote", "url", "frames", "result", "error", "time_worked_s"]);
  }
  assert.deepStrictEqual(doc, docOf({ status: "failed", acts: fixtureActs({ votes: [null, false], failed: true }) }));
  // 桌面快照即便带着 url_missing 也不写顶层地址键：地址只进各 act（ADR 0042 映射表 act.url）
  const missing = build({ snapshot: { url: null, url_missing: "error" }, executions: FIXTURE.executions });
  assert.deepStrictEqual(missing, docOf({ acts: fixtureActs({ url: null }) }));
});

// 设备快照：网页目标的 AI step（读到地址、passed，不采控件）。
const DEVICE_AI_SNAP: Snapshot = { step_kind: "ai", url: "https://m.example.com/list", url_missing: null };
const PAGE_SOURCE = path.join(RUN_DIR, "device", "page-source-3.xml");
// fixture 里第二个 execution（execFrom 为 1 时切出的那一个）引用的那张截图在 runDir 下的路径
const FIXTURE_SHOT = (runDir: string) => path.join(runDir, "report", "screenshots", "70fca642-ba3e-449d-83b0-635becdd6ec3.jpeg");
// 设备快照：failed / error 的 step 带控件摘要与原始控件树。
function failedDeviceSnap(over: Partial<Snapshot> = {}): Snapshot {
  return {
    step_kind: "ai", url: null, url_missing: "no_web_context",
    controls: { items: [{ type: "Button", id: "login", text: "登录", a11y_id: "btn-login" }], total: 250, truncated: true },
    controls_missing: null,
    page_source_path: PAGE_SOURCE,
    page_source_truncated: true,
    ...over,
  };
}

/** failedDeviceSnap() 在 evidence 顶层写出的设备键（字面量）；page_source 是 PAGE_SOURCE 的 file:// URI，over 覆盖其中几项。 */
function failedDeviceKeys(over: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    step_kind: "ai", url: null, url_missing: "no_web_context",
    controls: { items: [{ type: "Button", id: "login", text: "登录", a11y_id: "btn-login" }], total: 250, truncated: true },
    controls_missing: null, page_source: "file:///tmp/run/midscene-run/device/page-source-3.xml", page_source_truncated: true, ...over,
  };
}

test("快照落位（设备 AI step、passed）：step_kind 与顶层 url / url_missing 落位，各 act 的 url 取快照地址，不采控件即无控件键", () => {
  const doc = build({ snapshot: DEVICE_AI_SNAP, executions: FIXTURE.executions, status: "passed" });
  assert.deepEqual(Object.keys(doc), [
    "schema_version", "engine", "scope_id", "scenario_id", "step_index", "step", "status", "message",
    "step_kind", "url", "url_missing", "acts",
  ]);
  assert.deepStrictEqual(doc, docOf({
    step_kind: "ai", url: "https://m.example.com/list", url_missing: null, acts: fixtureActs({ url: "https://m.example.com/list" }),
  }));
});

test("快照落位（设备 failed / error）：controls 与 page_source 两组键落位，page_source 是 refFor 算出的 URI", () => {
  const refs: string[] = [];
  const doc = build({
    snapshot: failedDeviceSnap(), executions: FIXTURE.executions, status: "failed", votes: [null, false],
    refFor: (p) => { refs.push(p); return `s3://bkt/run/${path.basename(p)}`; },
  });
  assert.deepEqual(Object.keys(doc), [
    "schema_version", "engine", "scope_id", "scenario_id", "step_index", "step", "status", "message",
    "step_kind", "url", "url_missing", "controls", "controls_missing", "page_source", "page_source_truncated", "acts",
  ]);
  // 没有可用网页上下文时各 act 的 url 同为 null
  assert.deepStrictEqual(doc, docOf({
    status: "failed", ...failedDeviceKeys({ page_source: "s3://bkt/run/page-source-3.xml" }),
    acts: fixtureActs({ votes: [null, false], url: null, failed: true, shot: (id) => `s3://bkt/run/${id}.jpeg` }),
  }));
  // 原始控件树的 URI 经同一个 refFor 算出（字节随后入队），排在截图之后
  assert.deepStrictEqual(refs, [shotPath(ACT_SHOT_FIRST), shotPath(ACT_SHOT_LAST), shotPath(BOOLEAN_SHOT), PAGE_SOURCE]);
});

test("快照落位：控件摘要每项只写 schema 的四个键，缺的记 null（适配器多带的字段不进 evidence）", () => {
  const snap = failedDeviceSnap({
    controls: { items: [{ type: "TextView", id: null, text: "欢迎", a11y_id: null, bounds: "[0,0][1,1]" } as never], total: 1, truncated: false },
  });
  const doc = build({ snapshot: snap, status: "error", error: "E: x" });
  assert.deepStrictEqual(doc, docOf({
    status: "error",
    ...failedDeviceKeys({ controls: { items: [{ type: "TextView", id: null, text: "欢迎", a11y_id: null }], total: 1, truncated: false } }),
    acts: [act({ url: null, error: "E: x" })],
  }));
});

test("快照落位：采集失败时 controls 为 null 并给 controls_missing，原始控件树没取到时 page_source 为 null", () => {
  const doc = build({
    snapshot: failedDeviceSnap({ controls: null, controls_missing: "timeout", page_source_path: null, page_source_truncated: false }),
    status: "error", error: "E: x",
  });
  assert.deepStrictEqual(doc, docOf({
    status: "error", ...failedDeviceKeys({ controls: null, controls_missing: "timeout", page_source: null, page_source_truncated: false }),
    acts: [act({ url: null, error: "E: x" })],
  }));
});

test("快照落位：应用目标的 url 为 null、url_missing 为 not_applicable", () => {
  const doc = build({ snapshot: { step_kind: "ai", url: null, url_missing: "not_applicable" }, executions: FIXTURE.executions });
  assert.deepStrictEqual(doc, docOf({ step_kind: "ai", url: null, url_missing: "not_applicable", acts: fixtureActs({ url: null }) }));
});

test("原始控件树不占截图额度：截图已用满每 step 上限时 page_source 仍有 URI", () => {
  const calls: string[] = [];
  const acts = Array.from({ length: 5 }, (_, a) => exec(
    task({ shot: `a${a}-0`, thought: "t" }), task({ shot: `a${a}-1`, errorMessage: "boom" }), task({ shot: `a${a}-2` }),
  ));
  const doc = build({
    snapshot: failedDeviceSnap(), status: "error", executions: acts,
    refFor: (p) => { calls.push(p); return fileRef(p); },
  });
  assert.deepStrictEqual(doc, docOf({ status: "error", ...failedDeviceKeys(), acts: cappedActs((p) => fileRef(p), null) }));
  // 12 张截图 + 1 份原始控件树
  const shots = Array.from({ length: 4 }, (_, a) => [0, 1, 2].map((i) => shotPath(`a${a}-${i}`))).flat();
  assert.deepStrictEqual(calls, [...shots, PAGE_SOURCE]);
});

test("确定性 / 导航 step（设备）：acts 恒为空数组，抛出的异常只进 message、不补一条 error act", () => {
  for (const kind of ["deterministic", "navigation"] as const) {
    const doc = build({
      snapshot: failedDeviceSnap({ step_kind: kind }), status: "error", message: "E: boom",
      // 起点标记读失败时切片可能带进历史 execution：这类 step 不调 AI，一律不映射
      executions: [exec(task({ shot: "old", thought: "历史" }))], prompt: null, error: "E: boom",
    });
    assert.deepStrictEqual(doc, docOf({ status: "error", message: "E: boom", ...failedDeviceKeys({ step_kind: kind }), acts: [] }), kind);
  }
});

test("stepEvidenceRef（设备）：确定性与导航 step 在 failed / error 时产 acts:[] 的 evidence，passed 不产", async () => {
  const runDir = tmpRun();
  const { hook, calls } = spyHook(runDir, "sc");
  const cases = [
    { kind: "deterministic", status: "failed", index: 0 },
    { kind: "deterministic", status: "error", index: 1 },
    { kind: "navigation", status: "error", index: 2 },
    { kind: "navigation", status: "failed", index: 3 },
  ] as const;
  for (const c of cases) {
    const produced = await stepEvidenceRef(hook, {
      scenarioId: "s:1", step: { index: c.index, keyword: "When", text: "x" }, status: c.status,
      message: "原因", agent: fixtureAgent, execFrom: 2,
      snapshot: failedDeviceSnap({ step_kind: c.kind }), prompt: null, votes: [], error: c.status === "error" ? "E: x" : null,
    });
    const file = path.join(runDir, "evidence", "s_1-a9a8751f", `step-${c.index}`, "evidence.json");
    // 要产 evidence：返回值整份比对，没有截图，只引用快照里的原始控件树；写出的文件读回整份
    assert.deepStrictEqual({ produced, doc: jsonValue(readText(file)) }, {
      produced: { ref: fileRef(file), screenshots: [PAGE_SOURCE] },
      doc: docOf({
        scope_id: "sc", scenario_id: "s:1", step_index: c.index, step: { keyword: "When", text: "x" }, status: c.status, message: "原因",
        ...failedDeviceKeys({ step_kind: c.kind }), acts: [],
      }),
    }, `${c.kind} ${c.status} 要产 evidence`);
  }
  // 每个 step 先算原始控件树的 ref、再上传 evidence.json，不记日志
  assert.deepStrictEqual(calls, cases.flatMap((c) => [
    ["refFor", PAGE_SOURCE], ["toReportRef", path.join(runDir, "evidence", "s_1-a9a8751f", `step-${c.index}`, "evidence.json")],
  ]));
  // passed 的确定性 / 导航 step 不产（设备快照此时不带控件键）。不传 logFn：日志的缺省出口是进程的标准错误，一并取回
  calls.length = 0;
  const passed: unknown[] = [];
  const stderr = await captureStderr(async () => {
    for (const kind of ["deterministic", "navigation"] as const) {
      passed.push(await stepEvidenceRef({ runDir, scopeId: "sc", uploader: hook.uploader }, {
        scenarioId: "s:2", step: { index: 0, keyword: "Given", text: "x" }, status: "passed", message: null,
        agent: fixtureAgent, execFrom: 2, snapshot: { step_kind: kind, url: null, url_missing: "not_applicable" },
        prompt: null, votes: [], error: null,
      }));
    }
  });
  // 两种都不产：不算 ref、不上传、不写日志，也不留证据目录
  assert.deepStrictEqual({ passed, calls, stderr, evidenceDir: fs.existsSync(path.join(runDir, "evidence", "s_2-e9439310", "step-0")) }, {
    passed: [null, null], calls: [], stderr: "", evidenceDir: false,
  });
});

test("stepEvidenceRef（设备）：AI step 各状态都产并带 step_kind", async () => {
  const runDir = tmpRun();
  for (const [i, status] of (["passed", "failed", "error"] as const).entries()) {
    const { hook, calls } = spyHook(runDir, "sc");
    const produced = await stepEvidenceRef(hook, {
      scenarioId: "s:1", step: { index: i, keyword: "Then", text: "对吗" }, status, message: null,
      agent: fixtureAgent, execFrom: 1, snapshot: status === "passed" ? DEVICE_AI_SNAP : failedDeviceSnap(),
      prompt: "对吗", votes: [status === "passed"], error: status === "error" ? "E: x" : null,
    });
    const file = path.join(runDir, "evidence", "s_1-a9a8751f", `step-${i}`, "evidence.json");
    // 返回值整份比对：fixture 里本 step 那个 execution 的一张截图；failed 与 error 的快照另带原始控件树。写出的文件读回整份：一个 act，
    // error 时这个末 act 兜住抛出的异常
    const shot = (id: string) => fileRef(path.join(runDir, "report", "screenshots", `${id}.jpeg`));
    const booleanAct = fixtureBooleanAct({
      index: 0, vote: status === "passed", url: status === "passed" ? "https://m.example.com/list" : null, failed: status !== "passed", shot,
      error: status === "error" ? "E: x" : null,
    });
    const referenced = status === "passed" ? [FIXTURE_SHOT(runDir)] : [FIXTURE_SHOT(runDir), PAGE_SOURCE];
    assert.deepStrictEqual({ produced, calls, doc: jsonValue(readText(file)) }, {
      produced: { ref: fileRef(file), screenshots: referenced },
      calls: [...referenced.map((p) => ["refFor", p]), ["toReportRef", file]],
      doc: docOf({
        scope_id: "sc", scenario_id: "s:1", step_index: i, step: { keyword: "Then", text: "对吗" }, status,
        ...(status === "passed" ? { step_kind: "ai", url: "https://m.example.com/list", url_missing: null } : failedDeviceKeys()),
        acts: [{ ...booleanAct, prompt: "对吗" }],
      }),
    }, status);
  }
});

test("stepEvidenceRef（设备）：AI step 在 step 前核对失败、没调 AI 时同样产（acts 为空数组），已写盘的原始控件树被引用并回传", async () => {
  const runDir = tmpRun();
  const { hook, calls } = spyHook(runDir, "sc");
  const pageSource = path.join(runDir, "device", "page-source-1.xml");
  const produced = await stepEvidenceRef(hook, {
    scenarioId: "s:1", step: { index: 4, keyword: "When", text: "点一下" }, status: "error", message: "未能切回原生界面",
    agent: fixtureAgent, execFrom: FIXTURE.executions.length,
    snapshot: failedDeviceSnap({ page_source_path: pageSource }), prompt: null, votes: [], error: null,
  });
  const file = path.join(runDir, "evidence", "s_1-a9a8751f", "step-4", "evidence.json");
  // 设备上 AI step 一律产（ADR 0052 决策 2 第 4 步）。返回值整份比对：没有截图，只有原始控件树随 evidence 回传入队
  assert.deepStrictEqual({ produced, calls }, {
    produced: { ref: fileRef(file), screenshots: [pageSource] }, calls: [["refFor", pageSource], ["toReportRef", file]],
  });
  // 本 step 没调 AI、也没有抛出的异常，不补只带 error 的 act
  assert.deepStrictEqual(jsonValue(readText(file)), docOf({
    scope_id: "sc", scenario_id: "s:1", step_index: 4, step: { keyword: "When", text: "点一下" }, status: "error", message: "未能切回原生界面",
    ...failedDeviceKeys({ page_source: fileRef(pageSource) }), acts: [],
  }));
});

test("stepEvidenceRef（设备）：原始控件树的文件随截图一起回传给调用方入队，本模块自己不入队", async () => {
  const runDir = tmpRun();
  const { hook, calls } = spyHook(runDir, "sc");
  const pageSource = path.join(runDir, "device", "page-source-0.xml");
  const produced = await stepEvidenceRef(hook, {
    scenarioId: "s:1", step: STEP, status: "failed", message: null, agent: fixtureAgent, execFrom: 1,
    snapshot: failedDeviceSnap({ page_source_path: pageSource }), prompt: STEP.text, votes: [false], error: null,
  });
  const file = path.join(runDir, "evidence", "s_1-a9a8751f", "step-2", "evidence.json");
  // 返回值整份比对：截图在前、原始控件树在后，回传的正是算过 URI 的那几份文件；入队排在 step_done emit 之后，由调用方做
  assert.deepStrictEqual({ produced, calls }, {
    produced: { ref: fileRef(file), screenshots: [FIXTURE_SHOT(runDir), pageSource] },
    calls: [["refFor", FIXTURE_SHOT(runDir)], ["refFor", pageSource], ["toReportRef", file]],
  });
  assert.deepStrictEqual(jsonValue(readText(file)), docOf({
    scope_id: "sc", scenario_id: "s:1", status: "failed", ...failedDeviceKeys({ page_source: fileRef(pageSource) }),
    acts: [fixtureBooleanAct({ index: 0, vote: false, url: null, failed: true, shot: (id) => fileRef(path.join(runDir, "report", "screenshots", `${id}.jpeg`)) })],
  }));
});

test("stepEvidenceRef（设备）：控件文本与地址里的签名与令牌在写盘前脱敏，含 XML 实体转义形态", async () => {
  const runDir = tmpRun();
  const { hook, calls } = spyHook(runDir, "sc");
  const signed = "https://b/k?X-Amz-Date=1&amp;X-Amz-Signature=abc&amp;X-Amz-Expires=9";
  const tokenUrl = "https://h.example/x?a=1&gherkai_tunnel_token=tok123&b=2";
  const produced = await stepEvidenceRef(hook, {
    scenarioId: "s:1", step: { index: 0, keyword: "When", text: "x" }, status: "error", message: "E: x",
    agent: fixtureAgent, execFrom: 2, prompt: null, votes: [], error: "E: x",
    snapshot: failedDeviceSnap({
      step_kind: "deterministic", url: tokenUrl, url_missing: null,
      controls: { items: [{ type: "WebView", id: null, text: signed, a11y_id: null }], total: 1, truncated: false },
    }),
  });
  // 返回值整份比对：没有截图，只引用快照里的原始控件树
  const file = path.join(runDir, "evidence", "s_1-a9a8751f", "step-0", "evidence.json");
  assert.deepStrictEqual({ produced, calls }, {
    produced: { ref: fileRef(file), screenshots: [PAGE_SOURCE] }, calls: [["refFor", PAGE_SOURCE], ["toReportRef", file]],
  });
  // 写出的文件整份比对（两个空格缩进、末尾没有换行）：地址里的令牌与控件文本里的签名都是 ***，原始的值一个字也不在其中
  assert.strictEqual(readText(path.join(runDir, "evidence", "s_1-a9a8751f", "step-0", "evidence.json")), JSON.stringify({
    schema_version: 1, engine: "midscene", scope_id: "sc", scenario_id: "s:1", step_index: 0,
    step: { keyword: "When", text: "x" }, status: "error", message: "E: x",
    step_kind: "deterministic", url: "https://h.example/x?a=1&gherkai_tunnel_token=***&b=2", url_missing: null,
    controls: {
      items: [{ type: "WebView", id: null, text: "https://b/k?X-Amz-Date=1&amp;X-Amz-Signature=***&amp;X-Amz-Expires=9", a11y_id: null }],
      total: 1, truncated: false,
    },
    controls_missing: null, page_source: "file:///tmp/run/midscene-run/device/page-source-3.xml", page_source_truncated: true, acts: [],
  }, null, 2));
});
