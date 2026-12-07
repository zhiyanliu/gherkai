// 驱动适配器的命令契约快照与失败归类（ADR 0052 决策 4、8；ADR 0048 决策 7；ADR 0051 决策 4、8），以及界面实现把 Midscene 的
// 动作翻成适配器原语的方式（ADR 0052 决策 7）。运行：npm test（只执行本文件的命令见 DEVELOPMENT.md「测试」节）。
//
// 快照在 fixtures/<适配器>.commands.json：每个用例给出原语名（call）、输入（input）、原语执行时的上下文（context：坐标比例与 iOS
// 的输入上下文）、假 driver 的应答（responses，可缺），以及适配器经 driver 发出的命令序列（commands：方法名与参数；在网页上下文
// 里发出的命令收在 withWebContext 下）。改动任何原语发出的命令都必须显式改快照，本测试不自动重写它（ADR 0052 决策 8）。
// 同一份用例也是 ADR 0052 决策 8 的真机重新探测工具的对照基准：按用例在真实会话里执行原语，再与这里的命令序列比对。
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import type { Browser } from "webdriverio";
import type { AgentOpt } from "@midscene/core";
import type { DeviceAction } from "@midscene/core/device";
import { attachClassification, readClassification, type StepClassification } from "../../worker/surface.mjs";
import { RESULT_UNKNOWN_MESSAGE, commandFailedMessage, createCommandGuard } from "../guard.mjs";
import { CONTROLS_MAX_ITEMS } from "../limits.mjs";
import {
  AppiumInterface, DISMISS_KEYBOARD_ACTION, keyboardNotDismissedMessage, adapterRegistry, createAppiumInterface, createDeviceAgentFactory,
  driverTextMatchAllowed, type DeviceAdapter, type InputContext, type PrimitiveContext,
} from "../interface.mjs";
import {
  createUiAutomator2Adapter, extractAndroidControls, undeliverableAddressChars, uiautomator2Entry,
} from "./uiautomator2.mjs";
import {
  ACCESSORY_DISMISS_BUTTON_QUERY, IOS_DISMISS_KEY_LABELS, KEYBOARD_DISMISS_KEY_QUERY,
  READ_ONLY_MOBILE_COMMANDS as IOS_READ_ONLY, XCUITEST, activeAppInfo, createXcuitestAdapter, deviceScreenInfo, extractIosControls, xcuitestEntry,
} from "./xcuitest.mjs";
import { READ_ONLY_MOBILE_COMMANDS as ANDROID_READ_ONLY } from "./uiautomator2.mjs";
import { applicationLongEdge } from "../probe.mjs";
import { errorShape, plainError, thrown } from "../../../testing/worker-exit.mjs";

const FIXTURES = path.join(import.meta.dirname, "fixtures");
const W3C_ELEMENT_KEY = "element-6066-11e4-a52e-4f735466cecf";
const FOREGROUND_POLL = { attempts: 3, intervalMs: 250 };

// ---- 假 driver：记录每条命令，按用例给的应答返回 ----

type Recorded = { method: string; args: unknown[] } | { withWebContext: Recorded[] };

interface Recorder {
  driver: Browser;
  commands: Recorded[];
  sleeps: number[];
  ctx(scale: number, inputContext: InputContext | null): PrimitiveContext;
  sleep(ms: number): Promise<void>;
}

/** responses 的每个值是按调用次序给出的应答；Error 实例表示这一次调用抛出它。 */
function recorder(responses: Record<string, unknown[]> = {}): Recorder {
  const root: Recorded[] = [];
  let current = root;
  const sleeps: number[] = [];
  const queues = new Map(Object.entries(responses).map(([k, v]) => [k, [...v]]));
  const defaults: Record<string, () => unknown> = {
    getActiveElement: () => ({ [W3C_ELEMENT_KEY]: "active-1" }),
    isKeyboardShown: () => false,  // 收起之后的核对：缺省当作已收起
  };
  const driver = new Proxy({}, {
    get(_t, prop) {
      if (typeof prop !== "string" || prop === "then") return undefined;
      return async (...args: unknown[]) => {
        current.push({ method: prop, args: JSON.parse(JSON.stringify(args)) as unknown[] });
        // execute 的应答可按「execute <mobile: 命令>」注入，只影响那一条 mobile: 命令（iOS 的点按、输入与收起键盘都经 execute 发出）
        const byCommand = prop === "execute" && typeof args[0] === "string" ? queues.get(`execute ${args[0]}`) : undefined;
        const queue = byCommand && byCommand.length > 0 ? byCommand : queues.get(prop);
        if (queue && queue.length > 0) {
          const next = queue.shift();
          if (next instanceof Error) throw next;
          return next;
        }
        return defaults[prop]?.();
      };
    },
  }) as unknown as Browser;
  return {
    driver,
    commands: root,
    sleeps,
    ctx: (scale, inputContext) => ({
      driver, scale, inputContext,
      async withWebContext<T>(fn: () => Promise<T> | T): Promise<T> {
        const inner: Recorded[] = [];
        const outer = current;
        outer.push({ withWebContext: inner });
        current = inner;
        try { return await fn(); } finally { current = outer; }
      },
    }),
    sleep: async (ms) => { sleeps.push(ms); },
  };
}

function flatten(commands: Recorded[]): Array<{ method: string; args: unknown[] }> {
  return commands.flatMap((c) => ("withWebContext" in c ? flatten(c.withWebContext) : [c]));
}

/** 命令守卫给结果已知的命令失败挂的标记：engine_error，消息保留一行原因。sessionRunningConfirmed 表示守卫在失败后查到会话仍为
 *  RUNNING；查询本身失败、或窗口已关闭没查时守卫不带这项事实。假 driver 直接抛出带这个标记的异常，模拟经守卫发出的命令。 */
function guardMarked(error: Error, sessionRunningConfirmed: boolean): Error {
  const failure: StepClassification = { errorType: "engine_error", message: commandFailedMessage(error.message) };
  return attachClassification(error, sessionRunningConfirmed ? { ...failure, sessionRunningConfirmed: true } : failure);
}

/** 抛出物的整份形态，用来与期望整份相比：可比形态（类名、name、整句、自有可枚举属性与 cause）并上挂在它上面的 step 级归类（归类挂在
 *  不可枚举的 symbol 键上、不在可比形态里，单独读出）。 */
const classified = (e: unknown) => ({ ...errorShape(e), classification: readClassification(e) });

// 期望里的整句写成字面量，不取被测模块的常量；几条用例共用的写成下面的常量
const DEEP_LINK_UNSUPPORTED_TEXT = "这台设备不支持经系统打开地址，无法执行这一步；请改写为 AI 步，或换一台设备";
const APP_DID_NOT_HANDLE_TEXT = "被测应用未处理该地址；请改用应用能处理的地址，或确认应用声明了这个链接";
const SESSION_LOST_TEXT = "远程访问会话在执行中途结束，本 scope 余下的 step 未执行；可缩短 scope 或检查是否有人手动停止了会话";
const KEEP_OR_REMOVE_STEP = "这一步无法按用例的写法完成；若下一步的目标没有被键盘遮住，去掉用例里的「收起键盘」即可";
const ANDROID_KEYBOARD_STAYS_TEXT = `键盘仍然显示：系统的收起键盘命令没有收起这台设备上的键盘，${KEEP_OR_REMOVE_STEP}`;
const IOS_KEYBOARD_STAYS_TEXT = `键盘仍然显示：已点击键盘的收起控件（Done / 完成）但键盘没有收起（或点击没有成功），${KEEP_OR_REMOVE_STEP}`;
const IOS_NO_DISMISS_CONTROL_TEXT = "键盘仍然显示：收起键盘的动作只点键盘上的 Done / 完成键或键盘上方工具栏里的 Done，这台设备上当前的输入框没有这样的控件，"
  + `${KEEP_OR_REMOVE_STEP}；若这个输入框靠 Return 键或点击空白处收起，把用例改写成「按下 Return」或「点击空白处」后重新运行，本次不再换别的方式尝试`;

// ---- 快照用例 ----

interface ContractCase {
  name: string;
  call: string;
  context?: { scale?: number; inputContext?: InputContext | null };
  input?: Record<string, unknown>;
  responses?: Record<string, unknown[]>;
  /** 命令序列取决于设备此刻的界面（收起键盘按控件树选路线）：离线按 responses 回放仍逐条比对，真机重新探测工具只核形态是否被拒。 */
  device_dependent?: string;
  commands: Recorded[];
}

interface ContractFixture {
  automationName: string;
  cases: ContractCase[];
}

function loadFixture(name: string): ContractFixture {
  return JSON.parse(fs.readFileSync(path.join(FIXTURES, `${name}.commands.json`), "utf-8")) as ContractFixture;
}

const PRIMITIVES = [
  "tap", "longPress", "scroll", "typeText", "keyboardPress", "clearInput", "hideKeyboard", "keyboardShown", "home", "back", "deepLink",
] as const;

async function runCase(make: (rec: Recorder) => DeviceAdapter, c: ContractCase): Promise<Recorded[]> {
  const rec = recorder(c.responses);
  const adapter = make(rec);
  const ctx = rec.ctx(c.context?.scale ?? 1, c.context?.inputContext ?? null);
  const i = (c.input ?? {}) as Record<string, any>;
  switch (c.call) {
    case "tap": await adapter.tap(ctx, i.point); break;
    case "longPress": await adapter.longPress(ctx, i.point, i.durationMs); break;
    case "scroll": await adapter.scroll(ctx, { direction: i.direction, distance: i.distance ?? null, screen: i.screen }); break;
    case "typeText": await adapter.typeText(ctx, i.text); break;
    case "keyboardPress": await adapter.keyboardPress(ctx, i.keyName); break;
    case "clearInput": await adapter.clearInput(ctx); break;
    case "hideKeyboard": await adapter.hideKeyboard(ctx); break;
    case "keyboardShown": await adapter.keyboardShown(ctx); break;
    case "home": await adapter.systemButtons.home.press(ctx); break;
    case "back": {
      const back = adapter.systemButtons.back;
      assert.ok(back !== null, `${c.name}：这个适配器没有返回键`);
      await back.press(ctx);
      break;
    }
    case "deepLink": await adapter.deepLink(rec.driver, i.address, i.appId ?? null); break;
    default: throw new Error(`快照里的原语名 ${JSON.stringify(c.call)} 不在 ${PRIMITIVES.join("、")} 之中`);
  }
  return rec.commands;
}

const ADAPTERS: Array<{ fixture: string; make: (rec: Recorder) => DeviceAdapter; primitives: readonly string[] }> = [
  {
    fixture: "uiautomator2",
    make: (rec) => createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL, sleep: (ms) => rec.sleep(ms) }),
    primitives: PRIMITIVES,
  },
  { fixture: "xcuitest", make: () => createXcuitestAdapter(), primitives: PRIMITIVES.filter((p) => p !== "back") },
];

for (const { fixture, make, primitives } of ADAPTERS) {
  test(`${fixture}：每个原语发出的命令与快照完全一致`, async () => {
    const doc = loadFixture(fixture);
    assert.equal(doc.automationName, make(recorder()).automationName);
    for (const c of doc.cases) {
      const actual = await runCase(make, c);
      assert.deepEqual(actual, c.commands, `${c.name}：实际发出 ${JSON.stringify(actual)}`);
    }
  });

  test(`${fixture}：快照覆盖了适配器的每个原语`, () => {
    const covered = new Set(loadFixture(fixture).cases.map((c) => c.call));
    const missing = primitives.filter((p) => !covered.has(p));
    assert.deepEqual(missing, [], `快照缺少这些原语的用例：${missing.join("、")}`);
  });
}

test("Android：输入只发 mobile: type，全程不用 W3C 指针或键盘动作", async () => {
  const doc = loadFixture("uiautomator2");
  const typing = doc.cases.filter((c) => c.call === "typeText");
  assert.ok(typing.length > 0);
  for (const c of typing) {
    assert.deepEqual(flatten(c.commands).map((x) => x.args[0]), ["mobile: type"], c.name);
  }
  const all = flatten(doc.cases.flatMap((c) => c.commands));
  assert.deepEqual([...new Set(all.map((x) => x.method))].sort(), ["execute", "getCurrentPackage", "hideKeyboard", "isKeyboardShown"]);
  const clear = doc.cases.find((c) => c.call === "clearInput")!;
  assert.ok(flatten(clear.commands).every((x) => JSON.stringify(x.args) === JSON.stringify(["mobile: pressKey", { keycode: 67 }])));
});

test("iOS：不发旧版 POST /keys、不用 W3C 指针拖动，pressButton 只出现在主屏键", async () => {
  const doc = loadFixture("xcuitest");
  for (const c of doc.cases) {
    const cmds = flatten(c.commands);
    for (const x of cmds) {
      assert.ok(!["keys", "sendKeys", "performActions", "releaseActions", "touchAction"].includes(x.method), `${c.name}：${x.method}`);
      if (x.method === "execute") {
        assert.notEqual(x.args[0], "mobile: dragFromToForDuration", c.name);
        if (x.args[0] === "mobile: pressButton") assert.equal(c.call, "home", c.name);
      }
    }
  }
  const typing = doc.cases.filter((c) => c.call === "typeText" || c.call === "keyboardPress" || c.call === "clearInput");
  for (const c of typing) {
    assert.deepEqual(flatten(c.commands).map((x) => x.method), ["getActiveElement", "elementSendKeys"], c.name);
  }
  assert.equal(createXcuitestAdapter().systemButtons.back, null, "iOS 没有系统返回键");
});

test("iOS：坐标为截图像素除以探测得到的比例", async () => {
  const rec = recorder();
  const adapter = createXcuitestAdapter();
  await adapter.tap(rec.ctx(3, null), { x: 900, y: 1500 });
  await adapter.tap(rec.ctx(2, null), { x: 900, y: 1500 });
  assert.deepEqual(rec.commands, [
    { method: "execute", args: ["mobile: tap", { x: 300, y: 500 }] },
    { method: "execute", args: ["mobile: tap", { x: 450, y: 750 }] },
  ]);
});

// ---- 收起键盘 ----

test("收起键盘：Android 发一条不带参数的 hideKeyboard；iOS 先读控件树、经类链查询取句柄后点击元素，标签表只含纯收起语义；iOS 不论输入上下文都不切入网页上下文", async () => {
  for (const c of loadFixture("uiautomator2").cases.filter((c) => c.call === "hideKeyboard")) {
    assert.deepEqual(c.commands, [{ method: "hideKeyboard", args: [] }], c.name);
  }
  const ios = loadFixture("xcuitest").cases.filter((c) => c.call === "hideKeyboard");
  assert.ok(ios.length >= 3, "iOS 至少有键盘路线、工具栏路线与无键盘三条用例");
  for (const c of ios) {
    const flat = flatten(c.commands);
    assert.deepEqual(flat[0], { method: "getPageSource", args: [] }, `${c.name}：先读一次控件树`);
    assert.ok(!c.commands.some((x) => "withWebContext" in x), `${c.name}：不切入网页上下文`);
    for (const x of flat.filter((x) => x.method === "findElements")) {
      assert.equal(x.args[0], "-ios class chain", c.name);
      assert.ok([KEYBOARD_DISMISS_KEY_QUERY, ACCESSORY_DISMISS_BUTTON_QUERY].includes(x.args[1] as string), c.name);
    }
    assert.ok(typeof c.device_dependent === "string" && c.device_dependent.length > 0, `${c.name}：命令序列取决于设备，快照须标明`);
  }
  const all = ios.flatMap((c) => flatten(c.commands));
  assert.ok(all.some((x) => x.args[1] === KEYBOARD_DISMISS_KEY_QUERY) && all.some((x) => x.args[1] === ACCESSORY_DISMISS_BUTTON_QUERY), "两条查询都有用例");
  assert.ok(all.some((x) => x.method === "elementClick") && all.some((x) => x.method === "getElementRect"), "点击元素与按矩形核对都有用例");
  // 标签表只含纯收起语义：不含 return（键面随输入框类型变）与会提交或移动焦点的键（search、go、next、send、join 与它们的中文键面）；
  // 两条查询都带全部标签，不分大小写比对
  assert.deepEqual(IOS_DISMISS_KEY_LABELS, ["done", "完成", "hide keyboard", "收起键盘", "隐藏键盘"]);
  const labels = 'label ==[c] "done" OR label ==[c] "完成" OR label ==[c] "hide keyboard" OR label ==[c] "收起键盘" OR label ==[c] "隐藏键盘"';
  assert.equal(KEYBOARD_DISMISS_KEY_QUERY, `**/XCUIElementTypeKeyboard/**/*[\`${labels}\`]`);
  assert.equal(ACCESSORY_DISMISS_BUTTON_QUERY, `**/XCUIElementTypeToolbar/**/XCUIElementTypeButton[\`${labels}\`]`);
  const contexts = new Set(ios.map((c) => c.context?.inputContext));
  assert.ok(contexts.has("native") && contexts.has("web"), "iOS 两种输入上下文都有用例");
});

// ---- 未映射的键 ----

test("未映射的键名记 capability_unavailable，不发任何命令", async () => {
  const cases: Array<[DeviceAdapter, InputContext | null, string]> = [
    [createXcuitestAdapter(), "native", "Tab"],
    [createXcuitestAdapter(), "web", "Escape"],
    [createXcuitestAdapter(), "native", "Control+A"],
    [createXcuitestAdapter(), "native", "Home"],
    [createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL }), null, "Control+A"],
    [createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL }), null, "F13"],
  ];
  for (const [adapter, inputContext, key] of cases) {
    const rec = recorder();
    await assert.rejects(adapter.keyboardPress(rec.ctx(adapter.automationName === XCUITEST ? 3 : 1, inputContext), key), (e) => {
      const message = `这台设备上不能按下 ${JSON.stringify(key)} 键；请改写这一步，避免依赖这个按键`;
      assert.deepEqual(classified(e), { type: "Error", name: "Error", message, fields: {}, classification: { errorType: "capability_unavailable", message } });
      return true;
    });
    assert.deepEqual(rec.commands, [], `${adapter.automationName} ${key}`);
  }
});

test("iOS 的输入原语需要能力探测给出的输入上下文", async () => {
  const rec = recorder();
  await assert.rejects(createXcuitestAdapter().typeText(rec.ctx(3, null), "x"), (e) => {
    assert.deepEqual(classified(e), { type: "Error", name: "Error", message: "iOS 设备的输入需要能力探测给出的输入上下文", fields: {}, classification: null });
    return true;
  });
  assert.deepEqual(rec.commands, []);
});

// ---- DeepLink：Android ----

test("Android：地址按 RFC 3986 字符集校验，; ' ( ) 与非 URI 字符在发命令前拒绝", async () => {
  // { } 实测逐字送达，但不在 RFC 3986 字符集内，按字符集拒收（ADR 0048 决策 7 规定发命令前按 RFC 3986 字符集校验）。
  for (const bad of [";", "'", "(", ")", " ", "|", "<", ">", "\"", "{", "}", "\\", "^", "`", "é", "中"]) {
    const address = `myshop://cart?x=a${bad}b`;
    assert.deepEqual(undeliverableAddressChars(address), [bad], JSON.stringify(bad));
    const rec = recorder();
    const adapter = createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL, sleep: rec.sleep });
    await assert.rejects(adapter.deepLink(rec.driver, address, "com.example.shop"), (e) => {
      const message = `地址含有设备无法原样传递的字符 ${JSON.stringify(bad)}；请把这些字符改为百分号编码（例如把 ( 写成 %28）后重试`;
      assert.deepEqual(classified(e), { type: "Error", name: "Error", message, fields: {}, classification: { errorType: "capability_unavailable", message } });
      return true;
    });
    assert.deepEqual(rec.commands, [], "校验不过时不发命令");
  }
  // 网页目标经同一条驱动路径传地址，同样校验
  const rec = recorder();
  await assert.rejects(createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL }).deepLink(rec.driver, "https://a.example/(x)", null),
    (e) => {
      const message = '地址含有设备无法原样传递的字符 "("、")"；请把这些字符改为百分号编码（例如把 ( 写成 %28）后重试';
      assert.deepEqual(classified(e), { type: "Error", name: "Error", message, fields: {}, classification: { errorType: "capability_unavailable", message } });
      return true;
    });
  assert.deepEqual(rec.commands, []);
  // 多个违规字符按出现顺序各列一次
  assert.deepEqual(undeliverableAddressChars("x://a;b(c);d e"), [";", "(", ")", " "]);
});

test("Android：实测逐字送达的字符与已百分号编码的字符放行", async () => {
  const address = "myshop://p/a-b_c.d~e?q=+%20%E4%B8%AD&[x]=1#f!*$,@:/?=";
  assert.deepEqual(undeliverableAddressChars(address), []);
  const rec = recorder({ getCurrentPackage: ["com.example.shop"] });
  await createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL, sleep: rec.sleep }).deepLink(rec.driver, address, "com.example.shop");
  assert.deepEqual(rec.commands, [
    { method: "execute", args: ["mobile: deepLink", { url: "myshop://p/a-b_c.d~e?q=+%20%E4%B8%AD&[x]=1#f!*$,@:/?=", package: "com.example.shop" }] },
    { method: "getCurrentPackage", args: [] },
  ]);
});

test("Android：应用未处理该地址记 capability_unavailable，不核对前台包名", async () => {
  const driverError = guardMarked(Object.assign(
    new Error("An unknown server-side error occurred: Unable to resolve Intent { act=VIEW dat=myshop://x }"), { name: "unknown error" }), true);
  const rec = recorder({ execute: [driverError] });
  await assert.rejects(
    createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL, sleep: rec.sleep }).deepLink(rec.driver, "myshop://x", "com.example.shop"),
    (e) => {
      assert.equal(e, driverError, "归类挂在驱动原来的异常上，日志仍能看到驱动的报错");
      assert.deepEqual(readClassification(e), { errorType: "capability_unavailable", message: APP_DID_NOT_HANDLE_TEXT });
      return true;
    });
  assert.deepEqual(rec.commands, [{ method: "execute", args: ["mobile: deepLink", { url: "myshop://x", package: "com.example.shop" }] }]);
});

test("Android：网页目标上的同一报错不归应用未处理，原样抛出", async () => {
  const driverError = guardMarked(new Error("Unable to resolve Intent"), true);
  const rec = recorder({ execute: [driverError] });
  await assert.rejects(createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL }).deepLink(rec.driver, "https://a.example/", null), (e) => {
    assert.equal(e, driverError);
    assert.deepEqual(readClassification(e),
      { errorType: "engine_error", message: "设备命令执行失败：Unable to resolve Intent", sessionRunningConfirmed: true }, "守卫挂的标记原样传出");
    return true;
  });
});

const DEEP_LINK_TO_SHOP = { method: "execute", args: ["mobile: deepLink", { url: "myshop://x", package: "com.example.shop" }] };
const CURRENT_PACKAGE = { method: "getCurrentPackage", args: [] };

test("Android：命令成功后前台始终不是被测应用记 engine_error，轮询有界", async () => {
  const rec = recorder({ getCurrentPackage: ["com.android.chrome", "com.android.chrome", "com.android.chrome", "com.example.shop"] });
  await assert.rejects(
    createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL, sleep: rec.sleep }).deepLink(rec.driver, "myshop://x", "com.example.shop"),
    (e) => {
      const message = "打开地址后前台不是被测应用；请改用应用能处理的地址，或确认应用声明了这个链接";
      assert.deepEqual(classified(e), { type: "Error", name: "Error", message, fields: {}, classification: { errorType: "engine_error", message } });
      return true;
    });
  assert.deepEqual(rec.commands, [DEEP_LINK_TO_SHOP, CURRENT_PACKAGE, CURRENT_PACKAGE, CURRENT_PACKAGE]);
  assert.deepEqual(rec.sleeps, [250, 250], "第一次核对不等待，之后每次间隔一次");
});

test("Android：前台在轮询期间切到被测应用即成功", async () => {
  const rec = recorder({ getCurrentPackage: ["com.android.launcher3", "com.example.shop"] });
  await createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL, sleep: rec.sleep }).deepLink(rec.driver, "myshop://x", "com.example.shop");
  assert.deepEqual(rec.commands, [DEEP_LINK_TO_SHOP, CURRENT_PACKAGE, CURRENT_PACKAGE]);
  assert.deepEqual(rec.sleeps, [250]);
});

test("Android：前台轮询参数必须是正整数次与非负间隔", () => {
  for (const foregroundPoll of [{ attempts: 0, intervalMs: 10 }, { attempts: 1.5, intervalMs: 10 }, { attempts: 2, intervalMs: -1 }]) {
    assert.deepStrictEqual(thrown(() => createUiAutomator2Adapter({ foregroundPoll })),
      plainError(`foregroundPoll 须为正整数次与非负间隔，收到 ${JSON.stringify(foregroundPoll)}`));
  }
});

// ---- DeepLink：iOS ----

const XCODE_SDK_ERROR = "The current Xcode SDK does not support opening of URLs with given application";
const deepLinkIos = (url: string) => ({ method: "execute", args: ["mobile: deepLink", { url, bundleId: "com.example.app" }] });

test("iOS：首次遇到不支持打开地址记 capability_unavailable 并缓存到本会话", async () => {
  const driverError = guardMarked(
    new Error(`An unknown server-side error occurred while processing the command. Original error: ${XCODE_SDK_ERROR}`), true);
  const rec = recorder({ execute: [driverError] });
  const adapter = createXcuitestAdapter();
  await assert.rejects(adapter.deepLink(rec.driver, "myapp://a", "com.example.app"), (e) => {
    assert.equal(e, driverError);
    assert.deepEqual(readClassification(e), { errorType: "capability_unavailable", message: DEEP_LINK_UNSUPPORTED_TEXT });
    return true;
  });
  await assert.rejects(adapter.deepLink(rec.driver, "myapp://b", "com.example.app"), (e) => {
    assert.deepEqual(classified(e), { type: "Error",
      name: "Error", message: DEEP_LINK_UNSUPPORTED_TEXT, fields: {}, classification: { errorType: "capability_unavailable", message: DEEP_LINK_UNSUPPORTED_TEXT },
    });
    return true;
  });
  assert.deepEqual(rec.commands, [deepLinkIos("myapp://a")], "缓存之后不再发命令");
  // 结论只属于这一个会话：新会话选出的新适配器照常发命令
  const rec2 = recorder();
  await createXcuitestAdapter().deepLink(rec2.driver, "myapp://a", "com.example.app");
  assert.deepEqual(rec2.commands, [deepLinkIos("myapp://a")]);
});

test("iOS：其它失败原样抛出，不进缓存", async () => {
  const timeout = Object.assign(new Error("Request timed out!"), { code: "ETIMEDOUT" });
  const rec = recorder({ execute: [timeout] });
  const adapter = createXcuitestAdapter();
  await assert.rejects(adapter.deepLink(rec.driver, "myapp://a", "com.example.app"), (e) => {
    assert.equal(e, timeout);
    assert.equal(readClassification(e), null);
    return true;
  });
  await adapter.deepLink(rec.driver, "myapp://a", "com.example.app");
  assert.deepEqual(rec.commands, [deepLinkIos("myapp://a"), deepLinkIos("myapp://a")]);
});

test("会话丢失与结果未知的标记原样传出：不改归类，也不缓存能力否定", async () => {
  // 守卫在会话已不在运行时挂 session_lost；此时驱动文本即使匹配也不能据此归类（ADR 0051 决策 4「先查会话状态」）。
  const lostIos = attachClassification(new Error(XCODE_SDK_ERROR), { errorType: "session_lost", message: "会话丢失" });
  const recIos = recorder({ execute: [lostIos] });
  const ios = createXcuitestAdapter();
  await assert.rejects(ios.deepLink(recIos.driver, "myapp://a", "com.example.app"), (e) => {
    assert.equal(e, lostIos);
    assert.deepEqual(readClassification(e), { errorType: "session_lost", message: "会话丢失" });
    return true;
  });
  await ios.deepLink(recIos.driver, "myapp://a", "com.example.app");
  assert.deepEqual(recIos.commands, [deepLinkIos("myapp://a"), deepLinkIos("myapp://a")], "没有缓存");

  // 结果未知（客户端超时或传输层故障）同样不按驱动文本再归类
  const unknownAndroid = attachClassification(new Error("Unable to resolve Intent"), { errorType: "engine_error", message: RESULT_UNKNOWN_MESSAGE });
  const recAndroid = recorder({ execute: [unknownAndroid] });
  await assert.rejects(createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL }).deepLink(recAndroid.driver, "myshop://x", "com.example.shop"),
    (e) => {
      assert.equal(e, unknownAndroid);
      assert.deepEqual(readClassification(e), { errorType: "engine_error", message: "设备在等待时间内没有回应，这一步可能已执行也可能未执行" });
      return true;
    });
});

test("能否按驱动文本再归类：只有守卫查到会话仍为 RUNNING、结果已知的 engine_error（ADR 0051 决策 4）", () => {
  const mark = (failure: StepClassification): Error => attachClassification(new Error("x"), failure);
  const known: StepClassification = { errorType: "engine_error", message: "设备命令执行失败：x" };
  assert.equal(driverTextMatchAllowed(mark({ ...known, sessionRunningConfirmed: true })), true);
  // 会话状态没有确认：查询本身失败、窗口已关闭没查，或异常根本没经过命令守卫
  assert.equal(driverTextMatchAllowed(mark(known)), false);
  assert.equal(driverTextMatchAllowed(new Error("x")), false);
  assert.equal(driverTextMatchAllowed("x"), false);
  // 结果未知与会话丢失原样传出；已经归过类的不再改
  assert.equal(driverTextMatchAllowed(mark({ errorType: "engine_error", message: RESULT_UNKNOWN_MESSAGE, sessionRunningConfirmed: true })), false);
  assert.equal(driverTextMatchAllowed(mark({ errorType: "session_lost", message: "会话丢失" })), false);
  assert.equal(driverTextMatchAllowed(mark({ errorType: "capability_unavailable", message: "y", sessionRunningConfirmed: true })), false);
});

test("会话状态没有确认时不按驱动文本再归类：两条驱动报错原样传出，iOS 不缓存能力否定", async () => {
  const iosText = `An unknown server-side error occurred while processing the command. Original error: ${XCODE_SDK_ERROR}`;
  const androidText = "An unknown server-side error occurred: Unable to resolve Intent { act=VIEW dat=myshop://x }";
  // 守卫查询会话状态失败时挂的结果已知 engine_error，以及没经过守卫、不带任何标记的驱动报错；两种都原样传出
  const cases: Array<[(m: string) => Error, (m: string) => StepClassification | null]> = [
    [(m) => guardMarked(new Error(m), false), (m) => ({ errorType: "engine_error", message: `设备命令执行失败：${m}` })],
    [(m) => new Error(m), () => null],
  ];
  for (const [make, mark] of cases) {
    const iosError = make(iosText);
    const rec = recorder({ execute: [iosError] });
    const ios = createXcuitestAdapter();
    await assert.rejects(ios.deepLink(rec.driver, "myapp://a", "com.example.app"), (e) => {
      assert.equal(e, iosError);
      assert.deepEqual(readClassification(e), mark(iosText));
      return true;
    });
    await ios.deepLink(rec.driver, "myapp://b", "com.example.app");
    assert.deepEqual(rec.commands, [deepLinkIos("myapp://a"), deepLinkIos("myapp://b")], "没有缓存能力否定，下一次照常发命令");

    const androidError = make(androidText);
    const recAndroid = recorder({ execute: [androidError] });
    await assert.rejects(
      createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL, sleep: recAndroid.sleep }).deepLink(recAndroid.driver, "myshop://x", "com.example.shop"),
      (e) => {
        assert.equal(e, androidError);
        assert.deepEqual(readClassification(e), mark(androidText));
        return true;
      });
  }
});

// 经真实命令守卫发出 DeepLink：守卫给每个失败都挂标记，适配器在会话仍在运行时仍须按实测过的驱动错误文本归类。
const IOS_DRIVER_ERROR = (): Error => Object.assign(
  new Error(`An unknown server-side error occurred while processing the command. Original error: ${XCODE_SDK_ERROR}`), { name: "unknown error" });
const ANDROID_DRIVER_ERROR = (): Error => Object.assign(
  new Error("An unknown server-side error occurred: Unable to resolve Intent { act=VIEW dat=myshop://x }"), { name: "unknown error" });
// 上面两个驱动报错的原文：期望里写成字面量
const IOS_DRIVER_TEXT = "An unknown server-side error occurred while processing the command. Original error: The current Xcode SDK does not support opening of URLs with given application";
const ANDROID_DRIVER_TEXT = "An unknown server-side error occurred: Unable to resolve Intent { act=VIEW dat=myshop://x }";

/** 一个打开了执行窗口的命令守卫：执行实例是记录命令的假 driver，会话状态查询恒返回 status；status 为 Error 时查询抛出它。 */
function guarded(adapter: DeviceAdapter, responses: Record<string, unknown[]>, status: string | Error) {
  const rec = recorder(responses);
  const sessionStatus = async (): Promise<string> => {
    if (status instanceof Error) throw status;
    return status;
  };
  const guard = createCommandGuard({ exec: rec.driver, adapter, sessionStatus });
  guard.openWindow(new AbortController());
  return { rec, driver: guard.driver };
}

test("经命令守卫：会话仍在运行时 DeepLink 的两条驱动报错照常归 capability_unavailable，iOS 缓存到本会话", async () => {
  const ios = createXcuitestAdapter();
  const g = guarded(ios, { execute: [IOS_DRIVER_ERROR()] }, "RUNNING");
  await assert.rejects(ios.deepLink(g.driver, "myapp://a", "com.example.app"), (e) => {
    assert.deepEqual(classified(e), { type: "Error",
      name: "unknown error", message: IOS_DRIVER_TEXT, fields: {}, classification: { errorType: "capability_unavailable", message: DEEP_LINK_UNSUPPORTED_TEXT },
    });
    return true;
  });
  await assert.rejects(ios.deepLink(g.driver, "myapp://b", "com.example.app"), (e) => {
    assert.deepEqual(classified(e), { type: "Error",
      name: "Error", message: DEEP_LINK_UNSUPPORTED_TEXT, fields: {}, classification: { errorType: "capability_unavailable", message: DEEP_LINK_UNSUPPORTED_TEXT },
    });
    return true;
  });
  assert.deepEqual(g.rec.commands, [deepLinkIos("myapp://a")], "缓存之后不再发命令");

  const android = createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL });
  const ga = guarded(android, { execute: [ANDROID_DRIVER_ERROR()] }, "RUNNING");
  await assert.rejects(android.deepLink(ga.driver, "myshop://x", "com.example.shop"), (e) => {
    assert.deepEqual(classified(e), { type: "Error",
      name: "unknown error", message: ANDROID_DRIVER_TEXT, fields: {}, classification: { errorType: "capability_unavailable", message: APP_DID_NOT_HANDLE_TEXT },
    });
    return true;
  });
  assert.deepEqual(ga.rec.commands, [DEEP_LINK_TO_SHOP], "不核对前台包名");
});

test("经命令守卫：查询会话状态失败时同样的驱动报错保留结果已知的 engine_error，不改归类，iOS 不缓存", async () => {
  const queryFailed = Object.assign(new Error("GetRemoteAccessSession timed out"), { name: "TimeoutError" });
  const ios = createXcuitestAdapter();
  const g = guarded(ios, { execute: [IOS_DRIVER_ERROR(), undefined] }, queryFailed);
  // 守卫的结果已知失败：消息带一行原因（驱动报错的名字与原文），没有「查到会话仍在运行」这项事实，也不是结果未知
  await assert.rejects(ios.deepLink(g.driver, "myapp://a", "com.example.app"), (e) => {
    assert.deepEqual(classified(e), { type: "Error",
      name: "unknown error", message: IOS_DRIVER_TEXT,
      fields: {}, classification: { errorType: "engine_error", message: `设备命令执行失败：unknown error: ${IOS_DRIVER_TEXT}` },
    });
    return true;
  });
  await ios.deepLink(g.driver, "myapp://b", "com.example.app");
  assert.deepEqual(g.rec.commands, [deepLinkIos("myapp://a"), deepLinkIos("myapp://b")], "没有缓存能力否定，下一次照常发命令");

  const android = createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL });
  const ga = guarded(android, { execute: [ANDROID_DRIVER_ERROR()] }, queryFailed);
  await assert.rejects(android.deepLink(ga.driver, "myshop://x", "com.example.shop"), (e) => {
    assert.deepEqual(classified(e), { type: "Error",
      name: "unknown error", message: ANDROID_DRIVER_TEXT,
      fields: {}, classification: { errorType: "engine_error", message: `设备命令执行失败：unknown error: ${ANDROID_DRIVER_TEXT}` },
    });
    return true;
  });
});

test("经命令守卫：会话已不在运行时同样的驱动报错归 session_lost，iOS 不缓存", async () => {
  const ios = createXcuitestAdapter();
  const g = guarded(ios, { execute: [IOS_DRIVER_ERROR()] }, "COMPLETED");
  await assert.rejects(ios.deepLink(g.driver, "myapp://a", "com.example.app"), (e) => {
    assert.deepEqual(classified(e), { type: "Error", name: "unknown error", message: IOS_DRIVER_TEXT, fields: {}, classification: { errorType: "session_lost", message: SESSION_LOST_TEXT } });
    return true;
  });
  const rec = recorder();
  await ios.deepLink(rec.driver, "myapp://a", "com.example.app");
  assert.deepEqual(rec.commands, [deepLinkIos("myapp://a")], "没有缓存能力否定");

  const android = createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL });
  const ga = guarded(android, { execute: [ANDROID_DRIVER_ERROR()] }, "COMPLETED");
  await assert.rejects(android.deepLink(ga.driver, "myshop://x", "com.example.shop"), (e) => {
    assert.deepEqual(classified(e), { type: "Error",
      name: "unknown error", message: ANDROID_DRIVER_TEXT, fields: {}, classification: { errorType: "session_lost", message: SESSION_LOST_TEXT },
    });
    return true;
  });
});

// ---- 只读命令与探测用的导出 ----

test("只读 mobile 命令名集合：iOS 为屏幕信息与前台应用查询，Android 没有", () => {
  assert.deepEqual([...IOS_READ_ONLY].sort(), ["mobile: activeAppInfo", "mobile: deviceScreenInfo"]);
  assert.deepEqual([...ANDROID_READ_ONLY], []);
  assert.equal(createXcuitestAdapter().readOnlyMobileCommands, IOS_READ_ONLY);
  assert.equal(createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL }).readOnlyMobileCommands, ANDROID_READ_ONLY);
});

test("deviceScreenInfo 与 activeAppInfo：只发集合里的命令，取不到有效值时为 null", async () => {
  const rec = recorder({ execute: [{ scale: 3, statusBarSize: { width: 390, height: 47 } }, { scale: 0 }, {}, { bundleId: "com.apple.mobilesafari", name: "" }, {}] });
  assert.deepEqual(await deviceScreenInfo(rec.driver), { scale: 3 });
  assert.deepEqual(await deviceScreenInfo(rec.driver), { scale: null });
  assert.deepEqual(await deviceScreenInfo(rec.driver), { scale: null });
  assert.deepEqual(await activeAppInfo(rec.driver), { bundleId: "com.apple.mobilesafari" });
  assert.deepEqual(await activeAppInfo(rec.driver), { bundleId: null });
  const screenInfo = { method: "execute", args: ["mobile: deviceScreenInfo"] };
  const appInfo = { method: "execute", args: ["mobile: activeAppInfo"] };
  assert.deepEqual(rec.commands, [screenInfo, screenInfo, screenInfo, appInfo, appInfo]);
});

// ---- 控件摘要 ----

test("Android 控件摘要：类型取 class、id 取 resource-id、文本取 text、无障碍标识取 content-desc，实体已解码", () => {
  const xml = fs.readFileSync(path.join(FIXTURES, "android-page-source.xml"), "utf-8");
  assert.deepEqual(extractAndroidControls(xml), {
    items: [
      { type: "android.widget.TextView", id: "com.example.shop:id/title", text: "购物车 & 结算", a11y_id: null },
      { type: "android.widget.TextView", id: null, text: "满 100 > 立减", a11y_id: null },
      { type: "android.widget.Button", id: "com.example.shop:id/checkout", text: "去结算", a11y_id: "checkout button" },
      { type: "android.widget.ImageView", id: null, text: null, a11y_id: "商品图片 \"A\" 一二" },
    ],
    total: 4,
    truncated: false,
  });
});

// fixtures/ios-page-source.xml 的全文。它保持真机控件树的根节点形态（XML 声明之后是 AppiumAUT，其下第一个节点是
// XCUIElementTypeApplication），下面讲根节点的用例与之整份相比
const IOS_PAGE_SOURCE = `<?xml version="1.0" encoding="UTF-8"?>
<AppiumAUT>
  <XCUIElementTypeApplication type="XCUIElementTypeApplication" name="示例商店" label="示例商店" enabled="true" visible="true" accessible="false" x="0" y="0" width="390" height="844" index="0">
    <XCUIElementTypeWindow type="XCUIElementTypeWindow" enabled="true" visible="true" accessible="false" x="0" y="0" width="390" height="844" index="0">
      <XCUIElementTypeOther type="XCUIElementTypeOther" enabled="true" visible="true" accessible="false" x="0" y="0" width="390" height="844" index="0">
        <XCUIElementTypeButton type="XCUIElementTypeButton" name="login_button" label="登录" enabled="true" visible="true" accessible="true" x="20" y="700" width="350" height="44" index="0"/>
        <XCUIElementTypeTextField type="XCUIElementTypeTextField" name="email_field" label="" value="a@b.com" enabled="true" visible="true" accessible="true" x="20" y="300" width="350" height="44" index="1"/>
        <XCUIElementTypeStaticText type="XCUIElementTypeStaticText" value="欢迎 &lt;新用户&gt; &apos;回来&apos;" enabled="true" visible="true" accessible="true" x="20" y="200" width="350" height="20" index="2"/>
        <XCUIElementTypeCell type="XCUIElementTypeCell" name="offscreen_cell" label="屏幕外" enabled="true" visible="false" accessible="true" x="0" y="2000" width="390" height="44" index="3"/>
      </XCUIElementTypeOther>
    </XCUIElementTypeWindow>
  </XCUIElementTypeApplication>
</AppiumAUT>
`;

// fixtures/ios-page-source.xml 的控件摘要（两条用例共用）
const IOS_PAGE_SOURCE_CONTROLS = {
  items: [
    { type: "XCUIElementTypeApplication", id: null, text: "示例商店", a11y_id: "示例商店" },
    { type: "XCUIElementTypeButton", id: null, text: "登录", a11y_id: "login_button" },
    { type: "XCUIElementTypeTextField", id: null, text: "a@b.com", a11y_id: "email_field" },
    { type: "XCUIElementTypeStaticText", id: null, text: "欢迎 <新用户> '回来'", a11y_id: null },
  ],
  total: 4,
  truncated: false,
};

test("iOS 控件摘要：类型取 type、文本取 label 其次 value、无障碍标识取 name，没有 id 属性", () => {
  const xml = fs.readFileSync(path.join(FIXTURES, "ios-page-source.xml"), "utf-8");
  assert.deepEqual(extractIosControls(xml), IOS_PAGE_SOURCE_CONTROLS);
});

test("iOS 控件树的根为 AppiumAUT（真机形态）：根不计为控件，第一个控件是 XCUIElementTypeApplication，窗口长边取它的宽与高", () => {
  const xml = fs.readFileSync(path.join(FIXTURES, "ios-page-source.xml"), "utf-8");
  assert.equal(xml, IOS_PAGE_SOURCE, "样例保持真机控件树的根节点形态");
  // 摘要整份比对：第一个控件是 XCUIElementTypeApplication，AppiumAUT 不在其中
  assert.deepEqual(extractIosControls(xml), IOS_PAGE_SOURCE_CONTROLS);
  assert.equal(applicationLongEdge(xml), 844);
  // 只改 XCUIElementTypeApplication 的尺寸（横屏、宽大于高），子节点 XCUIElementTypeWindow 仍为 390 × 844：长边取自前者，且计入宽。
  const resized = xml.replace(/(<XCUIElementTypeApplication\b[^>]*?) width="390" height="844"/, '$1 width="874" height="402"');
  assert.notEqual(resized, xml);
  assert.equal(applicationLongEdge(resized), 874);
});

test("控件摘要按上限截断，total 是截断前的总数", () => {
  const n = CONTROLS_MAX_ITEMS + 50;
  const buttons = Array.from({ length: n }, (_, i) => `<android.widget.Button class="android.widget.Button" text="b${i}" />`).join("");
  const got = extractAndroidControls(`<hierarchy>${buttons}</hierarchy>`);
  // 上限是 200 条：留下前 200 个按钮（b0 到 b199），total 是截断前的 250
  assert.deepEqual(got, {
    items: Array.from({ length: 200 }, (_, i) => ({ type: "android.widget.Button", id: null, text: `b${i}`, a11y_id: null })),
    total: 250,
    truncated: true,
  });
  const emptyIos = `<AppiumAUT><XCUIElementTypeApplication type="XCUIElementTypeApplication" visible="true"/></AppiumAUT>`;
  assert.deepEqual(extractIosControls(emptyIos), { items: [], total: 0, truncated: false }, "采集成功但没有可识别的控件");
});

test("控件树不是 XML 时抽取抛出（由接缝记为采集出错）", () => {
  assert.deepStrictEqual(thrown(() => extractAndroidControls("Internal Server Error")), plainError("设备返回的控件树不是可识别的 XML"));
  assert.deepStrictEqual(thrown(() => extractIosControls("")), plainError("设备返回的控件树不是可识别的 XML"));
  assert.deepEqual(createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL }).extractControls("<hierarchy/>"),
    { items: [], total: 0, truncated: false });
});

// ---- 选择适配器 ----

test("按会话回报的 automationName 选适配器：不分大小写，每次选出新实例，没有对应的为 null", () => {
  const registry = adapterRegistry([uiautomator2Entry({ foregroundPoll: FOREGROUND_POLL }), xcuitestEntry]);
  const a = registry.select("UiAutomator2");
  assert.equal(a?.automationName, "UiAutomator2");
  assert.equal(a?.device, "android");
  assert.equal(registry.select("uiautomator2")?.automationName, "UiAutomator2");
  const i1 = registry.select("XCUITest");
  const i2 = registry.select("xcuitest");
  assert.equal(i1?.device, "ios");
  assert.notEqual(i1, i2, "能力否定的缓存只属于一个会话");
  assert.equal(registry.select("Espresso"), null);
  assert.equal(registry.select(""), null);
  assert.deepStrictEqual(thrown(() => adapterRegistry([xcuitestEntry, xcuitestEntry])), plainError("适配器清单里驱动名 XCUITest 重复"));
});

// ---- 界面实现 ----

// 只有 PNG 签名与 IHDR 块的截图：宽 1080、高 2400（尺寸只从 IHDR 读）
const PNG_1080x2400 = Buffer.from("89504e470d0a1a0a0000000d49484452000004380000096008060000000000000000", "hex").toString("base64");

function iface(adapter: DeviceAdapter, opts: {
  scale?: number; inputContext?: InputContext | null; responses?: Record<string, unknown[]>; log?: (line: string) => void;
} = {}) {
  const rec = recorder({ takeScreenshot: Array(10).fill(PNG_1080x2400), ...opts.responses });
  const ui = createAppiumInterface({
    driver: rec.driver, adapter, session: { withWebContext: (_d, fn) => rec.ctx(1, null).withWebContext(fn) },
    device: adapter.device, scale: opts.scale ?? 1, inputContext: opts.inputContext ?? null, log: opts.log ?? (() => {}),
  });
  return { rec, ui };
}

function action(ui: AppiumInterface, name: string): DeviceAction {
  const found = ui.actionSpace().find((a) => a.name === name);
  assert.ok(found, `动作集里没有 ${name}`);
  return found;
}

test("动作集：不注册 Swipe；Android 注册返回与主屏，iOS 只注册主屏", () => {
  const android = iface(createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL })).ui.actionSpace().map((a) => a.name);
  const ios = iface(createXcuitestAdapter(), { scale: 3, inputContext: "native" }).ui.actionSpace().map((a) => a.name);
  // 动作名整份比对：没有 Swipe、DoubleClick、DragAndDrop、Pinch、Hover、RightClick，iOS 没有返回键
  assert.deepEqual(android, [
    "Tap", "LongPress", "Input", "ClearInput", "KeyboardPress", "CursorMove", "Scroll", "AndroidBackButton", "AndroidHomeButton", "DismissKeyboard",
  ]);
  assert.deepEqual(ios, ["Tap", "LongPress", "Input", "ClearInput", "KeyboardPress", "CursorMove", "Scroll", "IOSHomeButton", "DismissKeyboard"]);
});

test("截图在原生上下文取一次；尺寸取最近一张截图的像素尺寸，不另截图", async () => {
  const { rec, ui } = iface(createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL }));
  assert.deepEqual(await ui.size(), { width: 1080, height: 2400 });
  assert.equal(await ui.screenshotBase64(), `data:image/png;base64,${PNG_1080x2400}`);
  assert.deepEqual(await ui.size(), { width: 1080, height: 2400 });
  assert.deepEqual(rec.commands, [{ method: "takeScreenshot", args: [] }, { method: "takeScreenshot", args: [] }]);
});

test("Input 动作：先点目标、按替换语义清空，再输入", async () => {
  const { rec, ui } = iface(createXcuitestAdapter(), { scale: 2, inputContext: "native" });
  await action(ui, "Input").call({ value: "abc", locate: { center: [200, 400], description: "邮箱" } }, {} as never);
  assert.deepEqual(rec.commands, [
    { method: "execute", args: ["mobile: tap", { x: 100, y: 200 }] },
    { method: "getActiveElement", args: [] },
    { method: "elementSendKeys", args: ["active-1", "\b".repeat(40)] },
    { method: "getActiveElement", args: [] },
    { method: "elementSendKeys", args: ["active-1", "abc"] },
  ]);
  const typeOnly = iface(createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL }));
  await action(typeOnly.ui, "Input").call({ value: "x", mode: "typeOnly", locate: { center: [10, 20], description: "框" } }, {} as never);
  assert.deepEqual(typeOnly.rec.commands, [
    { method: "execute", args: ["mobile: clickGesture", { x: 10, y: 20 }] },
    { method: "execute", args: ["mobile: type", { text: "x" }] },
  ]);
});

// 两平台的收起键盘路线各一条（ADR 0052 决策 4）：hide 是期望记录到的命令序列，hideKey 是给假 driver 注入报错时的键（落在最后一条有副作用的命令上）。
// iOS 的假 driver 缺省回一棵键盘里有 done 键的控件树（取命令契约快照里键盘路线那条用例的）与一个元素句柄。
const IOS_KEYBOARD_DONE_TREE = loadFixture("xcuitest").cases.find((c) => c.call === "hideKeyboard")!.responses!.getPageSource[0] as string;
const IOS_KEY_REF = { [W3C_ELEMENT_KEY]: "key-1" };
const IOS_HIDE_KEYBOARD = [
  { method: "getPageSource", args: [] },
  { method: "findElements", args: ["-ios class chain", KEYBOARD_DISMISS_KEY_QUERY] },
  { method: "elementClick", args: ["key-1"] },
];
const KEYBOARD_INTERFACES: Array<{
  label: string; make: (opts?: Parameters<typeof iface>[1]) => ReturnType<typeof iface>; hide: Array<{ method: string; args: unknown[] }>; hideKey: string;
}> = [
  { label: "Android", make: (opts = {}) => iface(createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL }), opts),
    hide: [{ method: "hideKeyboard", args: [] }], hideKey: "hideKeyboard" },
  { label: "iOS", make: (opts = {}) => iface(createXcuitestAdapter(), {
      scale: 2, inputContext: "native", ...opts,
      responses: { getPageSource: Array(10).fill(IOS_KEYBOARD_DONE_TREE), findElements: Array(10).fill([IOS_KEY_REF]), ...opts.responses },
    }),
    hide: IOS_HIDE_KEYBOARD, hideKey: "elementClick" },
];
const KEYBOARD_SHOWN = { method: "isKeyboardShown", args: [] };  // 收起之后核一次键盘是否仍显示（ADR 0052 决策 7）

test("Input 动作：autoDismissKeyboard 为 true 时在输入完成后收起键盘一次；为 false 或没有给时不收", async () => {
  // typed 是没有给 autoDismissKeyboard 时两个平台各自发出的整份命令序列（点击、按替换语义清空、输入）：Android 清空是 40 次删除键，
  // iOS 是一次写入 40 个退格；iOS 坐标按比例 2 换算
  const androidDelete = { method: "execute", args: ["mobile: pressKey", { keycode: 67 }] };
  const iosTyped = (text: string) => [{ method: "getActiveElement", args: [] }, { method: "elementSendKeys", args: ["active-1", text] }];
  const params: Array<{ param: Record<string, unknown>; typed: Record<string, Array<{ method: string; args: unknown[] }>> }> = [
    {
      param: { value: "abc", locate: { center: [200, 400], description: "邮箱" } },
      typed: {
        Android: [
          { method: "execute", args: ["mobile: clickGesture", { x: 200, y: 400 }] }, ...Array(40).fill(androidDelete),
          { method: "execute", args: ["mobile: type", { text: "abc" }] },
        ],
        iOS: [{ method: "execute", args: ["mobile: tap", { x: 100, y: 200 }] }, ...iosTyped("\b".repeat(40)), ...iosTyped("abc")],
      },
    },
    {
      param: { value: "x", mode: "typeOnly", locate: { center: [10, 20], description: "框" } },
      typed: {
        Android: [{ method: "execute", args: ["mobile: clickGesture", { x: 10, y: 20 }] }, { method: "execute", args: ["mobile: type", { text: "x" }] }],
        iOS: [{ method: "execute", args: ["mobile: tap", { x: 5, y: 10 }] }, ...iosTyped("x")],
      },
    },
    {
      param: { value: "无目标" },
      typed: { Android: [{ method: "execute", args: ["mobile: type", { text: "无目标" }] }], iOS: iosTyped("无目标") },
    },
  ];
  for (const { label, make, hide } of KEYBOARD_INTERFACES) {
    for (const { param, typed } of params) {
      // 每次执行的两条出口：发出的整份命令与日志出口收到的行（收起命令都成功，三种给法都不记日志）
      const run = async (extra: Record<string, unknown>) => {
        const lines: string[] = [];
        const { rec, ui } = make({ log: (line) => lines.push(line) });
        await action(ui, "Input").call({ ...param, ...extra }, {} as never);
        return { commands: rec.commands, lines };
      };
      const name = `${label} ${JSON.stringify(param)}`;
      assert.deepEqual(await run({}), { commands: typed[label], lines: [] }, `${name}：没有给时不发收键盘命令`);
      assert.deepEqual(await run({ autoDismissKeyboard: false }), { commands: typed[label], lines: [] },
        `${name}：false 与没有给相同，不发收键盘命令`);
      assert.deepEqual(await run({ autoDismissKeyboard: true }), { commands: [...typed[label], ...hide, KEYBOARD_SHOWN], lines: [] },
        `${name}：先完成点击、清空与输入，最后走一次收键盘路线`);
    }
  }
});

test("Input 动作：autoDismissKeyboard 为 true 是用例的要求——收起命令报错但键盘已不在只记一行日志、动作照常完成；键盘仍在则以同一原因失败，不重试", async () => {
  for (const { label, make, hide, hideKey } of KEYBOARD_INTERFACES) {
    // 没有目标、值为 abc 时输入发出的命令（不点击、不清空），随后是收起路线与一次核对
    const typed = label === "iOS"
      ? [{ method: "getActiveElement", args: [] }, { method: "elementSendKeys", args: ["active-1", "abc"] }]
      : [{ method: "execute", args: ["mobile: type", { text: "abc" }] }];
    const lines: string[] = [];
    const driverError = Object.assign(new Error("The software keyboard cannot be hidden\n    at hideKeyboard"), { name: "unknown error" });
    const { rec, ui } = make({ responses: { [hideKey]: [driverError] }, log: (line) => lines.push(line) });
    await action(ui, "Input").call({ value: "abc", autoDismissKeyboard: true }, {} as never);
    assert.deepEqual(rec.commands, [...typed, ...hide, KEYBOARD_SHOWN], `${label}：收起命令只发一次，不重试`);
    // 日志恰一行：驱动报错的名字与首行，报错里的换行之后不进日志
    assert.deepEqual(lines, ["worker: 输入后收起键盘的收起命令报错：unknown error: The software keyboard cannot be hidden"], label);
    // 键盘仍在：与「收起键盘」动作同一原因，输入已完成（命令序列到收起为止都发出了），只核一次、不再收起；收起命令成功，不记日志
    const staysLines: string[] = [];
    const stays = make({ responses: { isKeyboardShown: [true] }, log: (line) => staysLines.push(line) });
    await assert.rejects(action(stays.ui, "Input").call({ value: "abc", autoDismissKeyboard: true }, {} as never), (e) => {
      assert.deepEqual(classified(e),
        { type: "Error", name: "Error", message: label === "iOS" ? IOS_KEYBOARD_STAYS_TEXT : ANDROID_KEYBOARD_STAYS_TEXT, fields: {}, classification: null }, label);
      return true;
    });
    assert.deepEqual(stays.rec.commands, [...typed, ...hide, KEYBOARD_SHOWN], label);
    assert.deepEqual(staysLines, [], label);
  }
});

test("Input 动作：autoDismissKeyboard 的参数说明换成「用例要求输入后收起键盘时才给」并按平台写明行为与失败后果，其余参数与说明原样", async () => {
  // 参数名与说明整份比对：autoDismissKeyboard 以外的说明是 Midscene 1.15.1 原样的文字（SDK 锁定精确版本，升级时随之核对）；
  // autoDismissKeyboard 的说明不再是 SDK 原来的「Do not set it unless the user asks」，只有 iOS 的那句提到 Done
  const when = "Set it to true only when the test step asks to dismiss, hide or collapse the keyboard right after typing; leave it unset "
    + "when the step does not mention the keyboard. ";
  const autoDismiss: Record<string, string> = {
    Android: `${when}On Android the system hides the keyboard; if it is still shown afterwards the action fails with the reason.`,
    iOS: `${when}On iOS this taps the keyboard's Done key or the Done button in the toolbar above the keyboard; if the device offers no such `
      + "control, or the keyboard is still shown afterwards, the action fails with the reason. It never presses Return and never taps a blank area.",
  };
  for (const { label, make } of KEYBOARD_INTERFACES) {
    const input = action(make().ui, "Input");
    const shape = (input.paramSchema as unknown as { shape: Record<string, { description?: string }> }).shape;
    assert.deepEqual(Object.fromEntries(Object.entries(shape).map(([key, param]) => [key, param.description])), {
      value: "The text to input. Provide the final content for replace mode, only the inserted characters for typeOnly mode, or an empty string "
        + "when using clear mode to remove existing text.",
      locate: "the position of the placeholder or text content in the target input field. If there is no content, locate the center of the input field.",
      mode: 'Input mode: "replace" (default) - clear the field and input the value; "typeOnly" - type the value directly without clearing the field '
        + 'first, and should be set explicitly for incremental edits after moving the cursor; "clear" - clear the field without inputting new text.',
      autoDismissKeyboard: autoDismiss[label],
      keyboardTypeDelay: "Delay in milliseconds between keystrokes when typing. Passed through from device/user configuration. Do not set it unless "
        + "the user asks you to do so.",
      inputStrategy: 'Text input strategy: "legacy" (default) preserves the current platform behavior; "sequential" enters one Unicode code point at a '
        + 'time; "bulk" sends the complete text through one platform input operation when supported and requires keyboardTypeDelay to be omitted or '
        + "set to 0. Do not set it unless the user asks you to do so.",
    }, label);
  }
});

test("「收起键盘」动作：命令之后核一次键盘是否仍显示——仍显示即抛出产品语言的原因让这一步快速失败；已收起则无事；核不出来按未知不抛", async () => {
  for (const { label, make, hide, hideKey } of KEYBOARD_INTERFACES) {
    const dismiss = (ui: AppiumInterface) => action(ui, DISMISS_KEYBOARD_ACTION).call(undefined as never, {} as never);
    // 每种情形各取三条出口：动作完成或抛出的整份、发出的整份命令、日志出口收到的行
    const withLog = (responses: Record<string, unknown[]>) => {
      const lines: string[] = [];
      return { ...make({ responses, log: (line) => lines.push(line) }), lines };
    };
    // 已收起：走一次收起路线（Android 一条 hideKeyboard，iOS 读控件树、查询、点击），再核一次键盘
    const ok = withLog({});
    await dismiss(ok.ui);
    assert.deepEqual(ok.rec.commands, [...hide, KEYBOARD_SHOWN], label);
    assert.deepEqual(ok.lines, [], label);
    const staysText = label === "iOS" ? IOS_KEYBOARD_STAYS_TEXT : ANDROID_KEYBOARD_STAYS_TEXT;
    // 收起路线走完但键盘仍在：原因说「点了没收起」（Android 说系统命令没收起）；只核一次，抛出之前不再收起（快速失败、不重试）
    const stays = withLog({ isKeyboardShown: [true] });
    await assert.rejects(dismiss(stays.ui), (e) => {
      assert.deepEqual(classified(e), { type: "Error", name: "Error", message: staysText, fields: {}, classification: null }, label);
      return true;
    });
    assert.deepEqual(stays.rec.commands, [...hide, KEYBOARD_SHOWN], label);
    assert.deepEqual(stays.lines, [], label);
    // 路线里最后一条命令报错且键盘仍在：同一句原因，另有一行日志；报错的那条命令发出一次，之后核一次键盘
    const failed = withLog({ [hideKey]: [new Error("Element is not hittable")], isKeyboardShown: [true] });
    await assert.rejects(dismiss(failed.ui), (e) => {
      assert.deepEqual(classified(e), { type: "Error", name: "Error", message: staysText, fields: {}, classification: null }, label);
      return true;
    });
    assert.deepEqual(failed.rec.commands, [...hide, KEYBOARD_SHOWN], label);
    assert.deepEqual(failed.lines, ["worker: 「收起键盘」动作的收起命令报错：Error: Element is not hittable"], label);
    if (label === "iOS") {
      // 控件树里没有收起控件（示例应用的真树）：原因说「没有这样的控件」并指出用例可以怎么改（按 Return、点空白处），不查询、不点击；
      // 原语的报错照常记一行日志
      const noControl = withLog({ getPageSource: [fs.readFileSync(path.join(FIXTURES, "ios18-sample-app-keyboard.xml"), "utf-8")], isKeyboardShown: [true] });
      await assert.rejects(dismiss(noControl.ui), (e) => {
        assert.deepEqual(classified(e), { type: "Error", name: "Error", message: IOS_NO_DISMISS_CONTROL_TEXT, fields: {}, classification: null });
        return true;
      });
      assert.deepEqual(noControl.rec.commands, [{ method: "getPageSource", args: [] }, KEYBOARD_SHOWN]);
      assert.deepEqual(noControl.lines,
        ["worker: 「收起键盘」动作的收起命令报错：Error: 键盘上没有 Done / 完成这类收起键，键盘上方也没有带 Done 的工具栏"]);
      // Android 没有「没有这样的控件」的分写：两种原因同一句，不提 Done
      assert.equal(keyboardNotDismissedMessage("android", "no_control"), ANDROID_KEYBOARD_STAYS_TEXT);
    }
    // 核不出来：命令成功则不抛；核键盘的命令只发一次、不核第二次，也不记日志
    const unknown = withLog({ isKeyboardShown: [new Error("boom")] });
    await dismiss(unknown.ui);
    assert.deepEqual(unknown.rec.commands, [...hide, KEYBOARD_SHOWN], label);
    assert.deepEqual(unknown.lines, [], label);
  }
});

test("经命令守卫：收起键盘遇到服务端报错、会话仍在运行时窗口没有判定、键盘已不在则动作照常完成；会话丢失由守卫记在窗口上，核键盘的只读命令也被拒、动作随之失败", async () => {
  const lostWindow = { failure: { errorType: "session_lost", message: SESSION_LOST_TEXT }, resultUnknown: false };
  for (const [status, expected] of [["RUNNING", null], ["COMPLETED", lostWindow]] as const) {
    const adapter = createXcuitestAdapter();
    const rec = recorder({
      getPageSource: [IOS_KEYBOARD_DONE_TREE], findElements: [[IOS_KEY_REF]],
      elementClick: [Object.assign(new Error("Element is not hittable"), { name: "unknown error" })],
    });
    const guard = createCommandGuard({ exec: rec.driver, adapter, sessionStatus: async () => status });
    guard.openWindow(new AbortController());
    const lines: string[] = [];
    const ui = createAppiumInterface({
      driver: guard.driver, adapter, session: { withWebContext: async (_d, fn) => fn() }, device: "ios", scale: 2,
      inputContext: "native", log: (line) => lines.push(line),
    });
    const run = action(ui, "Input").call({ value: "abc", autoDismissKeyboard: true }, {} as never);
    if (expected === null) await run;  // 点击报错但核到键盘已不在：动作照常完成
    else {
      // 会话丢失：核键盘被守卫拒绝、按未知处理，原语又失败，动作以「点了没收起」失败；这一步的归类由守卫记在窗口上的会话丢失给出
      await assert.rejects(run, (e) => {
        assert.deepEqual(classified(e), { type: "Error", name: "Error", message: IOS_KEYBOARD_STAYS_TEXT, fields: {}, classification: null }, status);
        return true;
      });
    }
    assert.deepEqual(lines, ["worker: 输入后收起键盘的收起命令报错：unknown error: Element is not hittable"], status);
    // 执行实例收到的整份命令：输入（没有目标，不点击、不清空）与收起路线各一次；会话仍在运行时之后核一次键盘，会话丢失时核键盘的
    // 命令被守卫拒绝、没有发到执行实例
    const typedAndHide = [
      { method: "getActiveElement", args: [] }, { method: "elementSendKeys", args: ["active-1", "abc"] }, ...IOS_HIDE_KEYBOARD,
    ];
    assert.deepEqual(rec.commands, expected === null ? [...typedAndHide, KEYBOARD_SHOWN] : typedAndHide, status);
    assert.deepEqual(guard.closeWindow(), expected, status);
  }
});

test("设备 Agent 工厂把注入的日志出口交给界面实现", async () => {
  const lines: string[] = [];
  const rec = recorder({ hideKeyboard: [new Error("cannot hide")] });
  const agent = createDeviceAgentFactory({ log: (line) => lines.push(line) }).create({
    driver: rec.driver, adapter: createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL }),
    session: { withWebContext: async <T,>(_d: Browser, fn: () => Promise<T> | T) => fn() },
    device: "android", scale: 1, inputContext: null, opts: { replanningCycleLimit: 12 } as AgentOpt,
  });
  assert.ok(agent.interface instanceof AppiumInterface);
  await action(agent.interface, "Input").call({ value: "x", autoDismissKeyboard: true }, {} as never);
  assert.deepEqual(lines, ["worker: 输入后收起键盘的收起命令报错：Error: cannot hide"]);
  // 工厂构造的界面实现发出的整份命令：输入、收起一次（报错）、核一次键盘
  assert.deepEqual(rec.commands, [
    { method: "execute", args: ["mobile: type", { text: "x" }] }, { method: "hideKeyboard", args: [] }, KEYBOARD_SHOWN,
  ]);
});

test("LongPress 动作没有给时长时取缺省值", async () => {
  const { rec, ui } = iface(createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL }));
  await action(ui, "LongPress").call({ locate: { center: [10, 20], description: "x" } }, {} as never);
  // 缺省时长 800 毫秒
  assert.deepEqual(rec.commands, [
    { method: "execute", args: ["mobile: longClickGesture", { x: 10, y: 20, duration: 800 }] },
  ]);
});

test("Scroll 动作：单次滚动按方向与距离；滚到边缘连发若干次最大幅度的滚动", async () => {
  const android = iface(createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL }));
  await android.ui.screenshotBase64();
  await action(android.ui, "Scroll").call({ direction: "down", scrollType: "singleAction", distance: 720 }, {} as never);
  await action(android.ui, "Scroll").call({ scrollType: "scrollToTop" }, {} as never);
  // 截图 1080 × 2400：滚动区域是屏幕中部的 1080 × 1440（自 480 起），720 像素是它高度的一半；滚到顶连发 5 次最大幅度的向上滚动
  const area = { left: 0, top: 480, width: 1080, height: 1440 };
  assert.deepEqual(android.rec.commands, [
    { method: "takeScreenshot", args: [] },
    { method: "execute", args: ["mobile: scrollGesture", { ...area, direction: "down", percent: 0.5 }] },
    ...Array(5).fill({ method: "execute", args: ["mobile: scrollGesture", { ...area, direction: "up", percent: 1 }] }),
  ]);

  const ios = iface(createXcuitestAdapter(), { scale: 3, inputContext: "native" });
  await ios.ui.screenshotBase64();
  await action(ios.ui, "Scroll").call({ scrollType: "scrollToRight" }, {} as never);
  assert.deepEqual(ios.rec.commands, [
    { method: "takeScreenshot", args: [] },
    ...Array(5).fill({ method: "execute", args: ["mobile: swipe", { direction: "left" }] }),
  ]);
});

test("系统动作经适配器下发：Android 返回键 4、主屏键 3，iOS 主屏经 pressButton", async () => {
  const android = iface(createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL }));
  await action(android.ui, "AndroidBackButton").call({}, {} as never);
  await action(android.ui, "AndroidHomeButton").call({}, {} as never);
  assert.deepEqual(android.rec.commands, [
    { method: "execute", args: ["mobile: pressKey", { keycode: 4 }] },
    { method: "execute", args: ["mobile: pressKey", { keycode: 3 }] },
  ]);
  const ios = iface(createXcuitestAdapter(), { scale: 3, inputContext: "native" });
  await action(ios.ui, "IOSHomeButton").call({}, {} as never);
  assert.deepEqual(ios.rec.commands, [{ method: "execute", args: ["mobile: pressButton", { name: "home" }] }]);
});

test("界面实现的描述不含系统版本与机型", () => {
  assert.equal(iface(createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL })).ui.describe(), "Android 设备（UiAutomator2）");
  assert.equal(iface(createXcuitestAdapter(), { scale: 3, inputContext: "web" }).ui.describe(), "iOS 设备（XCUITest）");
});

test("构造前提：平台与驱动一致、比例为正数、iOS 带输入上下文", () => {
  const base = {
    driver: recorder().driver, session: { withWebContext: async <T,>(_d: Browser, fn: () => Promise<T> | T) => fn() }, log: () => {},
  };
  assert.deepStrictEqual(thrown(() => createAppiumInterface({ ...base, adapter: createXcuitestAdapter(), device: "android", scale: 1, inputContext: null })),
    plainError("设备回报的自动化驱动 XCUITest 与测试目标的平台 Android 不符"));
  assert.deepStrictEqual(thrown(() => createAppiumInterface({ ...base, adapter: createXcuitestAdapter(), device: "ios", scale: 0, inputContext: "web" })),
    plainError("坐标比例 0 不是正数，无法换算手势坐标"));
  const noInputContext = plainError("iOS 设备的界面实现需要能力探测给出的输入上下文");
  assert.deepStrictEqual(thrown(() => createAppiumInterface({ ...base, adapter: createXcuitestAdapter(), device: "ios", scale: 3, inputContext: null })),
    noInputContext);
  // 调用方漏传输入上下文（装配没跟上构造参数）时同样在构造期失败，而不是到第一次输入才失败
  assert.deepStrictEqual(thrown(() => createAppiumInterface({
    ...base, adapter: createXcuitestAdapter(), device: "ios", scale: 3, inputContext: undefined as unknown as InputContext,
  })), noInputContext);
  assert.ok(createAppiumInterface({
    ...base, adapter: createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL }), device: "android", scale: 1, inputContext: null,
  }) instanceof AppiumInterface);
});

test("设备 Agent 的构造项必须带有限的重规划上限", () => {
  const args = {
    driver: recorder().driver, adapter: createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL }),
    session: { withWebContext: async <T,>(_d: Browser, fn: () => Promise<T> | T) => fn() },
    device: "android" as const, scale: 1, inputContext: null,
  };
  const factory = createDeviceAgentFactory({ log: () => {} });
  for (const opts of [{}, { replanningCycleLimit: 0 }, { replanningCycleLimit: Infinity }, { replanningCycleLimit: 2.5 }] as AgentOpt[]) {
    assert.deepStrictEqual(thrown(() => factory.create({ ...args, opts })),
      plainError(`设备 Agent 的构造项缺少有限的重规划上限（replanningCycleLimit 为 ${String(opts.replanningCycleLimit)}）`),
      JSON.stringify(opts));
  }
});

test("设备 Agent 可以构造，动作集来自界面实现", async () => {
  const agent = createDeviceAgentFactory({ log: () => {} }).create({
    driver: recorder().driver, adapter: createUiAutomator2Adapter({ foregroundPoll: FOREGROUND_POLL }),
    session: { withWebContext: async <T,>(_d: Browser, fn: () => Promise<T> | T) => fn() },
    device: "android", scale: 1, inputContext: null, opts: { replanningCycleLimit: 12 } as AgentOpt,
  });
  assert.ok(agent);
  // 界面实现的动作集之后是 Midscene 自己补上的 Sleep；没有 Swipe
  assert.deepEqual((await agent.getActionSpace()).map((a) => a.name), [
    "Tap", "LongPress", "Input", "ClearInput", "KeyboardPress", "CursorMove", "Scroll", "AndroidBackButton", "AndroidHomeButton", "DismissKeyboard",
    "Sleep",
  ]);
});
