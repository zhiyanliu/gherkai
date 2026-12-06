// 界面实现的动作集（ADR 0052 决策 3、7）：两平台都注册「收起键盘」动作，调适配器的收起键盘原语（Android 一条驱动命令，iOS 读控件树、
// 经类链查询取句柄后点击元素）；动作之后核键盘是否仍在。另有接缝模块控件树解析的用例。运行：node --import tsx --test。
import { test } from "node:test";
import assert from "node:assert/strict";
import { AppiumInterface, DISMISS_KEYBOARD_ACTION, parseXmlTree, scanXmlElements, type XmlNode } from "./interface.mjs";
import { createUiAutomator2Adapter } from "./adapters/uiautomator2.mjs";
import { KEYBOARD_DISMISS_KEY_QUERY, createXcuitestAdapter } from "./adapters/xcuitest.mjs";
import { readClassification } from "../worker/surface.mjs";

// 键盘里有 done 键的控件树（iOS 假驱动的 getPageSource 应答）
const KEYBOARD_DONE_TREE =
  '<AppiumAUT><XCUIElementTypeApplication type="XCUIElementTypeApplication" x="0" y="0" width="375" height="812" visible="true">' +
  '<XCUIElementTypeKeyboard type="XCUIElementTypeKeyboard" x="0" y="521" width="375" height="233" visible="true">' +
  '<XCUIElementTypeButton type="XCUIElementTypeButton" name="Return" label="done" x="281" y="690" width="94" height="46" visible="true" enabled="true"/>' +
  "</XCUIElementTypeKeyboard></XCUIElementTypeApplication></AppiumAUT>";

/** 假驱动记下的一次调用：命令名与收到的全部实参，以冒号相接（字符串原样，其余写成 JSON）。 */
const callOf = (name: string, args: unknown[]): string =>
  [name, ...args.map((a) => typeof a === "string" ? a : JSON.stringify(a))].join(":");

/** 只记录调用的假驱动：收起键盘路线里最后一条有副作用的命令（Android 的 hideKeyboard、iOS 的 elementClick）可按需抛出。 */
function fakeDriver(opts: { hideFails?: boolean; keyboardStays?: boolean } = {}) {
  const calls: string[] = [];
  const fail = () => { if (opts.hideFails) throw new Error("WebDriverError: cannot hide keyboard"); };
  return {
    calls,
    hideKeyboard: async (...args: unknown[]) => { calls.push(callOf("hideKeyboard", args)); fail(); },
    getPageSource: async (...args: unknown[]) => { calls.push(callOf("getPageSource", args)); return KEYBOARD_DONE_TREE; },
    findElements: async (...args: unknown[]) => {
      calls.push(callOf("findElements", args));
      return [{ "element-6066-11e4-a52e-4f735466cecf": "key-1" }];
    },
    getElementRect: async (...args: unknown[]) => { calls.push(callOf("getElementRect", args)); return { x: 0, y: 0, width: 0, height: 0 }; },
    elementClick: async (...args: unknown[]) => { calls.push(callOf("elementClick", args)); fail(); },
    execute: async (...args: unknown[]) => { calls.push(callOf("execute", args)); },
    isKeyboardShown: async (...args: unknown[]) => { calls.push(callOf("isKeyboardShown", args)); return opts.keyboardStays ?? false; },
    takeScreenshot: async (...args: unknown[]) => { calls.push(callOf("takeScreenshot", args)); return ""; },
  };
}

// 「收起键盘」动作与 Input 动作 autoDismissKeyboard 参数给模型的说明：两平台共用的前半句，平台各自的后半句写在下面的表里
const DISMISS_COMMON =
  "Dismiss (hide) the on-screen soft keyboard and stay on the current screen. Use it when the test step asks to dismiss, hide or " +
  "collapse the keyboard, or when the keyboard covers the element you need to interact with next. It does not press Back or Home and " +
  "never leaves the current screen.";
const AUTO_DISMISS_WHEN =
  "Set it to true only when the test step asks to dismiss, hide or collapse the keyboard right after typing; leave it unset " +
  "when the step does not mention the keyboard. ";
// 动作执行后键盘仍在时交给模型的原因，两平台共用的后半句
const REMOVE_STEP_ADVICE = "这一步无法按用例的写法完成；若下一步的目标没有被键盘遮住，去掉用例里的「收起键盘」即可";

function iface(adapter: any, driver: any, logs: string[]) {
  return new AppiumInterface({
    driver, adapter, scale: 1, inputContext: null,
    session: { withWebContext: async (_d: unknown, fn: (d: unknown) => Promise<unknown>) => fn(driver) } as any,
    log: (line) => { logs.push(line); },
  });
}

const PLATFORMS = [
  {
    label: "Android",
    adapter: createUiAutomator2Adapter({ foregroundPoll: { attempts: 1, intervalMs: 0 } }),
    hideCalls: ["hideKeyboard"],
    actionNames: [
      "Tap", "LongPress", "Input", "ClearInput", "KeyboardPress", "CursorMove", "Scroll", "AndroidBackButton", "AndroidHomeButton",
      "DismissKeyboard",
    ],
    // Android 走系统的收起命令，说明里不提 Done 这类控件
    dismissDescription: `${DISMISS_COMMON} On Android it asks the system to hide the keyboard.`,
    autoDismissDescription:
      `${AUTO_DISMISS_WHEN}On Android the system hides the keyboard; if it is still shown afterwards the action fails with the reason.`,
    notDismissed: `键盘仍然显示：系统的收起键盘命令没有收起这台设备上的键盘，${REMOVE_STEP_ADVICE}`,
  },
  {
    label: "iOS",
    adapter: createXcuitestAdapter(),
    // 类链查询的整句在 adapters/xcuitest.test.mts 里与字面量相比
    hideCalls: ["getPageSource", `findElements:-ios class chain:${KEYBOARD_DISMISS_KEY_QUERY}`, "elementClick:key-1"],
    actionNames: ["Tap", "LongPress", "Input", "ClearInput", "KeyboardPress", "CursorMove", "Scroll", "IOSHomeButton", "DismissKeyboard"],
    // iOS 只点收起控件、不按 Return
    dismissDescription: `${DISMISS_COMMON} On iOS it only taps a dedicated dismiss control (a Done key on the keyboard, or the Done button ` +
      "in the toolbar above it); it never presses Return and never taps a blank area. If the step asks to press Return or to tap " +
      "outside the field, use KeyboardPress or Tap instead.",
    autoDismissDescription: `${AUTO_DISMISS_WHEN}On iOS this taps the keyboard's Done key or the Done button in the toolbar above the ` +
      "keyboard; if the device offers no such control, or the keyboard is still shown afterwards, the action fails with the reason. " +
      "It never presses Return and never taps a blank area.",
    notDismissed: `键盘仍然显示：已点击键盘的收起控件（Done / 完成）但键盘没有收起（或点击没有成功），${REMOVE_STEP_ADVICE}`,
  },
] as const;

for (const { label, adapter, hideCalls, actionNames, dismissDescription, autoDismissDescription, notDismissed } of PLATFORMS) {
  test(`${label}：动作集含「收起键盘」动作，调用即走一次收起键盘路线并核键盘是否仍在，系统按键动作照常在`, async () => {
    const driver = fakeDriver();
    const logs: string[] = [];
    const actions = iface(adapter, driver, logs).actionSpace();
    // 动作集的整份名字列表；各动作的说明、参数与实现出自 SDK，这里只比本实现给出的部分
    assert.deepStrictEqual(actions.map((a) => a.name), actionNames);
    // 「收起键盘」动作整份：名字、按平台分写的说明与实现，没有参数（实现是函数，经下面的调用核它发出的命令）
    const dismiss = actions.find((a) => a.name === DISMISS_KEYBOARD_ACTION)!;
    const { call, ...declared } = dismiss;
    assert.deepStrictEqual(declared, { name: "DismissKeyboard", description: dismissDescription });
    assert.equal(typeof call, "function");
    const input = actions.find((a) => a.name === "Input")!;
    const autoDismiss = (input.paramSchema as { shape: Record<string, { description?: string }> }).shape.autoDismissKeyboard.description;
    assert.equal(autoDismiss, autoDismissDescription);
    await dismiss.call(undefined as never);
    assert.deepEqual(driver.calls, [...hideCalls, "isKeyboardShown"]);
    assert.deepEqual(logs, []);
  });

  test(`${label}：「收起键盘」动作：命令报错但键盘已不在时只记一行日志、不抛出；键盘仍在时抛出产品语言的原因`, async () => {
    const driver = fakeDriver({ hideFails: true });
    const logs: string[] = [];
    const dismiss = iface(adapter, driver, logs).actionSpace().find((a) => a.name === DISMISS_KEYBOARD_ACTION)!;
    await dismiss.call(undefined as never);
    assert.deepStrictEqual(logs, ["worker: 「收起键盘」动作的收起命令报错：Error: WebDriverError: cannot hide keyboard"]);
    const stays = iface(adapter, fakeDriver({ keyboardStays: true }), []).actionSpace().find((a) => a.name === DISMISS_KEYBOARD_ACTION)!;
    // 这一步按 runStep 的缺省归类处置：异常上没有归类标记
    await assert.rejects(stays.call(undefined as never), (e: unknown) => {
      assert.deepStrictEqual({ type: (e as Error).constructor, message: (e as Error).message, classification: readClassification(e) },
        { type: Error, message: notDismissed, classification: null });
      return true;
    });
  });
}

test("parseXmlTree：层级、自闭合、处理指令与注释、不成对的结束标签、实体解码；scanXmlElements 是它的文档顺序扁平视图", () => {
  const xml = `<?xml version="1.0"?><!-- 注释 --><root a="1"><a x="&lt;&gt;" /><b><c label='q&quot;'></c></zzz></b><d/></root>`;
  const node = (tag: string, attrs: [string, string][], children: XmlNode[] = []): XmlNode => ({ tag, attrs: new Map(attrs), children });
  // 不成对的 </zzz> 被忽略，c 仍是 b 的子元素
  const a = node("a", [["x", "<>"]]);
  const c = node("c", [["label", 'q"']]);
  const b = node("b", [], [c]);
  const d = node("d", []);
  const root = node("root", [["a", "1"]], [a, b, d]);
  assert.deepStrictEqual(parseXmlTree(xml), [root]);
  assert.deepStrictEqual(scanXmlElements(xml), [root, a, b, c, d]);
  const notXml = (e: unknown) => {
    assert.deepStrictEqual({ type: (e as Error).constructor, message: (e as Error).message, classification: readClassification(e) },
      { type: Error, message: "设备返回的控件树不是可识别的 XML", classification: null });
    return true;
  };
  assert.throws(() => parseXmlTree("not xml"), notXml);
  assert.throws(() => scanXmlElements("<?xml version=\"1.0\"?>"), notXml);
});
