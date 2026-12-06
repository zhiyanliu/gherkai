// run-scope worker 单测（ADR 0024/0014/0028）——派发分支 + 投票多数票数学 + 网络瞬时分类；界面接缝之上的主流程（ADR 0052 决策 2）：
// step 的固定七步、scope 级出口的事件序列与退出码、桌面会话事件的配对与收尾次序（ADR 0051 决策 4、5）。
// 运行：npm test（node --import tsx --test "src/**/*.test.mts"）。
// 与 Nova 引擎 test_argument.py / test_transient_network.py 对称：纯逻辑、注 fake agent、不连 AWS。runStep / runScenario 按接缝对象
// 调用：桌面用例经真实的桌面实现（只换掉 AgentCore 控制面与 CDP 建连），设备形态的用例用记录调用序列的假接缝。
//
// 事件经注入的 fake sink 收集（ADR 0024 I/O 边缘可注入接口：emit 从模块级 fd 写改为参数注入的 EventSink，
// 使测试可注 fake、无需真写 fd 再读回——顺带补上 emit 此前"模块级、无法打桩"的缺口）。testSink 作 sink 参数
// 传进 runStep/runScenario；events() 读本测试起点之后新收集的事件（beforeEach 记偏移，隔离各测试）。
import { test, beforeEach } from "node:test";
import assert from "node:assert";
import * as fs from "node:fs";
import * as http from "node:http";
import type { AddressInfo } from "node:net";
import * as os from "node:os";
import * as path from "node:path";
import { spawn } from "node:child_process";  // 自述入口的 stdout 完整性只能真实运行子进程验（见文件末那条）
import { fileURLToPath, pathToFileURL } from "node:url";
import { midsceneWorkerExit, workerEnv } from "../../testing/worker-exit.mjs";
import { StartBrowserSessionCommand, StopBrowserSessionCommand } from "@aws-sdk/client-bedrock-agentcore";  // 假控制面按命令类型应答

const _events: any[] = [];
const testSink = { emit: async (e: unknown) => { _events.push(e); } };  // 注入进 runStep/runScenario
let readOffset = 0;

beforeEach(() => { readOffset = _events.length; });  // 记下本测试起点，只读其后新增的事件

function events(): any[] {
  return _events.slice(readOffset);  // 从本测试起点读增量（对齐旧"按偏移读"隔离语义）
}

// fake agent：aiBoolean 按预设布尔序列逐票回；aiAct 记录被调。无 metrics → 累计读 0、增量 0 → step_done 不带 cost。
function fakeAgent(boolSeq: boolean[] = []) {
  let i = 0;
  const calls: string[] = [];
  return {
    agent: {
      aiBoolean: async (_instr: string) => { calls.push("aiBoolean"); return boolSeq[i++] ?? false; },
      aiAct: async (_instr: string) => { calls.push("aiAct"); },
    } as any,
    calls,
  };
}
const gotoCalls: string[] = [];
const fakePage = { goto: async (url: string) => { gotoCalls.push(url); } } as any;

async function importMod() {
  // run-scope.mts 无入口守卫、也不在顶层执行 main（入口是 bin.mts，ADR 0037 决策 3）→ import 只拿具名导出。
  return await import("./run-scope.mjs");
}

function step(keyword: string, text: string, index = 0): any {
  return { index, keyword, text };
}

// ---- 界面接缝的测试替身（ADR 0052 决策 2）----
// runStep / runScenario 按接缝对象调用。桌面用例用的是**真实的桌面实现**（worker/surface-desktop.mts），只把它的两个外部边界换成假的：
// AgentCore 控制面（Start / Stop）与 CDP 建连（DesktopSurfaceHooks）——事件流与 evidence 与改动前逐字节一致，靠的就是这条路径。
const DESKTOP = { device: "desktop", uiKind: "web" };
const SCOPE = { id: "features/a.feature", name: "a" };

/** 假的 AgentCore 控制面：Start 依次给 sess-1、sess-2……，记下每次请求名；Stop 按 stopFails 决定成败。trace 记 start / stop 次序。
 *  startWaits 给第 n 次 Start 一个要先等的 promise：它兑现后 Start 照常返回，它拒绝时 Start 以同一个异常失败。 */
function fakeAgentCore(opts: {
  stopFails?: (sid: string, nth: number) => boolean; startHangs?: (nth: number) => boolean;
  startWaits?: (nth: number) => Promise<void> | undefined; trace?: string[];
} = {}) {
  const names: string[] = [];
  const timeouts: Array<number | undefined> = [];  // 每次 Start 带的 sessionTimeoutSeconds（未传为 undefined）
  const stops: string[] = [];
  const stopCount = new Map<string, number>();
  let starts = 0;
  const client = {
    send: async (cmd: any) => {
      if (cmd instanceof StartBrowserSessionCommand) {
        starts += 1;
        const n = starts;
        names.push(cmd.input.name!);
        timeouts.push(cmd.input.sessionTimeoutSeconds);
        opts.trace?.push(`start:${cmd.input.name}`);
        if (opts.startHangs?.(n)) return await new Promise(() => {});  // 永不返回：Start 在途
        const wait = opts.startWaits?.(n);
        if (wait !== undefined) await wait;
        return { sessionId: `sess-${n}`, streams: { automationStream: { streamEndpoint: `wss://agentcore.test/${n}` } } };
      }
      if (cmd instanceof StopBrowserSessionCommand) {
        const sid = cmd.input.sessionId!;
        const nth = (stopCount.get(sid) ?? 0) + 1;
        stopCount.set(sid, nth);
        stops.push(sid);
        opts.trace?.push(`stop:${sid}`);
        if (opts.stopFails?.(sid, nth)) throw new Error(`stop failed: ${sid}`);
        return {};
      }
      throw new Error(`unexpected command ${cmd?.constructor?.name}`);
    },
  };
  return { client: client as any, names, timeouts, stops };
}

/** 假的 Playwright 浏览器：只有一个 context、一个 page（在 page 上补 connect() 要调的 evaluate）。 */
function fakeBrowser(page: any, trace?: string[]): any {
  const p = { evaluate: async () => undefined, title: async () => "", url: () => "about:blank", ...page };
  const ctx = { pages: () => [p], newPage: async () => p, addInitScript: async () => {}, setExtraHTTPHeaders: async () => {} };
  return { contexts: () => [ctx], newContext: async () => ctx, close: async () => { trace?.push("browser.close"); } };
}

/** 接缝构造参数：事件出口默认丢弃（runStep 的用例只看 step 事件），job 只给接缝要读的键。 */
function surfaceDeps(over: Record<string, unknown> = {}): any {
  return {
    job: { schemaVersion: 2, scope: SCOPE, engine: "midscene", assertionVotes: 1, timeoutS: null, target: DESKTOP, deviceRequest: null },
    emit: async () => {}, log: () => {}, agentOpts: {}, uploader: {} as any, artifactRoot: undefined, requestFinalization: () => {},
    ...over,
  };
}

/** 桌面接缝的测试注入：给定 agent 与 page，Start 与建连都成功。 */
function desktopHooks(agent: any, page: any, over: Record<string, unknown> = {}): any {
  return {
    client: fakeAgentCore().client, signCdpUpgrade: async () => ({}), connectOverCDP: async () => fakeBrowser(page),
    createAgent: () => agent, runId: "20260629T141207Z-a3f9c1", backoffMs: [1, 1, 1], settleMs: 20, ...over,
  };
}

/** 一个已就绪的桌面接缝对象（runStep / runScenario 的第一个参数）。 */
async function desktopSeam(agent: any, page: any = fakePage): Promise<any> {
  const { createDesktopSurface } = await import("./surface-desktop.mjs");
  const surface = createDesktopSurface(surfaceDeps(), desktopHooks(agent, page));
  const acquired = await surface.acquire();
  assert.ok(acquired.ready, "桌面接缝应就绪");
  return { surface, agent: acquired.agent, target: DESKTOP, sessionLost: null, finalizing: () => false };
}

// ---- isTransientNetwork：白名单 + cause 链 + ENOTFOUND/EAI_AGAIN（对称 Nova test_transient_network）----
test("isTransientNetwork: ECONNRESET/ETIMEDOUT 等瞬时错误码 → true", async () => {
  const { isTransientNetwork } = await importMod();
  for (const code of ["ECONNRESET", "ECONNREFUSED", "ETIMEDOUT", "EPIPE", "EAI_AGAIN", "ECONNABORTED"]) {
    assert.equal(isTransientNetwork({ code }), true, code);
  }
});

test("isTransientNetwork: ENOTFOUND(DNS 永久) → false（对齐 Nova EAI_NONAME）", async () => {
  const { isTransientNetwork } = await importMod();
  assert.equal(isTransientNetwork({ code: "ENOTFOUND" }), false);
});

test("isTransientNetwork: 非网络 → false", async () => {
  const { isTransientNetwork } = await importMod();
  assert.equal(isTransientNetwork(new Error("plain")), false);
  assert.equal(isTransientNetwork({ code: "EACCES" }), false);
});

test("isTransientNetwork: 遍历 cause 链识别底层瞬时", async () => {
  const { isTransientNetwork } = await importMod();
  const outer: any = new Error("wrapped");
  outer.cause = { code: "ECONNRESET" };
  assert.equal(isTransientNetwork(outer), true);
});

// ---- AWS SDK v3 服务端瞬时（AgentCore 起会话节流/5xx，ADR 0028，对称 Nova ClientError 细分）----
test("isTransientNetwork: AWS 节流 name（ThrottlingException 等）→ true", async () => {
  const { isTransientNetwork } = await importMod();
  for (const name of ["ThrottlingException", "TooManyRequestsException", "SlowDown", "ServiceUnavailable"]) {
    assert.equal(isTransientNetwork({ name }), true, name);
  }
});

test("isTransientNetwork: AWS 5xx $metadata.httpStatusCode → true", async () => {
  const { isTransientNetwork } = await importMod();
  for (const httpStatusCode of [500, 502, 503, 504]) {
    assert.equal(isTransientNetwork({ $metadata: { httpStatusCode } }), true, String(httpStatusCode));
  }
});

test("isTransientNetwork: AWS $retryable.throttling → true", async () => {
  const { isTransientNetwork } = await importMod();
  assert.equal(isTransientNetwork({ $retryable: { throttling: true } }), true);
});

test("isTransientNetwork: AWS 永久错（ValidationException / 4xx）→ false", async () => {
  const { isTransientNetwork } = await importMod();
  assert.equal(isTransientNetwork({ name: "ValidationException", $metadata: { httpStatusCode: 400 } }), false);
  assert.equal(isTransientNetwork({ name: "AccessDeniedException", $metadata: { httpStatusCode: 403 } }), false);
});

test("isTransientNetwork: AgentCore 起会话节流错在 cause 链里（穿透包装）→ true", async () => {
  // 对称 Nova：底层 AWS 节流错被外层包裹，遍历 cause 链须穿透命中
  const { isTransientNetwork } = await importMod();
  const outer: any = new Error("Failed to start browser session");
  outer.cause = { name: "ThrottlingException", $metadata: { httpStatusCode: 429 } };
  assert.equal(isTransientNetwork(outer), true);
});

// ---- Playwright "has been closed" 按阶段判定（对称 Nova TargetClosedError，ADR 0028）----
test('isTransientNetwork: "has been closed" 仅建连阶段（connecting=true）→ true', async () => {
  const { isTransientNetwork } = await importMod();
  const err = new Error("Target page, context or browser has been closed");
  assert.equal(isTransientNetwork(err, true), true);   // 建连阶段：认作瞬时→重试
});

test('isTransientNetwork: "has been closed" 默认/act 中途（connecting=false）→ false', async () => {
  const { isTransientNetwork } = await importMod();
  const err = new Error("Target page, context or browser has been closed");
  assert.equal(isTransientNetwork(err), false);        // 默认不认——守「拿不准→不归 network」铁律
  assert.equal(isTransientNetwork(err, false), false);
});

test("isTransientNetwork: connecting=true 不放宽真永久错（ValidationException）→ 仍 false", async () => {
  // connecting 只额外认 "has been closed"，不是放宽一切
  const { isTransientNetwork } = await importMod();
  assert.equal(isTransientNetwork({ name: "ValidationException", $metadata: { httpStatusCode: 400 } }, true), false);
});

// ---- aggregate：error > failed > passed ----
test("aggregate 优先级 error>failed>passed", async () => {
  const { aggregate } = await importMod();
  assert.equal(aggregate(["passed", "passed"]), "passed");
  assert.equal(aggregate(["passed", "failed"]), "failed");
  assert.equal(aggregate(["failed", "error"]), "error");
});

// ---- runStep 派发分支 ----
test("runStep: Given / When 后整句是一个地址 → 走 page.goto、passed、无 AI 调用（加不加引号都一样，ADR 0020 第 3 条）", async () => {
  const { runStep } = await importMod();
  for (const text of ['"https://example.com"', "https://example.com", '  "https://example.com/a?b=1&c=2"  ']) {
    const { agent, calls } = fakeAgent();
    gotoCalls.length = 0;
    const r = await runStep(await desktopSeam(agent), "sc:0", step("Given", text), 1, testSink);
    assert.equal(r, "passed", text);
    assert.deepEqual(calls, []);  // 不浪费 AI
    assert.deepEqual(gotoCalls, [text.trim().replace(/^"|"$/g, "")], text);
    const ev = events().filter((e) => e.type === "step_done").at(-1);  // 循环内取本轮的 step_done
    assert.equal(ev.status, "passed");
    assert.equal(ev.votes, undefined);  // 确定性导航无 votes
  }
  const { agent } = fakeAgent();
  gotoCalls.length = 0;
  assert.equal(await runStep(await desktopSeam(agent), "sc:0", step("When", "http://localhost:3000/login"), 1, testSink), "passed");
  assert.deepEqual(gotoCalls, ["http://localhost:3000/login"]);
});

test("runStep: 句子里还有别的内容、末尾带标点、没有 :// → 不是导航，走 AI", async () => {
  const { runStep } = await importMod();
  for (const text of ['在输入框输入 "https://example.com"', '"https://example.com"。', "https://example.com/。", "https://example.com/)", "tel:123"]) {
    const { agent, calls } = fakeAgent();
    gotoCalls.length = 0;
    await runStep(await desktopSeam(agent), "sc:0", step("When", text), 1, testSink);
    assert.deepEqual(calls, ["aiAct"], text);
    assert.deepEqual(gotoCalls, [], text);
  }
});

test("runStep: Then 后只有一个地址 → 命中内建导航但关键字不符 → error、不转 AI、不导航（ADR 0050 决策 1）", async () => {
  const { runStep } = await importMod();
  const { agent, calls } = fakeAgent();
  gotoCalls.length = 0;
  const r = await runStep(await desktopSeam(agent), "sc:0", step("Then", '"https://example.com"'), 1, testSink);
  assert.equal(r, "error");
  assert.deepEqual(calls, []); assert.deepEqual(gotoCalls, []);
  const ev = events().find((e) => e.type === "step_done");
  assert.equal(ev.status, "error"); assert.equal(ev.errorType, "engine_error");
  assert.match(ev.message, /只在 Given \/ When 下有意义/); assert.match(ev.message, /当前关键字是 Then/);
});

test("runStep: 网页目标上非 http(s) 地址、引号不配对 → error；带多行参数的确定性 step → error", async () => {
  const { runStep } = await importMod();
  for (const [text, re] of [['"shop://product/42"', /只能打开 http\(s\) 地址/], ['"https://example.com', /引号不配对/],
                            ['https://example.com"', /引号不配对/], ['"shop://timeout"', /只能打开 http\(s\) 地址/]] as const) {
    const { agent, calls } = fakeAgent();
    gotoCalls.length = 0;
    assert.equal(await runStep(await desktopSeam(agent), "sc:0", step("Given", text), 1, testSink), "error", text);
    assert.deepEqual(gotoCalls, []); assert.deepEqual(calls, [], text);  // 不导航、不转 AI
    const ev = events().filter((e) => e.type === "step_done").at(-1);  // 循环内取本轮的 step_done
    assert.match(ev.message, re);
    assert.equal(ev.errorType, "engine_error", text);  // 写法错误是执行错误：消息里的 timeout 字样不是网络故障的证据（对齐 Nova 按异常类型分类）
  }
  for (const argument of [{ kind: "docString", content: "x" }, { kind: "dataTable", rows: [["a", "b"]] }]) {
    const { agent, calls } = fakeAgent();
    gotoCalls.length = 0;
    const withArg = { ...step("Given", '"https://example.com"'), argument };
    assert.equal(await runStep(await desktopSeam(agent), "sc:0", withArg, 1, testSink), "error");
    assert.deepEqual(gotoCalls, []); assert.deepEqual(calls, []);
    const ev = events().filter((e) => e.type === "step_done").at(-1);
    assert.match(ev.message, /不接受多行参数/); assert.equal(ev.errorType, "engine_error");
  }
});

test("runStep: 确定性 handler 抛的错按异常形态分类——消息文本里的 ssl / timeout 不算网络故障，带 ECONNRESET code 的才算", async () => {
  const { runStep } = await importMod();
  const { deterministic } = await import("./deterministic.mjs");
  deterministic('抛出消息 "(?<msg>[^"]+)"', (_ctx, { msg }) => { throw new Error(msg); },
    { description: "测试：handler 抛带给定消息的错", example: 'When 抛出消息 "x"' });
  deterministic("抛出网络断线", () => { throw Object.assign(new Error("read ECONNRESET"), { code: "ECONNRESET" }); },
    { description: "测试：handler 抛带 code 的网络错", example: "When 抛出网络断线" });
  for (const text of ['抛出消息 "等待 https://ssl.example 超时 timeout"', '抛出消息 "handshake 字样也不算"']) {
    assert.equal(await runStep(await desktopSeam(fakeAgent().agent), "sc:0", step("When", text), 1, testSink), "error", text);
    assert.equal(events().filter((e) => e.type === "step_done").at(-1).errorType, "engine_error", text);
  }
  assert.equal(await runStep(await desktopSeam(fakeAgent().agent), "sc:0", step("When", "抛出网络断线"), 1, testSink), "error");
  assert.equal(events().filter((e) => e.type === "step_done").at(-1).errorType, "network_error");
});

test("runStep: 命中多条模式（使用方宽模式与内建导航同时命中）→ error、engine_error、不转 AI、不导航——冲突消息里的 ssl 字样不算网络故障", async () => {
  const { runStep } = await importMod();
  const { deterministic } = await import("./deterministic.mjs");
  deterministic(String.raw`https?://ssl\.example(?<rest>[^"]*)`, () => {},
    { description: "测试：与内建导航撞车的宽模式", example: "Given https://ssl.example/" });
  const { agent, calls } = fakeAgent();
  gotoCalls.length = 0;
  assert.equal(await runStep(await desktopSeam(agent), "sc:0", step("Given", "https://ssl.example/a"), 1, testSink), "error");
  assert.deepEqual(calls, []); assert.deepEqual(gotoCalls, []);
  const ev = events().filter((e) => e.type === "step_done").at(-1);
  assert.equal(ev.errorType, "engine_error");
  assert.match(ev.message, /命中多条确定性模式/);
  // 消息有界且不带异常类型名（与其它失败同一条归一化，ADR 0042 / 0039）：超长地址撞车时也只留一行、封顶 300 码点
  assert.equal(await runStep(await desktopSeam(agent), "sc:0", step("Given", "https://ssl.example/" + "a".repeat(1000)), 1, testSink), "error");
  const long = events().filter((e) => e.type === "step_done").at(-1).message as string;
  assert.ok([...long].length <= 300, `${[...long].length} 码点`); assert.doesNotMatch(long, /^Deterministic/);
});

test("runStep: When 自然语言 → 走 aiAct、passed、无 votes", async () => {
  const { runStep } = await importMod();
  const { agent, calls } = fakeAgent();
  const r = await runStep(await desktopSeam(agent), "sc:0", step("When", '"搜索 OpenAI"'), 1, testSink);
  assert.equal(r, "passed");
  assert.deepEqual(calls, ["aiAct"]);
  const ev = events().find((e) => e.type === "step_done");
  assert.equal(ev.status, "passed");
  assert.equal(ev.votes, undefined);  // 只有 AI 断言步带 votes，这是 worker 的义务
});

// ---- 投票多数票数学（ADR 0014 抖动治理的判定边界）----
// 票数与判定相容、票数投满 assertionVotes、只有 AI 断言步带票数：core 不核这几项、照 worker 报的记（ADR 0024「事件的读法」条
// 「不核」一段），由 worker 自己的测试守。下表每一行同时核返回值、事件的判定、事件里的票数与实际投票的次数；失败的行另核说明。
for (const [ballots, votesN, status, yes, note] of [
  [[true], 1, "passed", 1, "单票 yes"],
  [[false], 1, "failed", 0, "单票 no"],
  [[true, true], 2, "passed", 2, "两票都 yes"],
  [[true, false], 2, "failed", 1, "平票算失败"],  // 1 不大于 2/2（多数票阈值 yes > N/2，ADR 0014；对称 Nova）
  [[true, false, true], 3, "passed", 2, "多数通过"],  // 2 大于 3/2
  [[true, false, false], 3, "failed", 1, "仅 1/3"],
] as const) {
  test(`runStep: Then votesN=${votesN}、${yes} 票 yes → ${status}，step_done 带 votes{${yes},${votesN}}（${note}）`, async () => {
    const { runStep } = await importMod();
    const { agent, calls } = fakeAgent([...ballots]);
    assert.equal(await runStep(await desktopSeam(agent), "sc:0", step("Then", '"对吗"'), votesN, testSink), status);
    assert.deepEqual(calls, Array(votesN).fill("aiBoolean"));  // 投满 votesN 票，不多不少
    const ev = events().find((e) => e.type === "step_done");
    assert.equal(ev.status, status);
    assert.deepEqual(ev.votes, { yes, total: votesN });
    if (status === "failed") {
      assert.equal(ev.errorType, "assertion_failed");
      assert.equal(ev.message, `AI 断言未过多数票（${yes}/${votesN}）："对吗"`);
    } else {
      assert.ok(!("errorType" in ev) && !("message" in ev), JSON.stringify(ev));
    }
  });
}

for (const outcome of ["passed", "failed"] as const) {
  test(`runStep: 使用方的确定性 Then 判 ${outcome} → 不调 AI、step_done 不带 votes（job 要求三票也一样）`, async () => {
    const { runStep } = await importMod();
    const { deterministic, _snapshot, _restore } = await import("./deterministic.mjs");
    const saved = _snapshot();
    try {
      deterministic(String.raw`^页面标题是 (?<title>\S+)$`, (_ctx, { title }) => { assert.equal(title, "首页", `标题不是首页：${title}`); },
        { description: "测试：确定性断言", example: "Then 页面标题是 首页", keywords: ["Then"] });
      const { agent, calls } = fakeAgent([true, true, true]);
      const text = outcome === "passed" ? "页面标题是 首页" : "页面标题是 设置";
      assert.equal(await runStep(await desktopSeam(agent), "sc:0", step("Then", text), 3, testSink), outcome);
      assert.deepEqual(calls, []);  // 没有调 AI
    } finally {
      _restore(saved);
    }
    const expected: Record<string, unknown> = { type: "step_done", scenarioId: "sc:0", stepIndex: 0, status: outcome };
    if (outcome === "failed") Object.assign(expected, { errorType: "assertion_failed", message: "标题不是首页：设置" });
    // 这一步恰好发一条 step_done（同一步另发一条，core 会逐条追加、同一步在明细里出现两次），整条比对：没有 votes 键，也没有别的多余字段
    const done = events().filter((e) => e.type === "step_done" && e.scenarioId === "sc:0" && e.stepIndex === 0);
    assert.deepEqual(done, [expected]);
  });
}

// ---- act 中途网络瞬时失败 → error + network_error（ADR 0028 act 中途分类，对称 Nova）----
test("runStep: aiAct 抛网络瞬时异常 → error/network_error（仅分类、不重试）", async () => {
  const { runStep } = await importMod();
  const agent = { aiAct: async () => { const e: any = new Error("reset"); e.code = "ECONNRESET"; throw e; } } as any;
  const r = await runStep(await desktopSeam(agent), "sc:0", step("When", '"做事"'), 1, testSink);
  assert.equal(r, "error");
  const ev = events().find((e) => e.type === "step_done");
  assert.equal(ev.status, "error");
  assert.equal(ev.errorType, "network_error");
});

test("runStep: aiAct 抛非网络异常 → error/engine_error", async () => {
  const { runStep } = await importMod();
  const agent = { aiAct: async () => { throw new Error("AI boom"); } } as any;
  const r = await runStep(await desktopSeam(agent), "sc:0", step("When", '"做事"'), 1, testSink);
  assert.equal(r, "error");
  assert.equal(events().find((e) => e.type === "step_done").errorType, "engine_error");
});

// ---- 失败原因压成一行有界文本（ADR 0042 决策一/三，对称 Nova _error_text）----
test("runStep: 多行超长异常 → message 只留首个非空行、折叠空白、有界", async () => {
  // Playwright 异常的 message 惯常是「一句原因 + 多行 call log」，整段进 message 会把 run 的 step 行、
  // explain 的「原因」与判定明细 JSON 撑成一条上千字符的行（下游只折不截）。
  const { runStep } = await importMod();
  const firstLine = "Timeout 30000ms exceeded：等" + "候元素可见".repeat(100);  // 首行本身就超上界
  const err: any = new Error(`\n  ${firstLine}  \n=========== logs ===========\n  navigating to "https://x"\n`);
  err.name = "TimeoutError";
  const agent = { aiAct: async () => { throw err; } } as any;
  assert.equal(await runStep(await desktopSeam(agent), "sc:0", step("When", '"做事"'), 1, testSink), "error");
  const msg = events().find((e) => e.type === "step_done").message as string;
  assert.equal(msg.includes("\n"), false, "原因须是一行");
  assert.equal(msg.includes("logs"), false, "首个非空行之后的 call log 不进 message");
  assert.equal(msg, `TimeoutError: ${firstLine.slice(0, 300)}`);        // 类型 + 首行截 300
  assert.ok(msg.length <= "TimeoutError: ".length + 300, `有界：${msg.length}`);
});

test("runStep: 异常 message 的内部空白折叠成单空格", async () => {
  const { runStep } = await importMod();
  const agent = { aiAct: async () => { throw new Error("locator   resolved \t to  2 elements"); } } as any;
  await runStep(await desktopSeam(agent), "sc:0", step("When", '"做事"'), 1, testSink);
  assert.equal(events().find((e) => e.type === "step_done").message, "Error: locator resolved to 2 elements");
});

// ---- scope 内 step 短路（ADR 0031 决定六 / 0028，对称 Nova test_run_step）----
// fake agent：aiAct 抛异常模拟 step error；记 aiAct/aiBoolean 调用数（验证短路后不再调）。
function shortcircuitAgent(navRaises: Error) {
  let aiActCalls = 0;
  let aiBooleanCalls = 0;
  const agent = {
    aiAct: async () => { aiActCalls++; throw navRaises; },  // 上游动作抛错 → step error
    aiBoolean: async () => { aiBooleanCalls++; return true; },
  } as any;
  return { agent, counts: () => ({ aiActCalls, aiBooleanCalls }) };
}

test("runScenario: 上游 step error 后短路后续、发 step_skipped、不再调 AI", async () => {
  const { runScenario } = await importMod();
  const { agent, counts } = shortcircuitAgent(new Error("SSL boom"));
  const steps = [
    step("When", '"在页面上操作"', 0),   // aiAct 抛错 → error
    step("When", '"再操作"', 1),          // 应被短路（不调 aiAct）
    step("Then", '"页面有预期内容"', 2),   // 应被短路（不调 aiBoolean）
  ];
  const statuses = await runScenario(await desktopSeam(agent), "sc:0", steps, 1,
    { snapshotReport: async () => {} } as any, { mtime: -1 }, testSink);  // 提前上传 no-op（这些 fake agent 无 reportFile、提前上传跳过）
  // 上游 error 后：只调了 1 次 aiAct（那个失败的），后续 AI 一次没调
  assert.equal(counts().aiActCalls, 1);
  assert.equal(counts().aiBooleanCalls, 0);
  // step 1/2 发 step_skipped（独立事件、无 status）
  const skipped = events().filter((e) => e.type === "step_skipped");
  assert.deepEqual(skipped.map((e) => e.stepIndex), [1, 2]);
  assert.ok(skipped.every((e) => e.status === undefined));
  // 被短路步不进 statuses → scenario 判定由那个 error step 决定
  assert.deepEqual(statuses, ["error"]);
});

test("runScenario: 全 passed 时不短路、无 step_skipped", async () => {
  const { runScenario } = await importMod();
  const { agent } = fakeAgent([true]);  // Then 单票 yes
  const steps = [step("When", '"做事"', 0), step("Then", '"对吗"', 1)];
  const statuses = await runScenario(await desktopSeam(agent), "sc:0", steps, 1,
    { snapshotReport: async () => {} } as any, { mtime: -1 }, testSink);  // 提前上传 no-op（这些 fake agent 无 reportFile、提前上传跳过）
  assert.deepEqual(statuses, ["passed", "passed"]);
  assert.equal(events().filter((e) => e.type === "step_skipped").length, 0);
});

test("runScenario: failed 不触发短路（判据锁 error，非 failed）", async () => {
  // failed 是业务结论、环境没坏，后续步该照常执行——只有 error（执行故障）才短路。
  const { runScenario } = await importMod();
  const { agent } = fakeAgent([false, true]);  // 第一个 Then failed，第二个 Then passed
  const steps = [step("Then", '"对吗A"', 0), step("Then", '"对吗B"', 1)];
  const statuses = await runScenario(await desktopSeam(agent), "sc:0", steps, 1,
    { snapshotReport: async () => {} } as any, { mtime: -1 }, testSink);  // 提前上传 no-op（这些 fake agent 无 reportFile、提前上传跳过）
  assert.deepEqual(statuses, ["failed", "passed"]);  // failed 不短路，第二步照常执行
  assert.equal(events().filter((e) => e.type === "step_skipped").length, 0);
});

// ---- token 成本：多票断言按增量合计全 N 票（修 lastCost 只算最后一票的欠计）----
// fake agent：metrics 是**累计快照**（对齐 SDK 语义：自 agent 建起只增不清）——每次 aiBoolean/aiAct 把本次 token 累加进去。
function costAgent(perCallTokens: number[]) {
  let totalTokens = 0;
  let i = 0;
  return {
    aiBoolean: async () => { totalTokens += perCallTokens[i++] ?? 0; return true; },
    aiAct: async () => { totalTokens += perCallTokens[i++] ?? 0; },
    get metrics() { return { totalTokens }; },
  } as any;
}

test("runStep: Then votesN=3 的 token 成本是三票之和（不是只算最后一票）", async () => {
  const { runStep } = await importMod();
  const agent = costAgent([100, 200, 300]);  // 三票各 100/200/300
  await runStep(await desktopSeam(agent), "sc:0", step("Then", '"对吗"'), 3, testSink);
  const ev = events().find((e) => e.type === "step_done");
  assert.deepEqual(ev.cost, { tokens: 600 });  // 100+200+300，非旧逻辑的 300
});

test("runStep: 连续两 step token 各算各的增量（不双计前一 step）", async () => {
  const { runStep } = await importMod();
  const agent = costAgent([100, 200]);  // step1 用 100，step2 用 200（metrics 累计不清零）
  await runStep(await desktopSeam(agent), "sc:0", step("When", '"做事1"', 0), 1, testSink);
  const ev1 = events().find((e) => e.type === "step_done");
  assert.deepEqual(ev1.cost, { tokens: 100 });
  await runStep(await desktopSeam(agent), "sc:0", step("When", '"做事2"', 1), 1, testSink);
  // 第二 step 只算增量 200，不把 step1 的 100 双计进来
  const ev2 = events().reverse().find((e) => e.type === "step_done" && e.stepIndex === 1);
  assert.deepEqual(ev2.cost, { tokens: 200 });
});


// ---- PlaywrightAgent 构造项：forceChromeSelectRendering 必须显式关 ----
// SDK 1.10.0 起这项默认开，注入样式那步在 CDP 远连的 AgentCore 云端浏览器上会 "Execution context was
// destroyed"、每 run 往 stderr 打一段报错栈；功能面我们用不到 → 固定为显式 false（默认值回来了这条会红）。
// 这一项只属于桌面：共用构造项里没有它，由桌面实现在构造 PlaywrightAgent 时加上（ADR 0052 决策 7）。
test("agentOpts: forceChromeSelectRendering 显式 false（CDP 远连浏览器上它只是噪声）", async () => {
  const saved = process.env.AWS_REGION;
  process.env.AWS_REGION = "us-east-1";  // sharedAgentOpts 里的 modelConfig() 会求 region（缺则 fail-loud）
  try {
    const { sharedAgentOpts } = await importMod();
    const { createDesktopSurface } = await import("./surface-desktop.mjs");
    const shared = sharedAgentOpts();
    assert.equal("forceChromeSelectRendering" in shared, false, "共用构造项不带桌面专属的这一项");
    assert.equal("replanningCycleLimit" in shared, false, "桌面不传重规划上限（由 SDK 按同名 env 自行处理）");
    let got: any;
    const surface = createDesktopSurface(surfaceDeps({ agentOpts: shared }),
      desktopHooks({}, fakePage, { createAgent: (_page: unknown, opts: unknown) => { got = opts; return {}; } }));
    assert.ok((await surface.acquire()).ready);
    assert.equal(got.forceChromeSelectRendering, false);
    assert.equal(got.generateReport, shared.generateReport, "共用项原样带上");
    assert.equal(got.persistExecutionDump, shared.persistExecutionDump);
    assert.equal("replanningCycleLimit" in got, false);
  } finally {
    if (saved === undefined) delete process.env.AWS_REGION; else process.env.AWS_REGION = saved;
  }
});


// ---- act 边界提前上传（ADR 0029）：runScenario 每 step_done 后 snapshot report + mtime 去重 + 空窗跳过 ----
// fail=true：snapshotReport 抛错（模拟上传失败）——验 worker 层 try/catch 吞错、best-effort 不打断主流程。
function spyUploader(fail = false) {
  const snaps: string[] = [];
  return {
    snaps,
    uploader: {
      snapshotReport: async (p: string) => { snaps.push(p); if (fail) throw new Error("snapshot boom"); },
    } as any,
  };
}

test("runScenario: 每变化 step 后提前上传 report（snapshot overwrite）", async () => {
  const { runScenario } = await importMod();
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "snaptest-"));
  const rf = path.join(dir, "report.html");
  fs.writeFileSync(rf, "v0");
  // fake agent：每 aiAct 改一次 reportFile 内容+mtime（模拟 SDK 增量写），reportFile 从首个 act 起有值
  let i = 0;
  const agent = {
    get reportFile() { return i > 0 ? rf : undefined; },  // 空窗：首个 act 前 undefined
    aiAct: async () => { i++; fs.writeFileSync(rf, "v" + i); const t = Date.now() / 1000 + i; fs.utimesSync(rf, t, t); },
  } as any;
  const { snaps, uploader } = spyUploader();
  const steps = [step("When", '"a"', 0), step("When", '"b"', 1)];
  await runScenario(await desktopSeam(agent), "sc:0", steps, 1, uploader, { mtime: -1 }, testSink);
  assert.equal(snaps.length, 2, "两个 AI step 各提前上传一次（report 每步都变）");
  assert.ok(snaps.every((p) => p === rf), "提前上传的都是同一 reportFile（overwrite 同 key）");
});

test("runScenario: 提前上传失败（snapshotReport 抛）被吞、不打断 step 循环（best-effort 不变量）", async () => {
  // 验 run-scope.mts 里 runScenario 的 try{snapshotReport}catch{log} 分工：lib 抛→worker 吞、继续运行完剩余 step。
  // 若有人误删该 catch 或改 rethrow，本测试会红（提前上传失败会打断 step 循环、statuses 不全）。
  const { runScenario } = await importMod();
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "snapfail-"));
  const rf = path.join(dir, "report.html");
  let i = 0;
  const agent = {
    get reportFile() { return rf; },  // 恒有 reportFile → 每 step 都试提前上传
    aiAct: async () => { i++; fs.writeFileSync(rf, "v" + i); const t = Date.now() / 1000 + i; fs.utimesSync(rf, t, t); },
  } as any;
  const { snaps, uploader } = spyUploader(true);  // snapshotReport 每次抛
  const steps = [step("When", '"a"', 0), step("When", '"b"', 1), step("When", '"c"', 2)];
  const statuses = await runScenario(await desktopSeam(agent), "sc:0", steps, 1, uploader, { mtime: -1 }, testSink);
  // 提前上传每步都抛，但被吞：三步全部运行完、全 passed（statuses 完整），提前上传也每步都试过（snaps 三次）
  assert.deepEqual(statuses, ["passed", "passed", "passed"], "提前上传失败不影响 step 执行结果");
  assert.equal(snaps.length, 3, "每步都试了提前上传（虽都抛，被吞后继续）");
});

test("runScenario: reportFile 空窗（首步未置）→ 跳过提前上传", async () => {
  const { runScenario } = await importMod();
  const agent = {
    reportFile: undefined,  // 全程无 reportFile（如纯确定性步、AI 未产 report）
    aiAct: async () => {},
  } as any;
  const { snaps, uploader } = spyUploader();
  await runScenario(await desktopSeam(agent), "sc:0", [step("When", '"a"', 0)], 1, uploader, { mtime: -1 }, testSink);
  assert.equal(snaps.length, 0, "reportFile 空 → 不提前上传");
});

test("runScenario: report mtime 不变（确定性步不写 report）→ 不重复提前上传", async () => {
  const { runScenario } = await importMod();
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "snaptest2-"));
  const rf = path.join(dir, "report.html");
  fs.writeFileSync(rf, "fixed");
  const t = Date.now() / 1000; fs.utimesSync(rf, t, t);  // mtime 固定、不再变
  const agent = { reportFile: rf, aiAct: async () => {} } as any;  // aiAct 不改 report（mtime 不变）
  const { snaps, uploader } = spyUploader();
  const steps = [step("When", '"a"', 0), step("When", '"b"', 1)];
  await runScenario(await desktopSeam(agent), "sc:0", steps, 1, uploader, { mtime: -1 }, testSink);
  assert.equal(snaps.length, 1, "首步提前上传一次；第二步 mtime 未变 → 去重跳过");
});


// ---- 中断兜底提前上传（interruptSnapshot，ADR 0029 handler 兜底；对称 Nova test_interrupt_model 把 handler 提出可测）----
// 从 onSignal 提出的可测纯函数：锁住「空窗跳过 / 成功提前上传 / 失败吞不抛」——正是 ADR 强调的
// 「Node 能在 handler 里 await 提前上传、Nova greenlet 不能」关键不对称，此前是 main() 内闭包、零测试（该对称却漏）。
test("interruptSnapshot: reportFile 空窗（首个 act 前未置）→ 跳过、不调 snapshotReport", async () => {
  const { interruptSnapshot } = await importMod();
  const { snaps, uploader } = spyUploader();
  await interruptSnapshot(uploader, undefined);
  await interruptSnapshot(uploader, null);
  assert.deepEqual(snaps, [], "无 reportFile → 无从提前上传");
});

test("interruptSnapshot: 有 reportFile → 提前上传该份 report", async () => {
  const { interruptSnapshot } = await importMod();
  const { snaps, uploader } = spyUploader();
  await interruptSnapshot(uploader, "/tmp/run/report.html");
  assert.deepEqual(snaps, ["/tmp/run/report.html"], "读盘上那份增量 report 提前上传");
});

test("interruptSnapshot: 提前上传失败 → 吞掉、不抛（best-effort，不影响 handler 后续退出流程）", async () => {
  const { interruptSnapshot } = await importMod();
  const { snaps, uploader } = spyUploader(true);  // snapshotReport 抛
  const logs: string[] = [];
  // 不抛才对：若 rethrow，onSignal 的 process.exit 会被跳过、worker 退不干净——本断言锁住 catch 不被误删。
  await interruptSnapshot(uploader, "/tmp/run/report.html", (m) => logs.push(m));
  assert.equal(snaps.length, 1, "试过提前上传");
  assert.ok(logs.some((m) => m.includes("引擎原生报告未能在中断退出前上传")), "失败被 log（吞、不抛）");
});


// ---- shutdownSequence（SIGTERM 收尾序列，ADR 0024 会话释放优先铁律）：锁住 cleanup 先于提前上传/排空的顺序不变量 ----
// 造带 order 记录的 spy deps；断言 cleanup 排在 snapshotReport 与截图队列排空之前（会话释放优先，那两件
// best-effort、不延迟它）。drained=false 模拟「预算内没排空」→ 该记一行。
function shutdownSpy(opts: {
  cleanupFailed?: boolean; reportFile?: string | null; drained?: boolean;
} = {}) {
  const order: string[] = [];
  const logs: string[] = [];
  const drainBudgets: number[] = [];
  // 用 "reportFile" in opts 区分「未传→默认有 report」vs「显式传 null→空窗」（?? 对 null 也回退、会吞掉空窗意图）
  const rf = "reportFile" in opts ? opts.reportFile : "/tmp/run/report.html";
  const deps = {
    cleanup: async () => { order.push("cleanup"); },
    uploader: {
      snapshotReport: async (_p: string) => { order.push("snapshot"); },
      drain: async (ms: number) => { order.push("drain"); drainBudgets.push(ms); return opts.drained ?? true; },
      pendingNoun: () => "证据截图",
    },
    reportFile: () => rf,
    getCleanupFailed: () => opts.cleanupFailed ?? false,
    logFn: (m: string) => { logs.push(m); },
  };
  return { order, logs, drainBudgets, deps };
}

test("shutdownSequence: cleanup 先于中断提前上传（会话释放优先铁律，ADR 0024）", async () => {
  const { shutdownSequence } = await importMod();
  const { order, deps } = shutdownSpy();
  const code = await shutdownSequence(deps);
  // 核心不变量：会话释放（cleanup）必须排在提前上传（snapshot）与截图队列排空（drain）之前——退化网络下这两件
  // 各自挂满预算，也不该延迟会话释放。
  assert.deepEqual(order, ["cleanup", "snapshot", "drain"], "顺序须 cleanup→snapshot→drain，绝不可颠倒");
  assert.equal(code, 0, "cleanup 未失败 → 退出码 0");
});

// 在途窗口兜底（ADR 0028；ADR 0049 决策 5 桌面收尾路径的「等在途 StartBrowserSession」一段）住在桌面接缝的 interrupt 释放里：shutdownSequence 的
// cleanup 就是它。Start 在途时先等一小段、让会话 id 落进待清理集再 Stop；到点仍未返回即发一对 attempted 事件、退出码为 1。
test("桌面 interrupt 释放：Start 在途、等待窗口内返回 → 先等再 Stop，这个会话成对 confirmed（不等就会漏掉它）", async () => {
  const { createDesktopSurface } = await import("./surface-desktop.mjs");
  const trace: string[] = []; const sessionEvents: any[] = [];
  let releaseStart: (() => void) | undefined;
  const core = fakeAgentCore({ trace });
  const lateClient = { send: async (cmd: any) => {
    if (cmd instanceof StartBrowserSessionCommand) await new Promise<void>((r) => { releaseStart = r; });
    return await core.client.send(cmd);
  } };
  const surface = createDesktopSurface(surfaceDeps({ emit: async (e: any) => { sessionEvents.push(e); trace.push(`emit:${e.type}`); } }),
    desktopHooks({}, fakePage, { client: lateClient, settleMs: 200 }));
  const acquiring = surface.acquire().catch(() => undefined);
  await new Promise((r) => setTimeout(r, 5));
  const released = surface.release("interrupt");
  setTimeout(() => releaseStart!(), 20);  // 在等待窗口（200ms）内返回
  const outcome = await released;
  await acquiring;
  assert.deepEqual(trace.slice(0, 4), [`start:${core.names[0]}`, "emit:session_opened", "stop:sess-1", "emit:session_closed"]);
  assert.equal(sessionEvents.find((e) => e.type === "session_closed").release, "confirmed");
  assert.equal(outcome.releaseFailed, false);
});

test("桌面 interrupt 释放：Start 在途、等待窗口内仍未返回 → 一对 attempted（sessionId 为 null、name 是请求名），释放失败（退出码 1）", async () => {
  const { createDesktopSurface } = await import("./surface-desktop.mjs");
  const sessionEvents: any[] = [];
  const core = fakeAgentCore({ startHangs: () => true });
  const surface = createDesktopSurface(surfaceDeps({ emit: async (e: any) => { sessionEvents.push(e); } }),
    desktopHooks({}, fakePage, { client: core.client, settleMs: 20 }));
  void surface.acquire();
  await new Promise((r) => setTimeout(r, 5));
  const outcome = await surface.release("interrupt");
  const name = core.names[0];
  assert.match(name, /^gherkai:20260629T141207Z-a3f9c1:[0-9a-f]{16}:1:features%2Fa\.feature$/);
  assert.deepEqual(sessionEvents, [
    { type: "session_opened", scopeId: SCOPE.id, sessionId: null, name, origin: "attempted" },
    { type: "session_closed", scopeId: SCOPE.id, sessionId: null, name, release: "unconfirmed" },
  ]);
  assert.equal(outcome.releaseFailed, true, "发过 attempted 事件即退出码 1（ADR 0051 决策 5）");
  assert.deepEqual(core.stops, [], "没有拿到会话 id，无从 Stop");
  // 重入（信号与主流程的出口先后调用）不再发第二对
  await surface.release("interrupt");
  assert.equal(sessionEvents.length, 2);
});

test("shutdownSequence: cleanupFailed → 退出码 1（泄漏可观测）", async () => {
  const { shutdownSequence } = await importMod();
  const { deps } = shutdownSpy({ cleanupFailed: true });
  assert.equal(await shutdownSequence(deps), 1, "会话释放失败 → 退出码 1");
});

test("shutdownSequence: reportFile 空窗 → cleanup 照常执行、提前上传跳过", async () => {
  const { shutdownSequence } = await importMod();
  const { order, deps } = shutdownSpy({ reportFile: null });
  await shutdownSequence(deps);
  assert.deepEqual(order, ["cleanup", "drain"],
    "无 reportFile：cleanup 照常执行、interruptSnapshot 内部跳过 snapshot，截图队列照排空");
});


// ---- 截图后台队列的有界排空（drainArtifactQueue，ADR 0042 决策一）----
// 与 interruptSnapshot 结构相同的收尾小函数：排不空只记一行、绝不抛（收尾路径抛会跳过后面的 exit/flush）。
test("shutdownSequence: 排空截图队列排在会话释放之后，且预算有界（计入 grace）", async () => {
  const { shutdownSequence } = await importMod();
  const { deps, drainBudgets, order } = shutdownSpy();
  await shutdownSequence(deps);
  assert.equal(drainBudgets.length, 1, "只排空一次");
  assert.ok(drainBudgets[0] > 0 && drainBudgets[0] <= 10_000,
    `退出路径的排空预算须有界且小（计入 grace），实为 ${drainBudgets[0]}ms`);
  assert.ok(order.indexOf("drain") > order.indexOf("cleanup"));
});

test("shutdownSequence: 预算内没排空 → 一行日志、退出码不受影响", async () => {
  const { shutdownSequence } = await importMod();
  const { deps, logs } = shutdownSpy({ drained: false });
  const code = await shutdownSequence(deps);
  assert.equal(code, 0, "排不空不是会话泄漏，不该改退出码");
  assert.equal(logs.filter((m) => m.includes("截图")).length, 1, "只一行、且是说截图的");
});

test("drainArtifactQueue: 队列已空（drain 返 true）→ 不记日志", async () => {
  const { drainArtifactQueue } = await importMod();
  const logs: string[] = [];
  await drainArtifactQueue({ drain: async () => true, pendingNoun: () => "证据截图" }, 6000, () => false, (m) => logs.push(m));
  assert.deepEqual(logs, []);
});

test("drainArtifactQueue: 排不完的提示按 flushFollows 分两句（会 flush 的才许说『改由收尾统一上传』）", async () => {
  // 两句话承诺的事不同：后面跟着整目录 flush 时剩余字节还会被传上去；提前退出路径不 flush、那些截图就此丢。
  // 调用点声明、函数不猜调用栈——错句就是给使用方一个假承诺（说「改由收尾上传」而其实没人再传）。
  const { drainArtifactQueue } = await importMod();
  const notDrained = { drain: async () => false, pendingNoun: () => "证据截图" };
  const withFlush: string[] = [];
  await drainArtifactQueue(notDrained, 6000, () => true, (m) => withFlush.push(m));
  assert.equal(withFlush.length, 1);
  assert.ok(withFlush[0].includes("剩余的改由收尾统一上传"), `会 flush 的路径该说剩余的由收尾传：${withFlush[0]}`);
  const noFlush: string[] = [];
  await drainArtifactQueue(notDrained, 6000, () => false, (m) => noFlush.push(m));
  assert.equal(noFlush.length, 1);
  assert.ok(noFlush[0].includes("已放弃"), `不 flush 的路径该说已放弃：${noFlush[0]}`);
  assert.ok(!noFlush[0].includes("改由收尾"), "不 flush 的路径不许承诺还有人传");
});

test("drainArtifactQueue: drain 抛（上传器坏了 / 没这个方法）→ 吞掉、只记一行，绝不抛", async () => {
  // 收尾路径上抛就会跳过后面的 process.exit / flush，比丢几张截图严重得多（best-effort 语义）。
  const { drainArtifactQueue } = await importMod();
  const logs: string[] = [];
  await drainArtifactQueue({ drain: async () => { throw new Error("boom"); }, pendingNoun: () => "证据截图" }, 6000, () => false, (m) => logs.push(m));
  assert.equal(logs.length, 1);
  assert.ok(logs[0].includes("boom"));
  assert.ok(logs[0].startsWith("worker: 证据截图收尾上传失败（"), `名词同样取未落定文件的统称（只剩截图时与 Nova 同名）：${logs[0]}`);
  // 上传器连统称也给不出（方法缺失 / 抛出）→ 用泛称，同样只记一行、不抛
  for (const broken of [{ drain: async () => { throw new Error("boom"); } }, {
    drain: async () => { throw new Error("boom"); }, pendingNoun: () => { throw new Error("noun"); },
  }]) {
    const more: string[] = [];
    await drainArtifactQueue(broken as any, 6000, () => false, (m) => more.push(m));
    assert.equal(more.length, 1);
    assert.ok(more[0].startsWith("worker: 产物文件收尾上传失败（") && more[0].includes("boom"), more[0]);
  }
});

test("drainArtifactQueue: 排不完那句的名词取上传器给的未落定文件统称（只剩截图与 Nova 同名，混排用泛称）", async () => {
  // 队列里除截图外还可能排着设备目标的原始控件树与中断释放时的 device-session.json：名词照上传器的统称写，
  // 不把它们一律说成截图（ADR 0039 面一「两引擎措辞一致」条）。两种分句都用同一个名词。
  const { drainArtifactQueue } = await importMod();
  for (const [noun, flush] of [["证据截图", false], ["产物文件", false], ["产物文件", true], ["设备诊断文件", false]] as const) {
    const logs: string[] = [];
    await drainArtifactQueue({ drain: async () => false, pendingNoun: () => noun }, 6000, () => flush, (m) => logs.push(m));
    assert.equal(logs.length, 1);
    assert.ok(logs[0].startsWith(`worker: 部分${noun}未能在收尾预算内传完（`), logs[0]);
  }
});


// ---- makeGuardedCleanup（cleanup 的重入守卫，ADR 0024 终止契约；随桌面实现住在 surface-desktop.mts）----
// 守卫记的是「在途 promise」而非一个布尔：重入者要等在途那次执行完（不可提前返回到「会话其实还没释放」），
// 且丢弃语义那次结束后若仍有未确认释放的会话，final 语义的重入者须再清一次（否则泄漏永不被记账）。
test("makeGuardedCleanup: 在途时重入 → 等在途那次执行完才 resolve，且只清理一次", async () => {
  const { makeGuardedCleanup } = await import("./surface-desktop.mjs");
  let runs = 0;
  let finished = false;
  let release: (() => void) | undefined;
  const guard = makeGuardedCleanup(async () => {
    runs++;
    await new Promise<void>((r) => { release = r; });
    finished = true;
  }, () => false);
  const first = guard.cleanup();
  let reentrantResolved = false;
  const reentrant = guard.cleanup(true).then(() => { reentrantResolved = true; });
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(reentrantResolved, false, "在途未结束前重入者不该 resolve（布尔守卫正是在这里提前返回）");
  assert.equal(finished, false);
  release!();
  await Promise.all([first, reentrant]);
  assert.equal(finished, true, "重入者 resolve 时在途那次已执行完");
  assert.equal(runs, 1, "不重复发 StopBrowserSession");
});

test("makeGuardedCleanup: 在途是丢弃语义、结束后仍有未释放会话 → final 重入者再清一次", async () => {
  const { makeGuardedCleanup } = await import("./surface-desktop.mjs");
  const seen: boolean[] = [];
  let leftovers = true;                       // 丢弃那次没把会话收干净
  let release: (() => void) | undefined;
  const guard = makeGuardedCleanup(async (discardAttempt: boolean) => {
    seen.push(discardAttempt);
    if (discardAttempt) await new Promise<void>((r) => { release = r; });
    else leftovers = false;                   // final 那次收干净
  }, () => leftovers);
  const discard = guard.cleanup(true);
  await new Promise((r) => setTimeout(r, 10));
  const final = guard.cleanup();              // final 语义重入：此刻在途仍是丢弃语义那次
  release!();
  await Promise.all([discard, final]);
  assert.deepEqual(seen, [true, false],
    "丢弃语义那次之后须以 final 语义再清一次——否则 Stop 失败只被当作「本就要丢的会话」、泄漏不可观测");
});

test("makeGuardedCleanup: 在途已把会话全部释放 → final 重入者不再清一次", async () => {
  const { makeGuardedCleanup } = await import("./surface-desktop.mjs");
  let runs = 0;
  const guard = makeGuardedCleanup(async () => { runs++; }, () => false);
  await guard.cleanup(true);
  await guard.cleanup();
  assert.equal(runs, 1, "无遗留会话 → 重入者直接返回，不重复发 Stop");
});

test("makeGuardedCleanup: reset() 忘掉在途记忆 → 可再清一次（建连重试分支）", async () => {
  const { makeGuardedCleanup } = await import("./surface-desktop.mjs");
  const seen: boolean[] = [];
  const guard = makeGuardedCleanup(async (discardAttempt: boolean) => { seen.push(discardAttempt); }, () => false);
  await guard.cleanup(true);
  guard.reset();
  await guard.cleanup(true);
  assert.deepEqual(seen, [true, true], "reset 后下一次 attempt 的部分会话还能再清");
});


// ---- 自述入口（ADR 0036）的 stdout payload 完整性：真实运行子进程 + 真 pipe ----
// **必须真实运行**：截断只发生在「真 pipe + 真 process.exit + 真 tsx 非阻塞 fd 1」的组合里，注 fake sink 的单测
// 看不见它（写法看着都对、绿也照绿）。故这条 spawn 真 worker、喂超 64KB（pipe 缓冲）的 payload，断言 stdout
// 是完整可解析 JSON——护住「写完再退」的机制（见 run-scope.mts writeStdoutFlushed 注释里两种失败写法）。
test("--match-steps: 超 64KB payload 经 pipe 完整送出（ADR 0036，不被 exit 截断）", async () => {
  const items = new Array(2000).fill({ keyword: "Given", text: '"https://en.wikipedia.org/wiki/OpenAI"' });  // 命中内建导航，输出 ≈300KB > 64KB
  // spawn 的是**真入口** bin.mts（ADR 0037 决策 3：进程即 worker、bin 装 loader 后调 main）——
  // 截断只发生在「真 pipe + 真 process.exit + 真 tsx 非阻塞 fd 1」的组合里，故必须走入口那条路。
  const proc = spawn(process.execPath, [path.join(import.meta.dirname, "..", "bin.mts"), "--match-steps"],
    { stdio: ["pipe", "pipe", "pipe"] });
  proc.stdin.end(JSON.stringify(items));
  const out: Buffer[] = [];
  proc.stdout.on("data", (c) => out.push(c));
  const code: number = await new Promise((r) => proc.on("close", r));
  const raw = Buffer.concat(out).toString("utf-8");
  assert.equal(code, 0, `worker 应以退出码 0 结束，stdout ${raw.length} 字符`);
  assert.ok(Buffer.byteLength(raw) > 65536, `payload 须超 pipe 缓冲才有意义，实际 ${Buffer.byteLength(raw)} 字节`);
  const got = JSON.parse(raw);  // 截断时这里抛（rc 仍 0，故只靠退出码守不住）
  assert.equal(got.length, items.length, "逐条命中结果不该丢");
});

test("--match-steps: 真入口按 {keyword, text} 回答四态——Then 后只有地址是 keyword_mismatch、Given 命中内建导航、使用方宽模式与内建导航同时命中是 conflict、keyword 为 null 不核关键字、未命中是 null（ADR 0036、0050 决策 1）", async () => {
  const { ADDRESS_PATTERN } = await import("./deterministic.steps.mjs");
  // 使用方 steps 目录里一条与内建导航撞车的宽模式（经真入口的 GHERKAI_STEPS_DIR 加载，ADR 0037 决策 4）
  const stepsDir = fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-match-conflict-"));
  const wide = String.raw`https?://conflict\.example(?<rest>[^"]*)`;
  fs.writeFileSync(path.join(stepsDir, "wide.mts"),
    `import { deterministic } from "@gherkai/worker-midscene";\ndeterministic(String.raw\`${wide}\`, () => {}, { description: "d", example: "Given https://conflict.example/" });\n`);
  const items = [{ keyword: "Then", text: '"https://x.example/"' }, { keyword: "Given", text: '"https://x.example/"' },
                 { keyword: "Given", text: "https://conflict.example/a" }, { keyword: null, text: '"https://x.example/"' }, { keyword: "When", text: "没有这条" }];
  const proc = spawn(process.execPath, [path.join(import.meta.dirname, "..", "bin.mts"), "--match-steps"],
    { stdio: ["pipe", "pipe", "pipe"], env: { ...process.env, GHERKAI_STEPS_DIR: stepsDir } });
  proc.stdin.end(JSON.stringify(items));
  const out: Buffer[] = []; const err: Buffer[] = [];
  proc.stdout.on("data", (c) => out.push(c)); proc.stderr.on("data", (c) => err.push(c));
  const code: number = await new Promise((r) => proc.on("close", r));
  fs.rmSync(stepsDir, { recursive: true, force: true });
  assert.equal(code, 0, Buffer.concat(err).toString("utf-8"));
  const got = JSON.parse(Buffer.concat(out).toString("utf-8"));
  assert.deepEqual(got[0], { keyword_mismatch: ADDRESS_PATTERN, keywords: ["Given", "When"] });
  assert.equal(got[1].pattern, ADDRESS_PATTERN); assert.equal(typeof got[1].description, "string");
  assert.deepEqual(got[2], { conflict: [ADDRESS_PATTERN, wide] });
  assert.equal(got[3].pattern, ADDRESS_PATTERN);
  assert.equal(got[4], null);
});

test("--match-steps: 输入不合契约（裸字符串数组、缺 keyword 键、不是数组、不是 JSON、不属 JSON 的字面量、不是 UTF-8 的字节）时真入口以 2 退出、stdout 为空，stderr 恰是输入不合形态那一句、没有 fatal 行或堆栈（ADR 0036 决策 4）", async () => {
  // 不设 GHERKAI_STEPS_DIR（workerEnv 不继承它）：stderr 里没有加载 steps 的那一行
  for (const payload of [Buffer.from('["x"]'), Buffer.from('["https://bare.example/"]'),
    Buffer.from('[{"text": "x"}]'), Buffer.from('[{"text": "https://bare.example/"}]'), Buffer.from("{}"),
    Buffer.from("hello"), Buffer.from("not json"), Buffer.from('[{"keyword": "Given", "text": "x", "note": NaN}]'),
    Buffer.concat([Buffer.from('[{"keyword": "Given", "text": "x'), Buffer.from([0xff]), Buffer.from('"}]')])]) {
    assert.deepStrictEqual(await midsceneWorkerExit(["--match-steps"], { stdin: payload }),
      { code: 2, signal: null, stdout: "", stderr: "worker: 匹配查询的输入不合这个 worker 的 worker 协议版本 2 的形态，没有回答。\n" },
      payload.toString("latin1"));
  }
});


// ---- 能力自述 --capabilities（ADR 0036「5.」）：JSON 形状 + min_grace_s 的来路（ADR 0024「引擎自报下限」）----
// **真实运行入口**：组合根消费的就是这条路（spawn worker → 读 stdout 一行 JSON → 拿 min_grace_s 当 grace 下限），
// 且「不建会话、不读 stdin、零费用」只有真实运行才看得见——本测试不喂 stdin、不给 AWS 凭证，照样该以退出码 0 结束。
// 起源码形态的 bin 要有 TS 转译能力：`--import tsx` 传绝对 URL（与 cwd 无关），不靠 Node 原生 type stripping
// （那要 Node ≥22.18，而包只声明 >=22——同 user-steps.test.mts 的真实运行层）。
test("--capabilities: 退出码 0、标准错误为空，标准输出恰是一行自述对象：schema_version 为 2，七键含 targets/deterministic_steps/model_id/session_warmup，min_grace_s 是两条收尾路径各自之和的较大者、当前为 63.5s", async () => {
  // 整份自述与下面写出的对象逐字相等（环境只继承 workerEnv 的几项：不设 MIDSCENE_MODEL_ID 与 GHERKAI_STEPS_DIR，model_id 是缺省的
  // 模型，清单只有脚手架自身的条目，与 Nova 侧对齐）。
  // - 键集恰为七个（ADR 0036「5.」、0049 决策 1、0051 决策 13）：多一个键就意味着自述契约变了（组合根核 schema_version 的前提），
  //   少一个则消费侧读到 undefined；清单并入本对象后不再有独立的清单 flag（同 ADR 被拒方案「每个自述项一个独立 flag」）。
  // - schema_version 是 worker 协议版本 2：match 查询条目改为对象而递增（ADR 0024）；本对象上增键本身不升版（0049 决策 1）。
  // - 测试目标（ADR 0049 决策 1、2）：桌面网页，加 Android 与 iOS 的网页与应用；设备条目带 max_session_s，桌面条目不带。键是协议面的
  //   snake_case（ui_kinds / max_session_s，不是注册面的 uiKinds），与 Nova 侧形状相同，CLI 的契约校验对两侧同一道。
  // - deterministic_steps 是注册表清单（ADR 0036「2.」），内建脚手架的注册副作用只在真进程里发生；脚手架只有内建导航一条（ADR 0020
  //   第 2、3 条）：整句为地址、只接 Given / When。条目的目标由句柄推出（ADR 0050 决策 1）：内建导航有 playwright 句柄与两个
  //   webdriver 条目（网页、应用），即桌面网页加两种设备的网页与应用；原样报出、不与顶层求交（ADR 0049 决策 3）。
  // - model_id 是起 job 时交给 Midscene SDK 的那个模型名（ADR 0036「5.」：doctor 据此显示当前模型；覆盖时跟着变由下面
  //   MIDSCENE_MODEL_ID 那一条核）；session_warmup 为 true（ADR 0051 决策 13）。
  const webAndApp = ["web", "app"];
  const expected = {
    schema_version: 2, engine: "midscene", min_grace_s: 63.5,
    targets: [
      { device: "desktop", ui_kinds: ["web"] },
      { device: "android", ui_kinds: webAndApp, max_session_s: 8880 },
      { device: "ios", ui_kinds: webAndApp, max_session_s: 8880 },
    ],
    deterministic_steps: [{
      pattern: String.raw`^[ \t\r\n\f\v\u00a0\u3000]*(?![^" \t\r\n\f\v\u00a0\u3000]*[.,;:!?)\]}。，、；：！？）】」』〉》］｝〕．…”’〗][ \t\r\n\f\v\u00a0\u3000]*$)(?<q1>"?)(?<url>[A-Za-z][A-Za-z0-9+.\-]*://[^" \t\r\n\f\v\u00a0\u3000]+)(?<q2>")?[ \t\r\n\f\v\u00a0\u3000]*$`,
      description: "内建导航：整句只是一个地址时直接打开它（网页目标只接受 http(s) 地址；应用目标上经 DeepLink 交给被测应用）",
      example: `Given "https://www.wikipedia.org/"`,
      keywords: ["Given", "When"],
      targets: [{ device: "desktop", ui_kinds: ["web"] }, { device: "android", ui_kinds: webAndApp }, { device: "ios", ui_kinds: webAndApp }],
    }],
    model_id: "us.openai.gpt-5.6-terra", session_warmup: true,
  };
  assert.deepStrictEqual(await midsceneWorkerExit(["--capabilities"]),
    { code: 0, signal: null, stdout: JSON.stringify(expected) + "\n", stderr: "" });
  // 自报的两个数由常量算出（改某段预算、下限自动跟着走；见 run-scope.mts minGraceSeconds 注释）：两条收尾路径各自求和、取较大者
  // （ADR 0049 决策 5、ADR 0051 决策 5：一个 job 只走其中一条，不相加）；设备目标的单次会话上限是远程访问会话的硬上限 9000 减 120
  // （ADR 0049 决策 4）。这几句挡的是常量的漂移：某段预算改了而上面写出的 63.5 没有跟着改即失败。63.5 变了意味着 grace 下限变了
  // （ADR 0024 grace 硬约束的红线，且组合根与 task-def stopTimeout 侧的比对结论随之变），要有意识地改；它低于 Fargate 停止宽限的硬上限
  // 120 秒（ADR 0049 决策 5）。
  const { QUEUE_DRAIN_EXIT_MS, MIN_GRACE_MARGIN_MS } = await importMod();
  const { INFLIGHT_SETTLE_MS, STOP_SESSION_BUDGET_MS, BROWSER_CLOSE_BUDGET_MS } = await import("./surface-desktop.mjs");
  const { MAX_SESSION_S, FINALIZE_AWAIT_CREATE_MS, FINALIZE_RECONCILE_MS, FINALIZE_RELEASE_MS } = await import("../device/limits.mjs");
  const { UPLOAD_TIMEOUT_MS } = await import("../lib/artifact-upload.mjs");
  const desktop = (INFLIGHT_SETTLE_MS + STOP_SESSION_BUDGET_MS + BROWSER_CLOSE_BUDGET_MS
    + UPLOAD_TIMEOUT_MS + QUEUE_DRAIN_EXIT_MS + MIN_GRACE_MARGIN_MS) / 1000;
  const device = (FINALIZE_AWAIT_CREATE_MS + FINALIZE_RECONCILE_MS + FINALIZE_RELEASE_MS
    + UPLOAD_TIMEOUT_MS + QUEUE_DRAIN_EXIT_MS + MIN_GRACE_MARGIN_MS) / 1000;
  assert.deepStrictEqual({ desktop, device, max: Math.max(desktop, device), maxSessionS: MAX_SESSION_S },
    { desktop: 31, device: 63.5, max: 63.5, maxSessionS: 8880 });
});


// ---- 删掉的 flag 不留别名：--list-deterministic（ADR 0036 被拒方案「每个自述项一个独立 flag」）----
// **必须真实运行**：「argv 里的某个 flag 不再被任何分支处理 → 掉进 job 模式」是进程 + argv + stdin 层的真实
// 行为，注 fake 的单测照不出（留个别名照样绿）。留了别名就等于保留第二个非 job 入口，run 前置每加一个自述项
// 就多一次 spawn，正是那条被拒方案的坑。stdin 给 /dev/null（stdio ignore）：job 模式读到的空行不是 JSON 对象，
// 建会话前的自检立刻拒绝、不挂在等 stdin 上。
test("--list-deterministic 已删、不留别名：落进 job 模式，stdin 为空时退出码 0，标准输出恰是自检拒绝的那一条 scope_done（没有自述的载荷），标准错误恰是一行诊断", async () => {
  // 还认这个 flag 的 worker 会在标准输出上吐出清单数组或自述对象；落进 job 模式的只写这一条 scope_done
  const told = "交给这个 worker 的 job 不是 JSON 对象，读不出它的 worker 协议版本，这个 worker 是 2，没有执行这个 job。";
  assert.deepStrictEqual(await midsceneWorkerExit(["--list-deterministic"], { stdin: null }), {
    code: 0, signal: null,
    stdout: `{"type":"scope_done","scopeId":"unknown","status":"error","errorType":"precheck_failed","message":"${told}"}\n`,
    stderr: `worker: precheck failed — ${told}\n`,
  });
});


// ---- artifactFlushRoot：非 --no-report 方式 → 解析后的 MIDSCENE_RUN_DIR（--no-report 方式见 no-artifacts.test.mts）----
test("artifactFlushRoot: 常规方式给解析后的 MIDSCENE_RUN_DIR；未设则 undefined（local/无落点 no-op）", async () => {
  const { artifactFlushRoot } = await importMod();
  const prev = process.env.MIDSCENE_RUN_DIR;
  try {
    process.env.MIDSCENE_RUN_DIR = "some/rel/run-dir";
    assert.equal(artifactFlushRoot(), path.resolve("some/rel/run-dir"));
    delete process.env.MIDSCENE_RUN_DIR;
    assert.equal(artifactFlushRoot(), undefined);
  } finally {
    if (prev === undefined) delete process.env.MIDSCENE_RUN_DIR; else process.env.MIDSCENE_RUN_DIR = prev;
  }
});


// ---- 失败 act 的费用照报（ADR 0024「失败的 act 同样带 cost」）：agent 日志里的 usage 不因抛异常消失 ----
test("runStep: aiAct 抛异常 → error 的 step_done 仍带本 step 的 token 增量", async () => {
  const { runStep } = await importMod();
  let totalTokens = 0;
  const agent = {
    aiAct: async () => { totalTokens += 150; throw new Error("AI boom"); },  // 抛之前调用已发生 → 已折进累计
    aiBoolean: async () => true,
    get metrics() { return { totalTokens }; },
  } as any;
  assert.equal(await runStep(await desktopSeam(agent), "sc:0", step("When", '"做事"'), 1, testSink), "error");
  const ev = events().find((e) => e.type === "step_done");
  assert.equal(ev.status, "error");
  assert.deepEqual(ev.cost, { tokens: 150 });  // 曾整块丢掉 → total_tokens 低报
});


// ---- 模型选择（ADR 0044 决策 2/3）：喂 SDK 的家族键 + MIDSCENE_MODEL_ID 覆盖 + 坏配置在启动期就被挡下 ----
// 家族键这条是纯逻辑（sharedAgentOpts 不碰 page/browser），env 那两条**必须真实运行子进程**：MODEL 在模块 import 时定值
// （模块级读 env），同进程里改 process.env 再 import 拿不到新值——「env 真的贯通到自述与 SDK 配置」只有另起
// 一个带 env 的进程才照得出。
test("sharedAgentOpts: modelConfig 喂 SDK 的是 MIDSCENE_MODEL_FAMILY（旧的单一家族硬开关不留）", async () => {
  const savedRegion = process.env.AWS_REGION;
  process.env.AWS_REGION = "us-east-1";  // modelConfig() 会求 region（缺则 fail-loud）
  try {
    const { sharedAgentOpts } = await importMod();
    const { modelFamily, MODEL } = await import("../lib/agentcore-sigv4.mjs");
    const cfg = sharedAgentOpts().modelConfig as Record<string, string>;
    // 家族与模型名同源于 lib/agentcore-sigv4（不在这里写第二份字面量，否则测的只是「没变」而非「同源」）
    assert.equal(cfg.MIDSCENE_MODEL_FAMILY, modelFamily(), "家族得由推断/显式 env 决定");
    assert.equal(cfg.MIDSCENE_MODEL_NAME, MODEL);
    // family 真跟 env 走（不是写死的字面量）：注入一个与默认模型推断值不同的家族，modelConfig 得跟着变
    const savedFamily = process.env.MIDSCENE_MODEL_FAMILY;
    process.env.MIDSCENE_MODEL_FAMILY = "gpt-6";
    try {
      assert.equal((sharedAgentOpts().modelConfig as Record<string, string>).MIDSCENE_MODEL_FAMILY, "gpt-6",
                   "写死家族字面量会让换了模型仍按旧家族驱动（静默劣化）");
    } finally {
      if (savedFamily === undefined) delete process.env.MIDSCENE_MODEL_FAMILY;
      else process.env.MIDSCENE_MODEL_FAMILY = savedFamily;
    }
    // 旧开关只认一个家族（ADR 0044 被拒方案「单一 family 硬编码」）；两者同给还会被 SDK 当双模式冲突。
    assert.ok(!("MIDSCENE_USE_QWEN3_VL" in cfg), `不该再给旧开关：${JSON.stringify(cfg)}`);
  } finally {
    if (savedRegion === undefined) delete process.env.AWS_REGION; else process.env.AWS_REGION = savedRegion;
  }
});

/** 实际运行 bin.mts 的入口，带定制 env（继承当前 env、但把模型那两个键按本条测试的意思显式置好，
 *  免得运行测试的 shell 里已有的覆盖把结论污染）。 */
async function spawnWorker(args: string[], modelEnv: Record<string, string | undefined>) {
  const env: Record<string, string | undefined> = { ...process.env, ...modelEnv };
  for (const [k, v] of Object.entries(modelEnv)) if (v === undefined) delete env[k];
  const proc = spawn(process.execPath, [
    "--import", import.meta.resolve("tsx"), path.join(import.meta.dirname, "..", "bin.mts"), ...args,
  ], { stdio: ["ignore", "pipe", "pipe"], env: env as NodeJS.ProcessEnv });
  const out: Buffer[] = []; const err: Buffer[] = [];
  proc.stdout.on("data", (c) => out.push(c));
  proc.stderr.on("data", (c) => err.push(c));
  const code: number = await new Promise((r) => proc.on("close", r));
  return { code, out: Buffer.concat(out).toString("utf-8"), err: Buffer.concat(err).toString("utf-8") };
}

test("--capabilities: MIDSCENE_MODEL_ID 覆盖时自报的 model_id 跟着变（ADR 0044 决策 2 的覆盖项真生效）", async () => {
  const { DEFAULT_MODEL } = await import("../lib/agentcore-sigv4.mjs");
  const override = "us.openai.gpt-6-astra";  // inference profile 形态，且家族推得出（否则会被启动期校验挡下）
  const { code, out, err } = await spawnWorker(["--capabilities"],
    { MIDSCENE_MODEL_ID: override, MIDSCENE_MODEL_FAMILY: undefined });
  assert.equal(code, 0, `应以退出码 0 结束，stderr=${err}`);
  const got = JSON.parse(out);
  assert.equal(got.model_id, override, "自报得反映 env 覆盖——doctor 正是拿这个键显示当前用哪个模型");
  assert.notEqual(got.model_id, DEFAULT_MODEL, "覆盖了还等于默认，说明这个覆盖项其实没接上");
});

// 加载钩子在 tsx 转译之前改写 lib/job-source.mts 的源码，把协议版本常量换成哨兵值：钩子先于 tsx 注册，链上排在 tsx 之后，
// 收到的是读出的原始源码。声明的写法不限于 `= 2;`（带类型标注、`2 as const` 这类等价写法同样认得），整条声明换成哨兵值；声明不是
// 恰好一处时钩子抛错，子进程以非零退出码结束，用例随之失败。
const PROTOCOL_SENTINEL_HOOK = `
let target; let value;
export function initialize(data) { target = data.target; value = data.value; }
export async function load(url, context, next) {
  const result = await next(url, context);
  if (url.split("?")[0] !== target) return result;
  const source = typeof result.source === "string" ? result.source : Buffer.from(result.source).toString("utf8");
  const pattern = /export const WORKER_PROTOCOL_VERSION\\b[^=]*=[^;]*;/g;
  const hits = source.match(pattern) ?? [];
  if (hits.length !== 1) throw new Error("expected exactly one WORKER_PROTOCOL_VERSION declaration, found " + hits.length);
  return { ...result, source: source.replace(pattern, "export const WORKER_PROTOCOL_VERSION = " + value + ";") };
}
`;

/** 协议版本常量换成哨兵值之后，以 args 启动真实的 worker 子进程（stdin 为 null 时不接）。 */
async function spawnWithProtocolSentinel(sentinel: number, args: string[], stdin: Buffer | null): Promise<{ code: number | null; out: string; err: string }> {
  // 子进程按真实路径加载模块（/tmp 这类经符号链接的目录在 URL 里是解析之后的路径），钩子按同一写法比对
  const target = pathToFileURL(fs.realpathSync(fileURLToPath(new URL("../lib/job-source.mts", import.meta.url)))).href;
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-protocol-sentinel-"));
  try {
    const hook = path.join(dir, "sentinel-hook.mjs");
    fs.writeFileSync(hook, PROTOCOL_SENTINEL_HOOK);
    const reg = path.join(dir, "sentinel-register.mjs");
    fs.writeFileSync(reg, [
      'import { register } from "node:module";',
      `register(${JSON.stringify(pathToFileURL(hook).href)}, { data: { target: ${JSON.stringify(target)}, value: ${sentinel} } });`,
    ].join("\n"));
    const proc = spawn(process.execPath, [
      "--import", pathToFileURL(reg).href, "--import", import.meta.resolve("tsx"),
      path.join(import.meta.dirname, "..", "bin.mts"), ...args,
    ], { stdio: [stdin === null ? "ignore" : "pipe", "pipe", "pipe"],
         env: Object.fromEntries(Object.entries(process.env).filter(([k]) => k !== "GHERKAI_STEPS_DIR")) });
    const out: Buffer[] = []; const err: Buffer[] = [];
    proc.stdout!.on("data", (c) => out.push(c));
    proc.stderr!.on("data", (c) => err.push(c));
    if (stdin !== null) proc.stdin!.end(stdin);
    const code: number | null = await new Promise((r) => proc.on("close", r));
    return { code, out: Buffer.concat(out).toString("utf-8"), err: Buffer.concat(err).toString("utf-8") };
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

test("--capabilities: schema_version 取自 lib/job-source 的 WORKER_PROTOCOL_VERSION——常量换成哨兵值，自述跟着变", async () => {
  const { WORKER_PROTOCOL_VERSION } = await import("../lib/job-source.mjs");
  const sentinel = WORKER_PROTOCOL_VERSION + 5;
  const { code, out, err } = await spawnWithProtocolSentinel(sentinel, ["--capabilities"], null);
  assert.equal(code, 0, `应以退出码 0 结束，stderr=${err}`);
  assert.equal(JSON.parse(out).schema_version, sentinel);
});

test("--match-steps: 拒绝那一句里的协议版本取自 lib/job-source 的 WORKER_PROTOCOL_VERSION——常量换成哨兵值，拒绝句里的号跟着变", async () => {
  // 常量换成 7、stdin 是 {}：以 2 退出，标准输出为空，标准错误恰是写着协议版本 7 的那一句。只在现值下比相等，拒绝句写的是常量还是
  // 字面量都一样通过；常量升号之后，写成字面量的那一句会说错这个 worker 的协议版本
  assert.deepStrictEqual(await spawnWithProtocolSentinel(7, ["--match-steps"], Buffer.from("{}")),
    { code: 2, out: "", err: "worker: 匹配查询的输入不合这个 worker 的 worker 协议版本 7 的形态，没有回答。\n" });
});

test("模型家族推不出 → worker 启动期即非零退出，连自述入口都被挡下（不等到建了云端浏览器会话才失败）", async () => {
  const { code, out, err } = await spawnWorker(["--capabilities"],
    { MIDSCENE_MODEL_ID: "nonexistent.model-x", MIDSCENE_MODEL_FAMILY: undefined });
  assert.notEqual(code, 0, `坏配置该被拒，stdout=${out}`);
  assert.match(err, /MIDSCENE_MODEL_FAMILY/, `诊断得点名怎么办：${err}`);
  // stdout 无 JSON 载荷，说明校验真的排在入口分派之前（挪到建连时这里会照出一个完整自述对象、rc 也回 0）。
  assert.equal(/[{[]/.test(out), false, `stdout 不该有 JSON 载荷：${out}`);
});

// 重规划上限覆盖键的启动期校验（ADR 0044 决策 2）：非法值在读 job 之后、建界面接缝之前即报错，桌面 job 同样校验（只有设备把
// 取值经构造项传给 SDK）。子进程与宿主隔离：不继承宿主的 AWS 凭证与配置，凭证给假值、AWS 端点指向本机一个已关闭的端口——
// 校验若排到了建会话之后，请求也只会在本机被拒绝（按建连重试耗尽以退出码 80 结束），不产生任何 AWS 调用。
test("MIDSCENE_REPLANNING_CYCLE_LIMIT 非法 → 读 job 之后、建会话之前即以退出码 1 结束并点名该键，不发任何事件（桌面 job 同样校验）", { timeout: 120_000 }, async () => {
  const net = await import("node:net");
  const server = net.createServer();
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address() as import("node:net").AddressInfo;
  await new Promise<void>((resolve) => server.close(() => resolve()));
  const fixture = path.resolve(import.meta.dirname, "..", "..", "..", "fixtures", "job-lines.json");
  const job = { ...JSON.parse(fs.readFileSync(fixture, "utf-8")).jobs.desktop, engine: "midscene" };
  assert.equal(job.target.device, "desktop");
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-replanning-limit-"));
  try {
    const env: Record<string, string> = {};
    for (const k of ["PATH", "TMPDIR", "LANG", "LC_ALL"]) if (process.env[k] !== undefined) env[k] = process.env[k]!;
    Object.assign(env, {
      HOME: dir,
      AWS_CONFIG_FILE: path.join(dir, "aws-config-absent"),
      AWS_SHARED_CREDENTIALS_FILE: path.join(dir, "aws-credentials-absent"),
      AWS_EC2_METADATA_DISABLED: "true",
      AWS_REGION: "us-east-1",
      AWS_ACCESS_KEY_ID: "test-access-key",
      AWS_SECRET_ACCESS_KEY: "test-secret-key",
      AWS_ENDPOINT_URL: `http://127.0.0.1:${port}`,
      MIDSCENE_RUN_DIR: path.join(dir, "midscene-run"),
      RUN_ID: "20260629T141207Z-a3f9c1",  // 缺了它桌面接缝在构造期就会报错，这条断言就分不清是哪一项挡下的
      MIDSCENE_REPLANNING_CYCLE_LIMIT: "0",
    });
    const proc = spawn(process.execPath, ["--import", import.meta.resolve("tsx"), path.join(import.meta.dirname, "..", "bin.mts")],
      { env, cwd: dir, stdio: ["pipe", "pipe", "pipe"] });
    const out: Buffer[] = []; const err: Buffer[] = [];
    proc.stdout.on("data", (c) => out.push(c));
    proc.stderr.on("data", (c) => err.push(c));
    const code: number = await new Promise((resolve) => {
      proc.on("close", resolve);
      proc.stdin.end(JSON.stringify(job) + "\n");
    });
    const stdout = Buffer.concat(out).toString("utf-8");
    const stderr = Buffer.concat(err).toString("utf-8");
    // 1 是启动失败的退出码；校验没有生效时 job 会走进桌面建连，在本机被拒后以 80 结束
    assert.equal(code, 1, stderr.slice(-1500));
    assert.match(stderr, /MIDSCENE_REPLANNING_CYCLE_LIMIT/, `诊断得点名该键：${stderr}`);
    // 没有 EVENTS_FD 时事件写 stdout：一条事件都没有，说明 scope_started 与会话事件都还没发生
    assert.equal(/"type"\s*:/.test(stdout), false, `不该发出任何协议事件：${stdout}`);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("runStep: 命中只有 webdriver 句柄的 step → 桌面路径不调用任何 handler、走 AI 分支、不记 error；带多行参数也照样交给 AI（ADR 0050 决策 1；0049 决策 9）", async () => {
  const { runStep } = await importMod();
  const { deterministic, _snapshot, _restore, match } = await import("./deterministic.mjs");
  const saved = _snapshot();  // 只还原本用例注册的条目，不清掉内建导航
  let called = 0;
  deterministic("设备专用 (?<x>.+)", { webdriver: { uiKinds: ["app"], devices: ["android"], handler: () => { called += 1; } } },
    { description: "测试：只有设备句柄", example: "When 设备专用 x" });
  try {
    assert.ok(match("设备专用 x"), "文本确实命中这条模式");
    const { agent, calls } = fakeAgent();
    assert.equal(await runStep(await desktopSeam(agent), "sc:0", step("When", "设备专用 x"), 1, testSink), "passed");
    assert.deepEqual(calls, ["aiAct"]);  // 走了 AI
    assert.equal(called, 0);  // 没把 page 喂给 webdriver handler
    assert.equal(events().filter((e) => e.type === "step_done").at(-1).status, "passed");
    // 多行参数的检查只对「当前目标上有句柄」的命中生效：没有句柄的命中走 AI，参数随指令一起交给 AI、不记「不接受多行参数」
    const instructions: string[] = [];
    const capturing = { aiAct: async (instr: string) => { instructions.push(instr); }, aiBoolean: async () => true } as any;
    const withDoc = { ...step("When", "设备专用 y"), argument: { kind: "docString", content: "多行正文" } };
    assert.equal(await runStep(await desktopSeam(capturing), "sc:0", withDoc, 1, testSink), "passed");
    assert.equal(instructions.length, 1);
    assert.match(instructions[0], /多行正文/);
    assert.equal(called, 0);
  } finally {
    _restore(saved);
  }
});


// ---- exitAfterFailure：主流程 try 块抛出后的统一出口（ADR 0051 决策 13 / 5、ADR 0028、ADR 0024 释放优先）----

function exitDeps(overrides: Partial<import("./run-scope.mjs").FailureExitDeps> & { trace: string[]; failed?: boolean; events?: Record<string, unknown>[] }) {
  const { trace, failed = false, events, ...rest } = overrides;
  let f = false;  // cleanupFailed 只在 cleanup 之后才有值：桩模拟这一副作用，提前取值的实现会读到 false 而测红
  return {
    cleanup: async () => { trace.push("cleanup"); f = failed; },
    drain: async () => { trace.push("drain"); },
    cleanupFailed: () => f,
    networkExhausted: false,
    scopeId: "s",
    sessionId: "sess-1",
    emit: async (ev: Record<string, unknown>) => { trace.push(`emit:${String(ev.type)}`); events?.push(ev); },
    logFn: () => {},
    ...rest,
  };
}

test("exitAfterFailure：预热失败 → 先释放会话、再排空队列、再发 scope_done{error, 归因, sessionId}，退出码 0", async () => {
  const { exitAfterFailure, ScopeTerminationError } = await importMod();
  const { WARMUP_DENIED_MESSAGE } = await import("../lib/tunnel-warmup.mjs");
  const trace: string[] = []; const events: Record<string, unknown>[] = [];
  const rc = await exitAfterFailure(new ScopeTerminationError({ errorType: "precheck_failed", message: WARMUP_DENIED_MESSAGE }), exitDeps({ trace, events } as any));
  assert.equal(rc, 0);
  assert.deepEqual(trace, ["cleanup", "drain", "emit:scope_done"]);  // 释放先于事件（ADR 0051 决策 5）
  assert.deepEqual(events, [{ type: "scope_done", scopeId: "s", sessionId: "sess-1", status: "error", errorType: "precheck_failed", message: WARMUP_DENIED_MESSAGE }]);
});

test("exitAfterFailure：预热失败且释放会话失败 → scope_done 照发（归因不被吞）、退出码 1；不是 fatal、不是 80", async () => {
  const { exitAfterFailure, ScopeTerminationError } = await importMod();
  const trace: string[] = []; const events: Record<string, unknown>[] = [];
  const rc = await exitAfterFailure(new ScopeTerminationError({ errorType: "engine_error", message: "m" }), exitDeps({ trace, events, failed: true, networkExhausted: true } as any));
  assert.equal(rc, 1);
  assert.deepEqual(trace, ["cleanup", "drain", "emit:scope_done"]);
  assert.equal(events[0].errorType, "engine_error");
});

test("exitAfterFailure：建连重试耗尽且会话已释放 → 80 不发事件；释放失败时改为重抛（泄漏优先）；其它异常原样重抛——重抛前同样先释放、再排空", async () => {
  const { exitAfterFailure } = await importMod();
  const trace: string[] = [];
  assert.equal(await exitAfterFailure(new Error("ECONNRESET"), exitDeps({ trace, networkExhausted: true } as any)), 80);
  assert.deepEqual(trace, ["cleanup", "drain"]);
  const boom = new Error("ECONNRESET"); const trace2: string[] = [];
  await assert.rejects(exitAfterFailure(boom, exitDeps({ trace: trace2, networkExhausted: true, failed: true } as any)), (e) => e === boom);
  assert.deepEqual(trace2, ["cleanup", "drain"]);
  const other = new TypeError("x"); const trace3: string[] = [];
  await assert.rejects(exitAfterFailure(other, exitDeps({ trace: trace3 } as any)), (e) => e === other);
  assert.deepEqual(trace3, ["cleanup", "drain"]);
});


// ======== 界面接缝之上的主流程（ADR 0052 决策 2；ADR 0051 决策 4、5）========
// 以下几组锁住 runStep 的固定七步、scope 级出口的事件序列与退出码、桌面会话事件的配对，以及原先只靠真实执行才看得见的 main 级
// 次序（建连重试与网络专用退出码、释放先于中断兜底提前上传、释放先于 scope_done、scope_done 先于排空）。runScope 是 main 去掉
// 进程 I/O 的那一层：事件出口、上传器、接缝工厂、信号挂载与退出都经 ScopeIo 注入。

/** 记录调用序列的假上传器：只实现 runScope 与 evidence 用到的方法。 */
function fakeUploader(trace: string[]): any {
  return {
    snapshotReport: async () => { trace.push("snapshotReport"); },
    drain: async (ms: number) => { trace.push(`drain:${ms}`); return true; },
    pendingNoun: () => "证据截图",
    flushAndCleanup: async () => { trace.push("flush"); },
    toReportRef: async (p: string) => `file://${p}`,
    refFor: (p: string) => `file://${p}`,
    enqueue: (paths: string[]) => { trace.push(`enqueue:${paths.map((p) => path.basename(p)).join(",")}`); },
    snapshotLogs: async () => {},
  };
}

/** runScope 的注入面。events 收全部事件（含接缝经 io.emit 发的会话事件），trace 同时记事件类型与上传器调用的先后。 */
function scopeIo(createSurface: (deps: any) => Promise<any>, over: Record<string, unknown> = {}) {
  const trace: string[] = [];
  const events: any[] = [];
  let handler: (() => void) | undefined;
  let exited: number | undefined;
  const io = {
    emit: async (e: any) => { events.push(e); trace.push(`emit:${e.type}`); },
    uploader: fakeUploader(trace),
    warmupUrl: null as string | null,
    createSurface,
    installSignalHandler: (h: () => void) => { handler = h; },
    exit: (code: number) => { exited = code; trace.push(`exit:${code}`); },
    ...over,
  };
  return { io, trace, events, signal: () => handler!(), exited: () => exited };
}

function aJob(scenarios: Array<{ id: string; steps: any[] }>, target: { device: string; uiKind: string } = DESKTOP): any {
  return {
    schemaVersion: 2, scope: SCOPE, engine: "midscene", assertionVotes: 1, timeoutS: null, target, deviceRequest: null,
    scenarios: scenarios.map((sc) => ({ name: sc.id, ...sc })),
  };
}

/** 可选阻塞的假 agent：aiAct 走 gate（给了就等它放行），destroy 记一笔。 */
function scopeAgent(opts: { gate?: Promise<void>; reportFile?: string; trace?: string[] } = {}): any {
  return {
    reportFile: opts.reportFile,
    aiAct: async () => { opts.trace?.push("aiAct"); if (opts.gate) await opts.gate; },
    aiBoolean: async () => true,
    destroy: async () => { opts.trace?.push("destroy"); },
  };
}

const types = (events: any[]) => events.map((e) => e.type);

// ---- step 顺序契约（ADR 0052 决策 2 的七步；记录调用序列的假接缝）----

/** 记录调用序列的假接缝（设备形态：快照带 step_kind）。over 覆盖个别成员以制造失败。 */
function recordingSurface(trace: string[], over: Record<string, unknown> = {}): any {
  return {
    acquire: async () => ({ ready: true, agent: scopeAgent({ trace }), sessionId: "arn:s1" }),
    warmup: async () => null,
    sessionId: () => "arn:s1",
    preScenarioCheck: async () => { trace.push("preScenarioCheck"); return null; },
    preStep: async () => { trace.push("preStep"); return null; },
    bindHandler: (selected: any) => {
      trace.push("bindHandler");
      return async (groups: Record<string, string>) => { trace.push("handler"); await selected.fn({}, groups); };
    },
    execute: async (run: (s: AbortSignal) => Promise<unknown>) => {
      trace.push("execute");
      try { return await run(new AbortController().signal); } finally { trace.push("execute:end"); }
    },
    navigate: async () => { trace.push("navigate"); },
    readAddress: async (f: any) => { trace.push(`readAddress:${f.kind}:${f.status}`); return { url: null, url_missing: "no_web_context" }; },
    restore: async (t: any) => { trace.push(`restore:${t.status}`); return null; },
    snapshot: async (f: any, address: any) => {
      trace.push(`snapshot:${f.kind}:${f.status}`);
      return { snapshot: { url: address?.url ?? null, url_missing: address?.url_missing ?? "error", step_kind: f.kind }, failure: null };
    },
    release: async (mode: string) => { trace.push(`release:${mode}`); return { releaseFailed: false, reportRefs: [] }; },
    ...over,
  };
}

const ANDROID_WEB = { device: "android", uiKind: "web" };

function evidenceHook(trace: string[]): any {
  return { runDir: fs.mkdtempSync(path.join(os.tmpdir(), "seam-ev-")), scopeId: SCOPE.id, uploader: fakeUploader(trace), logFn: () => {} };
}

/** 设备形态的接缝对象与收集 step 事件的出口；事件也进 trace，便于断言与接缝调用的先后。 */
function deviceSeam(trace: string[], over: Record<string, unknown> = {}, agent: any = scopeAgent({ trace })) {
  const events: any[] = [];
  const sink = { emit: async (e: any) => { events.push(e); trace.push(`emit:${e.type}`); } };
  return { seam: { surface: recordingSurface(trace, over), agent, target: ANDROID_WEB, sessionLost: null, finalizing: () => false } as any, sink, events };
}

test("step 顺序：step_started → step 前核对 → 执行窗口 → 读地址（暂定判定）→ 复原 → 快照（最终判定）→ evidence → step_done → 入队", async () => {
  const { runStep } = await importMod();
  const trace: string[] = [];
  const { seam, sink, events } = deviceSeam(trace, {
    snapshot: async (f: any) => {
      trace.push(`snapshot:${f.kind}:${f.status}`);
      const p = path.join(os.tmpdir(), "page-source-0.xml");
      return { snapshot: { url: null, url_missing: "no_web_context", step_kind: f.kind, controls: null, controls_missing: "error",
        page_source_path: p, page_source_truncated: false }, failure: null };
    },
  }, { ...scopeAgent(), aiAct: async () => { trace.push("aiAct"); throw new Error("AI boom"); } });
  assert.equal(await runStep(seam, "sc:0", step("When", '"点一下"'), 1, sink, evidenceHook(trace)), "error");
  assert.deepEqual(trace, [
    "emit:step_started", "preStep", "execute", "aiAct", "execute:end",
    "readAddress:ai:error", "restore:error", "snapshot:ai:error", "emit:step_done", "enqueue:page-source-0.xml",
  ]);
  const done = events.find((e) => e.type === "step_done");
  assert.equal(done.reportRefs[0].kind, "evidence", "设备 AI step 的 evidence 随 step_done 走");
});

test("进入终结之后的 evidence 产出（ADR 0051 决策 5「进入终结之后主流程让位」②）：在途 step 返回时已进入终结 → 不产 evidence、不入队；evidence.json 上传在途时进入终结 → 不入队", async () => {
  const { runStep } = await importMod();
  const pageSource = {
    snapshot: async (f: any) => ({ snapshot: { url: null, url_missing: "no_web_context", step_kind: f.kind, controls: null, controls_missing: "error",
      page_source_path: path.join(os.tmpdir(), "page-source-0.xml"), page_source_truncated: false }, failure: null }),
  };
  // ① act 在途时进入终结
  {
    const trace: string[] = [];
    let finalizing = false;
    const { seam, sink, events } = deviceSeam(trace, pageSource, { ...scopeAgent(), aiAct: async () => { finalizing = true; throw new Error("finalizing"); } });
    seam.finalizing = () => finalizing;
    const hook = evidenceHook(trace);
    assert.equal(await runStep(seam, "sc:0", step("When", '"点一下"'), 1, sink, hook), "error");
    assert.ok(!trace.some((t) => t.startsWith("enqueue:")), trace.join(" "));
    assert.equal(events.find((e) => e.type === "step_done").reportRefs, undefined, "evidence 不再产出");
    assert.deepEqual(fs.readdirSync(hook.runDir), [], "evidence.json 不写出");
  }
  // ② evidence.json 的即时上传在途时进入终结：这份 evidence 照常产出，截图与原始控件树不再入队
  {
    const trace: string[] = [];
    let finalizing = false;
    const { seam, sink, events } = deviceSeam(trace, pageSource, { ...scopeAgent(), aiAct: async () => { throw new Error("AI boom"); } });
    seam.finalizing = () => finalizing;
    const hook = evidenceHook(trace);
    hook.uploader.toReportRef = async (p: string) => { finalizing = true; return `file://${p}`; };
    assert.equal(await runStep(seam, "sc:0", step("When", '"点一下"'), 1, sink, hook), "error");
    assert.equal(events.find((e) => e.type === "step_done").reportRefs[0].kind, "evidence");
    assert.ok(!trace.some((t) => t.startsWith("enqueue:")), trace.join(" "));
  }
});

test("AI 断言未过的说明超出事件的上限（ADR 0024「单条事件的大小」）：产 evidence 之前截断，evidence.json 的说明与 step_done 的一致；完整说明只写一行日志", async () => {
  const { runStep } = await importMod();
  const { MESSAGE_MAX_BYTES } = await import("../lib/event-bounds.mjs");
  const { EventSink } = await import("../lib/event-sink.mjs");
  const trace: string[] = [];
  const { seam } = deviceSeam(trace, {}, { ...scopeAgent(), aiBoolean: async () => false });
  const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "bound-ev-")), "events.jsonl");
  const saved = process.env.EVENTS_FD;
  process.env.EVENTS_FD = String(fs.openSync(file, "w+"));
  const sinkLines: string[] = [];
  const real = EventSink.fromEnv((m) => { sinkLines.push(m); });
  const text = '"页面显示' + "很长的断言".repeat(1000) + '"';
  const lines: string[] = [];
  const write = process.stderr.write;
  (process.stderr as any).write = (chunk: unknown) => { lines.push(String(chunk)); return true; };
  try {
    const sink = { emit: (e: unknown) => real.emit(e as Record<string, unknown>) };
    assert.equal(await runStep(seam, "sc:0", step("Then", text), 1, sink, evidenceHook(trace)), "failed");
  } finally {
    process.stderr.write = write;
    if (saved === undefined) delete process.env.EVENTS_FD; else process.env.EVENTS_FD = saved;
  }
  const done = fs.readFileSync(file, "utf-8").trim().split("\n").map((l) => JSON.parse(l)).find((e) => e.type === "step_done");
  assert.ok(Buffer.byteLength(done.message, "utf-8") <= MESSAGE_MAX_BYTES, String(Buffer.byteLength(done.message, "utf-8")));
  assert.ok(done.message.startsWith("AI 断言未过多数票（0/1）："));
  const ref = done.reportRefs.find((r: any) => r.kind === "evidence").ref as string;
  assert.equal(JSON.parse(fs.readFileSync(ref.slice("file://".length), "utf-8")).message, done.message);
  const full = lines.filter((l) => l.includes("完整说明："));
  assert.equal(full.length, 1, "runStep 截断时写一行");
  assert.ok(full[0].trimEnd().endsWith(text));
  assert.deepEqual(sinkLines, [], "事件出口收到的说明已在上限之内，不重复写");
});

test("复原失败时接缝把超长的原说明拼进新说明：截断排在复原的改判之后，evidence.json 的说明与 step_done 的一致，完整说明只写一次日志", async () => {
  const { runStep } = await importMod();
  const { MESSAGE_MAX_BYTES } = await import("../lib/event-bounds.mjs");
  const { EventSink } = await import("../lib/event-sink.mjs");
  const { restoreFailedMessage } = await import("../device/surface.mjs");
  const trace: string[] = [];
  const { seam } = deviceSeam(trace, {
    restore: async (t: any) => { trace.push(`restore:${t.status}`); return { errorType: "engine_error", message: restoreFailedMessage(t) }; },
  });
  const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "bound-ev-")), "events.jsonl");
  const saved = process.env.EVENTS_FD;
  process.env.EVENTS_FD = String(fs.openSync(file, "w+"));
  const sinkLines: string[] = [];
  const real = EventSink.fromEnv((m) => { sinkLines.push(m); });
  // 确定性 step（内建导航）带多行参数即记 error，说明里带整句 step 原文
  const withArg = { ...step("Given", '"https://example.com/' + "a".repeat(9000) + '"'), argument: { kind: "docString", content: "x" } };
  const lines: string[] = [];
  const write = process.stderr.write;
  (process.stderr as any).write = (chunk: unknown) => { lines.push(String(chunk)); return true; };
  try {
    const sink = { emit: (e: unknown) => real.emit(e as Record<string, unknown>) };
    assert.equal(await runStep(seam, "sc:0", withArg, 1, sink, evidenceHook(trace)), "error");
  } finally {
    process.stderr.write = write;
    if (saved === undefined) delete process.env.EVENTS_FD; else process.env.EVENTS_FD = saved;
  }
  assert.ok(trace.includes("restore:error"), trace.join(" "));
  const done = fs.readFileSync(file, "utf-8").trim().split("\n").map((l) => JSON.parse(l)).find((e) => e.type === "step_done");
  assert.match(done.message, /^确定性 step 不接受多行参数/);
  assert.ok(Buffer.byteLength(done.message, "utf-8") <= MESSAGE_MAX_BYTES, String(Buffer.byteLength(done.message, "utf-8")));
  const ref = done.reportRefs.find((r: any) => r.kind === "evidence").ref as string;
  assert.equal(JSON.parse(fs.readFileSync(ref.slice("file://".length), "utf-8")).message, done.message);
  const full = [...lines, ...sinkLines].filter((l) => l.includes("完整说明："));
  assert.equal(full.length, 1, "完整说明只写一次");
  assert.ok(full[0].trimEnd().endsWith("之后未能切回原生界面，后续 step 的截图坐标会错位"), "写下的是复原改判之后的完整说明");
});

test("step 顺序：没有 evidence 落点时不读地址、不采快照（只有核对、执行与复原）", async () => {
  const { runStep } = await importMod();
  const trace: string[] = [];
  const { seam, sink } = deviceSeam(trace);
  assert.equal(await runStep(seam, "sc:0", step("When", '"点一下"'), 1, sink), "passed");
  assert.deepEqual(trace, ["emit:step_started", "preStep", "execute", "aiAct", "execute:end", "restore:passed", "emit:step_done"]);
});

test("step 前核对失败（AI step）→ 本 step 记 error（类别与消息取返回值），不调 AI；复原与快照照常执行，evidence 照产并引用已写盘的原始控件树", async () => {
  const { runStep } = await importMod();
  const trace: string[] = [];
  const pageSource = path.join(os.tmpdir(), "page-source-0.xml");
  const { seam, sink, events } = deviceSeam(trace, {
    preStep: async () => { trace.push("preStep"); return { errorType: "engine_error", message: "未能切回原生界面" }; },
    snapshot: async (f: any) => {
      trace.push(`snapshot:${f.kind}:${f.status}`);
      return { snapshot: { url: null, url_missing: "no_web_context", step_kind: f.kind, controls: null, controls_missing: "error",
        page_source_path: pageSource, page_source_truncated: false }, failure: null };
    },
  });
  assert.equal(await runStep(seam, "sc:0", step("When", '"点一下"'), 1, sink, evidenceHook(trace)), "error");
  assert.ok(!trace.includes("execute") && !trace.includes("aiAct"), trace.join(" "));
  assert.deepEqual(trace, ["emit:step_started", "preStep", "readAddress:ai:error", "restore:error", "snapshot:ai:error",
    "emit:step_done", "enqueue:page-source-0.xml"]);
  const done = events.find((e) => e.type === "step_done");
  assert.equal(done.errorType, "engine_error"); assert.equal(done.message, "未能切回原生界面");
  // 设备上 AI step 一律产 evidence（ADR 0052 决策 2 第 4 步），没调 AI 时 acts 为空数组
  assert.equal(done.reportRefs?.[0]?.kind, "evidence", "设备 AI step 在 step 前核对失败时同样产 evidence");
  const doc = JSON.parse(fs.readFileSync(new URL(done.reportRefs[0].ref), "utf-8"));
  assert.equal(doc.step_kind, "ai"); assert.equal(doc.status, "error"); assert.deepEqual(doc.acts, []);
  assert.equal(doc.page_source, `file://${pageSource}`, "已写盘的原始控件树被 evidence 引用");
});

test("step 前核对失败（确定性 step）→ 不取句柄、不调 handler，记 error / engine_error", async () => {
  const { runStep } = await importMod();
  const { deterministic, _snapshot, _restore } = await import("./deterministic.mjs");
  const saved = _snapshot();
  let called = 0;
  deterministic("点确定", { webdriver: { uiKinds: ["web"], handler: () => { called += 1; } } },
    { description: "测试：step 前核对失败", example: "When 点确定" });
  try {
    const trace: string[] = [];
    const { seam, sink, events } = deviceSeam(trace, {
      preStep: async () => { trace.push("preStep"); return { errorType: "engine_error", message: "未能切回原生界面" }; },
    });
    assert.equal(await runStep(seam, "sc:0", step("When", "点确定"), 1, sink), "error");
    assert.ok(!trace.includes("bindHandler") && !trace.includes("execute") && !trace.includes("handler"), trace.join(" "));
    assert.equal(called, 0);
    const done = events.find((e) => e.type === "step_done");
    assert.deepEqual([done.status, done.errorType, done.message], ["error", "engine_error", "未能切回原生界面"]);
  } finally {
    _restore(saved);
  }
});

test("复原失败 → 最终判定改 error、类别与消息取返回值；快照收到的是最终判定、读地址收到的是暂定判定", async () => {
  const { runStep } = await importMod();
  const trace: string[] = [];
  const restoreMessage = "原判定为 passed；之后未能切回原生界面，后续 step 的截图坐标会错位";
  const { seam, sink, events } = deviceSeam(trace, {
    restore: async (t: any) => { trace.push(`restore:${t.status}`); return { errorType: "engine_error", message: restoreMessage }; },
  });
  assert.equal(await runStep(seam, "sc:0", step("When", '"点一下"'), 1, sink, evidenceHook(trace)), "error");
  assert.ok(trace.includes("readAddress:ai:passed") && trace.includes("restore:passed") && trace.includes("snapshot:ai:error"), trace.join(" "));
  const done = events.find((e) => e.type === "step_done");
  assert.equal(done.status, "error"); assert.equal(done.errorType, "engine_error"); assert.equal(done.message, restoreMessage);
});

test("结果未知（执行窗口以带标记的异常拒绝）→ engine_error、消息是标记里的整句，不进瞬时网络判定；复原收到这句作暂定消息", async () => {
  const { runStep } = await importMod();
  const { attachClassification } = await import("./surface.mjs");
  const trace: string[] = [];
  const unknown = "设备在等待时间内没有回应，这一步可能已执行也可能未执行";
  let tentative: any;
  const { seam, sink, events } = deviceSeam(trace, {
    execute: async () => { throw attachClassification(Object.assign(new Error("read ECONNRESET"), { code: "ECONNRESET" }), { errorType: "engine_error", message: unknown }); },
    restore: async (t: any) => { tentative = t; return null; },
  });
  assert.equal(await runStep(seam, "sc:0", step("When", '"点一下"'), 1, sink), "error");
  const done = events.find((e) => e.type === "step_done");
  assert.equal(done.errorType, "engine_error", "带标记的 ECONNRESET 不归 network_error（ADR 0052 决策 6）");
  assert.equal(done.message, unknown);
  assert.deepEqual(tentative, { status: "error", message: unknown });
});

test("会话丢失（标记 session_lost）→ step error、session_lost，接缝对象记下 scope 级终止状态", async () => {
  const { runStep } = await importMod();
  const { attachClassification } = await import("./surface.mjs");
  const trace: string[] = [];
  const lost = "远程访问会话在执行中途结束，本 scope 余下的 step 未执行；可缩短 scope 或检查是否有人手动停止了会话";
  const { seam, sink, events } = deviceSeam(trace, {
    execute: async () => { throw attachClassification(new Error("UND_ERR_CLOSED"), { errorType: "session_lost", message: lost }); },
  });
  assert.equal(await runStep(seam, "sc:0", step("When", '"点一下"'), 1, sink), "error");
  assert.equal(events.find((e) => e.type === "step_done").errorType, "session_lost");
  assert.deepEqual(seam.sessionLost, { errorType: "session_lost", message: lost });
});

test("快照中发现会话丢失 → 判定改为 error / session_lost；其余采集失败不改判定", async () => {
  const { runStep } = await importMod();
  const trace: string[] = [];
  const { seam, sink, events } = deviceSeam(trace, {
    snapshot: async (f: any) => ({ snapshot: { url: null, url_missing: "error", step_kind: f.kind }, failure: { errorType: "session_lost", message: "会话没了" } }),
  });
  assert.equal(await runStep(seam, "sc:0", step("When", '"点一下"'), 1, sink, evidenceHook(trace)), "error");
  const done = events.find((e) => e.type === "step_done");
  assert.equal(done.errorType, "session_lost"); assert.equal(done.message, "会话没了");
  assert.equal(seam.sessionLost.errorType, "session_lost");
});

test("requires web_context 不满足：取句柄时同步抛出带标记的异常 → 记 capability_unavailable / engine_error，handler 与 AI 都不调", async () => {
  const { runStep } = await importMod();
  const { attachClassification } = await import("./surface.mjs");
  const { deterministic, _snapshot, _restore } = await import("./deterministic.mjs");
  const saved = _snapshot();
  let called = 0;
  deterministic("页面标题是 (?<t>.+)", { webdriver: { uiKinds: ["web"], requires: ["web_context"], handler: () => { called += 1; } } },
    { description: "测试：需要网页上下文", example: "Then 页面标题是 x" });
  try {
    for (const failure of [
      { errorType: "capability_unavailable", message: "这台设备不提供网页上下文" },
      { errorType: "engine_error", message: "未能确认设备是否提供网页上下文" },
    ] as const) {
      const trace: string[] = [];
      const { seam, sink, events } = deviceSeam(trace, {
        bindHandler: (selected: any) => { trace.push(`bindHandler:${selected.requires.join(",")}`); throw attachClassification(new Error(failure.message), failure); },
      });
      assert.equal(await runStep(seam, "sc:0", step("Then", "页面标题是 x"), 1, sink), "error");
      assert.ok(trace.includes("bindHandler:web_context"));
      assert.ok(!trace.includes("execute") && !trace.includes("aiAct"), `不调 handler、不转 AI：${trace.join(" ")}`);
      const done = events.find((e) => e.type === "step_done");
      assert.deepEqual([done.errorType, done.message], [failure.errorType, failure.message]);
    }
    assert.equal(called, 0);
  } finally {
    _restore(saved);
  }
});

test("step_kind：内建导航条目记 navigation（经注入的导航原语执行）；使用方 handler 里自己调导航仍记 deterministic；未命中记 ai", async () => {
  const { runStep } = await importMod();
  const { deterministic, _snapshot, _restore } = await import("./deterministic.mjs");
  const { injectDeviceNavigate } = await import("./deterministic.steps.mjs");
  const saved = _snapshot();
  const navigated: string[] = [];
  const revoke = injectDeviceNavigate(async (url) => { navigated.push(url); });
  deterministic("打开首页", { webdriver: { uiKinds: ["web"], handler: async () => { navigated.push("handler"); } } },
    { description: "测试：handler 自己导航", example: "Given 打开首页" });
  try {
    // 快照收到的 step_kind（复原失败让最终判定为 error，确定性与导航 step 才会采快照、产 evidence）
    const kinds = async (text: string, keyword = "Given") => {
      const trace: string[] = [];
      const { seam, sink } = deviceSeam(trace, {
        restore: async (t: any) => { trace.push(`restore:${t.status}`); return { errorType: "engine_error", message: "x" }; },
      });
      await runStep(seam, "sc:0", step(keyword, text), 1, sink, evidenceHook(trace));
      return trace.filter((t) => t.startsWith("snapshot:")).map((t) => t.split(":")[1]);
    };
    assert.deepEqual(await kinds('"https://shop.example/"'), ["navigation"]);
    assert.deepEqual(navigated, ["https://shop.example/"]);
    assert.deepEqual(await kinds("打开首页"), ["deterministic"]);
    assert.deepEqual(await kinds('"随便看看"', "When"), ["ai"]);
  } finally {
    revoke();
    _restore(saved);
  }
});

test("设备上确定性 step 的 failed / error 产 evidence（acts 为空数组、带 step_kind），passed 不产", async () => {
  const { runStep } = await importMod();
  const { deterministic, _snapshot, _restore, DeterministicAssertion } = await import("./deterministic.mjs");
  const saved = _snapshot();
  deterministic("断言 (?<ok>.+)", { webdriver: { uiKinds: ["web"], handler: (_c: unknown, { ok }: Record<string, string>) => {
    if (ok !== "是") throw new DeterministicAssertion(`不是：${ok}`);
  } } }, { description: "测试：设备断言", example: "Then 断言 是" });
  try {
    for (const [text, status, produced] of [["断言 是", "passed", false], ["断言 否", "failed", true]] as const) {
      const trace: string[] = [];
      const { seam, sink, events } = deviceSeam(trace);
      const hook = evidenceHook(trace);
      assert.equal(await runStep(seam, "sc:0", step("Then", text), 1, sink, hook), status);
      const done = events.find((e) => e.type === "step_done");
      assert.equal(done.reportRefs !== undefined, produced, text);
      if (produced) {
        const doc = JSON.parse(fs.readFileSync(new URL(done.reportRefs[0].ref), "utf-8"));
        assert.equal(doc.step_kind, "deterministic"); assert.deepEqual(doc.acts, []); assert.equal(doc.status, "failed");
      }
    }
  } finally {
    _restore(saved);
  }
});

// ---- scope 级出口：事件序列与退出码（假的设备形态接缝；ADR 0051 决策 4、5）----

/** 设备形态的假接缝：acquire 先发 session_opened；release 只在第一次调用时发 session_closed（终结只进入一次，后到的调用返回同一
 *  结果，ADR 0051 决策 5），并带 device_session 的产物链接。 */
function fakeDeviceSurface(deps: any, trace: string[], over: Record<string, unknown> = {}, agent: any = scopeAgent()): any {
  let releasing: Promise<any> | undefined;
  const base = recordingSurface(trace, {
    acquire: async () => {
      await deps.emit({ type: "session_opened", scopeId: SCOPE.id, sessionId: "arn:s1", name: "gherkai:run:h:1:s", origin: "created" });
      return { ready: true, agent, sessionId: "arn:s1" };
    },
    release: (mode: string) => {
      trace.push(`release:${mode}`);
      releasing ??= (async () => {
        await deps.emit({ type: "session_closed", scopeId: SCOPE.id, sessionId: "arn:s1", name: "gherkai:run:h:1:s", release: "confirmed" });
        return { releaseFailed: false, reportRefs: [{ kind: "device_session", ref: "file:///tmp/device-session.json" }] };
      })();
      return releasing;
    },
  });
  return { ...base, ...over };
}

test("执行前失败（acquire 返回终止）：scope_started 之前只有会话事件，然后释放 → session_closed → scope_done{error} → 排空，退出码 0", async () => {
  const { runScope } = await importMod();
  let closedOnce = false;
  const { io, trace, events } = scopeIo(async (deps) => fakeDeviceSurface(deps, [], {
    acquire: async () => {
      await deps.emit({ type: "session_opened", scopeId: SCOPE.id, sessionId: "arn:s1", name: "n", origin: "created" });
      return { ready: false, termination: { errorType: "acquire_timeout", message: "在等待时间内没有拿到可用设备，请稍后重试或调大获取设备的等待时间" } };
    },
    release: async () => {
      if (!closedOnce) { closedOnce = true; await deps.emit({ type: "session_closed", scopeId: SCOPE.id, sessionId: "arn:s1", name: "n", release: "confirmed" }); }
      return { releaseFailed: false, reportRefs: [{ kind: "device_session", ref: "file:///tmp/device-session.json" }] };
    },
  }));
  const rc = await runScope(aJob([{ id: "f:1", steps: [step("When", '"点一下"')] }], ANDROID_WEB), io);
  assert.equal(rc, 0);
  assert.deepEqual(types(events), ["session_opened", "session_closed", "scope_done"]);
  assert.deepEqual(events[2], {
    type: "scope_done", scopeId: SCOPE.id, sessionId: "arn:s1", status: "error", errorType: "acquire_timeout",
    message: "在等待时间内没有拿到可用设备，请稍后重试或调大获取设备的等待时间",
    reportRefs: [{ kind: "device_session", ref: "file:///tmp/device-session.json" }],
  });
  const at = (x: string) => trace.indexOf(x);
  assert.ok(at("emit:session_closed") < at("emit:scope_done") && at("emit:scope_done") < trace.findIndex((t) => t.startsWith("drain:")), trace.join(" "));
});

test("会话丢失：当前 step error、余下 step_skipped、scenario_done error，后续 scenario 零事件，释放之后 scope_done{error, session_lost}，退出码 0", async () => {
  const { runScope } = await importMod();
  const { attachClassification } = await import("./surface.mjs");
  const lost = "远程访问会话在执行中途结束，本 scope 余下的 step 未执行；可缩短 scope 或检查是否有人手动停止了会话";
  const surfaceTrace: string[] = [];
  const { io, events } = scopeIo(async (deps) => fakeDeviceSurface(deps, surfaceTrace, {
    execute: async () => { throw attachClassification(new Error("UND_ERR_CLOSED"), { errorType: "session_lost", message: lost }); },
  }));
  const rc = await runScope(aJob([
    { id: "f:1", steps: [step("When", '"一"', 0), step("When", '"二"', 1), step("Then", '"三"', 2)] },
    { id: "f:9", steps: [step("When", '"四"', 0)] },
  ], ANDROID_WEB), io);
  assert.equal(rc, 0);
  assert.deepEqual(types(events), ["session_opened", "scope_started", "scenario_started", "step_started", "step_done",
    "step_skipped", "step_skipped", "scenario_done", "session_closed", "scope_done"]);
  assert.equal(events[4].errorType, "session_lost");
  assert.equal(events[7].status, "error");
  assert.ok(!events.some((e) => e.scenarioId === "f:9"), "后续 scenario 零事件（core 合成 SKIPPED）");
  assert.ok(!surfaceTrace.includes("preScenarioCheck"), "会话丢失后不再开始下一条 scenario，也不做 scenario 前核对");
  assert.deepEqual([events[9].status, events[9].errorType, events[9].message], ["error", "session_lost", lost]);
  assert.deepEqual(events[9].reportRefs, [{ kind: "device_session", ref: "file:///tmp/device-session.json" }]);
});

test("scenario 前核对：第一条之前不调用；返回终止 → 下一条不发 scenario_started，scope_done{error, 返回的类别}", async () => {
  const { runScope } = await importMod();
  for (const errorType of ["session_lost", "engine_error"] as const) {
    const surfaceTrace: string[] = [];
    let checks = 0;
    const { io, events } = scopeIo(async (deps) => fakeDeviceSurface(deps, surfaceTrace, {
      preScenarioCheck: async () => { checks += 1; return checks === 2 ? { errorType, message: `核对失败：${errorType}` } : null; },
    }));
    const rc = await runScope(aJob([
      { id: "f:1", steps: [step("When", '"一"')] }, { id: "f:2", steps: [step("When", '"二"')] }, { id: "f:3", steps: [step("When", '"三"')] },
    ], ANDROID_WEB), io);
    assert.equal(rc, 0);
    assert.equal(checks, 2, "第一条之前不调；第二条、第三条之前各一次（第三条被终止拦下）");
    assert.deepEqual(events.filter((e) => e.type === "scenario_started").map((e) => e.scenarioId), ["f:1", "f:2"]);
    const done = events.at(-1);
    assert.deepEqual([done.type, done.status, done.errorType], ["scope_done", "error", errorType]);
  }
});

test("设备路径的退出码只会是 0 或 1：有会话未确认停止（或发过 attempted）即 1；acquire 抛出的连接层错误也不会变成 80", async () => {
  const { runScope } = await importMod();
  const { io } = scopeIo(async (deps) => fakeDeviceSurface(deps, [], {
    release: async () => ({ releaseFailed: true, reportRefs: [] }),
  }));
  assert.equal(await runScope(aJob([{ id: "f:1", steps: [step("When", '"一"')] }], ANDROID_WEB), io), 1);
  const boom = Object.assign(new Error("connect ECONNRESET"), { code: "ECONNRESET" });
  const { io: io2, events } = scopeIo(async (deps) => fakeDeviceSurface(deps, [], { acquire: async () => { throw boom; } }));
  await assert.rejects(runScope(aJob([{ id: "f:1", steps: [] }], ANDROID_WEB), io2), (e) => e === boom,
    "只有桌面实现标记的「建连重试耗尽」才走网络专用退出码；其余异常原样交给 bin（退出码 1）");
  assert.deepEqual(types(events), ["session_closed"]);
});

test("预热失败（设备）：释放 → 排空 → scope_done{error, 归因}，带 device_session 链接，不发 scope_started", async () => {
  const { runScope } = await importMod();
  const { io, trace, events } = scopeIo(async (deps) => fakeDeviceSurface(deps, [], {
    warmup: async () => ({ errorType: "precheck_failed", message: "预热被拒" }),
  }), { warmupUrl: "https://tunnel.example/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=t" });
  assert.equal(await runScope(aJob([{ id: "f:1", steps: [step("When", '"一"')] }], ANDROID_WEB), io), 0);
  assert.deepEqual(types(events), ["session_opened", "session_closed", "scope_done"]);
  assert.deepEqual(events[2], { type: "scope_done", scopeId: SCOPE.id, sessionId: "arn:s1", status: "error", errorType: "precheck_failed",
    message: "预热被拒", reportRefs: [{ kind: "device_session", ref: "file:///tmp/device-session.json" }] });
  assert.ok(trace.indexOf("drain:6000") < trace.indexOf("emit:scope_done"));
});

test("停止信号：进入终结后在途 step 不再发 step_done、也不发 scope_done；interrupt 释放 → 中断兜底提前上传 → 排空 → 退出；主流程不再开始下一条 scenario", async () => {
  const { runScope } = await importMod();
  let open!: () => void;
  const gate = new Promise<void>((r) => { open = r; });
  const surfaceTrace: string[] = [];
  const { io, trace, events, signal, exited } = scopeIo(async (deps) => fakeDeviceSurface(deps, surfaceTrace, {}, scopeAgent({ gate, reportFile: "/tmp/run/report.html" })));
  const running = runScope(aJob([
    { id: "f:1", steps: [step("When", '"一"'), step("When", '"二"', 1)] },
    { id: "f:2", steps: [step("When", '"三"')] },
  ], ANDROID_WEB), io);
  while (!events.some((e) => e.type === "step_started")) await new Promise((r) => setTimeout(r, 1));
  signal();
  while (exited() === undefined) await new Promise((r) => setTimeout(r, 1));
  open();
  assert.equal(await running, 0, "主流程返回收尾序列的退出码");
  const tail = trace.slice(trace.indexOf("emit:step_started") + 1, trace.indexOf("exit:0") + 1);
  assert.deepEqual(tail, ["emit:session_closed", "snapshotReport", "drain:6000", "exit:0"]);
  assert.deepEqual(trace.slice(trace.indexOf("exit:0") + 1), [], "在途 step 返回之后主流程不再发起上传、排空或整目录 flush");
  assert.ok(surfaceTrace.includes("release:interrupt"));
  assert.ok(!surfaceTrace.includes("preScenarioCheck"), "进入终结之后不开始下一条 scenario，scenario 前核对也不调用");
  assert.equal(surfaceTrace.filter((t) => t === "preStep").length, 1, "进入终结之后不开始下一个 step");
  assert.deepEqual(types(events), ["session_opened", "scope_started", "scenario_started", "step_started", "session_closed"],
    "终结之后只剩会话事件：在途 step 的 step_done、scenario_done 与 scope_done 都不发");
});

test("停止信号落在设备获取期：acquire 随后返回的执行前失败不被使用，释放之后让位——不发 scope_done、不排空、不 flush，runScope 以收尾序列的退出码结束", async () => {
  const { runScope } = await importMod();
  let acquiring = false;
  let finishAcquire!: () => void;
  const acquireGate = new Promise<void>((r) => { finishAcquire = r; });
  const { io, trace, events, signal, exited } = scopeIo(async (deps) => fakeDeviceSurface(deps, [], {
    acquire: async () => {
      await deps.emit({ type: "session_opened", scopeId: SCOPE.id, sessionId: "arn:s1", name: "n", origin: "created" });
      acquiring = true;
      await acquireGate;
      return { ready: false, termination: { errorType: "engine_error", message: "获取被停止信号中断" } };
    },
  }));
  const running = runScope(aJob([{ id: "f:1", steps: [step("When", '"一"')] }], ANDROID_WEB), io)
    .then((rc) => { trace.push(`resolved:${rc}`); return rc; });
  while (!acquiring) await new Promise((r) => setTimeout(r, 1));
  signal();
  while (exited() === undefined) await new Promise((r) => setTimeout(r, 1));
  finishAcquire();
  assert.equal(await running, 0);
  assert.deepEqual(types(events), ["session_opened", "session_closed"], "这个结论只进日志，不发 scope_done");
  assert.deepEqual(trace.slice(trace.indexOf("emit:session_closed") + 1), ["drain:6000", "exit:0", "resolved:0"],
    "只有收尾序列的排空；主流程的排空与整目录 flush 不再开始");
});

// ---- 桌面：每个 AgentCore 会话恰一对会话事件，与 main 级次序（真实桌面实现 + 假控制面与假 CDP；ADR 0051 决策 4、0028）----

function econnreset(): Error { return Object.assign(new Error("connect ECONNRESET 10.0.0.1:443"), { code: "ECONNRESET" }); }

/** 桌面实现的工厂：connectOverCDP 依 failures 次序决定第几次失败（true 即抛 ECONNRESET）；hooks 覆盖其余测试注入项（如退避序列）；
 *  给了 logs 就把桌面实现写的日志收进它。 */
function desktopFactory(agent: any, opts: {
  core?: ReturnType<typeof fakeAgentCore>; failures?: boolean[]; page?: any; hooks?: Record<string, unknown>; logs?: string[];
} = {}) {
  const core = opts.core ?? fakeAgentCore();
  let attempt = 0;
  const createSurface = async (deps: any) => {
    const { createDesktopSurface } = await import("./surface-desktop.mjs");
    const logs = opts.logs;
    const log = logs === undefined ? deps.log : (m: string) => { logs.push(m); };
    return createDesktopSurface({ ...deps, agentOpts: {}, log }, desktopHooks(agent, opts.page ?? fakePage, {
      client: core.client,
      connectOverCDP: async () => { const fail = opts.failures?.[attempt++] ?? false; if (fail) throw econnreset(); return fakeBrowser(opts.page ?? fakePage); },
      ...opts.hooks,
    }));
  };
  return { core, createSurface };
}

const opened = (sid: string) => ({ type: "session_opened", scopeId: SCOPE.id, sessionId: sid, name: sid, origin: "created" });
const closed = (sid: string, release = "confirmed") => ({ type: "session_closed", scopeId: SCOPE.id, sessionId: sid, name: sid, release });

test("桌面正常收尾：Start 返回即 session_opened，释放后 session_closed{confirmed}，然后 scope_done → 排空 → flush，退出码 0；不注册进程级兜底", async () => {
  const { runScope } = await importMod();
  const prevRunDir = process.env.MIDSCENE_RUN_DIR;
  process.env.MIDSCENE_RUN_DIR = fs.mkdtempSync(path.join(os.tmpdir(), "seam-run-"));
  const listeners = () => [process.listenerCount("unhandledRejection"), process.listenerCount("uncaughtException")];
  const before = listeners();
  try {
    const { core, createSurface } = desktopFactory(scopeAgent());
    const { io, trace, events } = scopeIo(createSurface);
    assert.equal(await runScope(aJob([{ id: "f:1", steps: [step("When", '"做事"')] }]), io), 0);
    assert.deepEqual(types(events), ["session_opened", "scope_started", "scenario_started", "step_started", "step_done", "scenario_done",
      "session_closed", "scope_done"]);
    assert.deepEqual(events[0], opened("sess-1"));
    assert.deepEqual(events[1], { type: "scope_started", scopeId: SCOPE.id, sessionId: "sess-1" });
    assert.deepEqual(events[6], closed("sess-1"));
    assert.deepEqual(events[7], { type: "scope_done", scopeId: SCOPE.id, sessionId: "sess-1", reportRefs: [] });
    assert.match(core.names[0], /^gherkai:20260629T141207Z-a3f9c1:[0-9a-f]{16}:1:/, "请求带会话名，不再是固定名");
    assert.ok(core.names[0].length <= 100);
    assert.equal(core.timeouts[0], undefined, "job 没有墙钟预算时不传 sessionTimeoutSeconds、保持服务默认");
    const at = (x: string) => trace.indexOf(x);
    assert.ok(at("emit:session_closed") < at("emit:scope_done") && at("emit:scope_done") < at("drain:30000") && at("drain:30000") < at("flush"),
      trace.join(" "));
    assert.deepEqual(listeners(), before, "桌面路径不注册 unhandledRejection / uncaughtException（ADR 0051 决策 5）");
  } finally {
    if (prevRunDir === undefined) delete process.env.MIDSCENE_RUN_DIR; else process.env.MIDSCENE_RUN_DIR = prevRunDir;
  }
});

test("桌面建连重试：丢弃的 attempt 确认停止即发 confirmed，下一次 attempt 的请求名换尝试序号；scope_started 与 scope_done 带成功的那个会话", async () => {
  const { runScope } = await importMod();
  const { core, createSurface } = desktopFactory(scopeAgent(), { failures: [true, false] });
  const { io, events } = scopeIo(createSurface);
  assert.equal(await runScope(aJob([{ id: "f:1", steps: [step("When", '"做事"')] }]), io), 0);
  assert.deepEqual(events.slice(0, 4), [opened("sess-1"), closed("sess-1"), opened("sess-2"), { type: "scope_started", scopeId: SCOPE.id, sessionId: "sess-2" }]);
  assert.deepEqual(events.at(-2), closed("sess-2"));
  assert.equal(events.at(-1).sessionId, "sess-2");
  assert.deepEqual(core.names.map((n) => n.split(":")[3]), ["1", "2"]);
});

test("job 的 assertionVotes 为 3：runScope 把它交给 AI 断言，Then 投满三票、step_done 的票数总数为 3；同一 scenario 的动作步不带票数", async () => {
  // core 不核这几项、照 worker 报的记（ADR 0024「事件的读法」条「不核」一段），由 worker 的测试守：本例覆盖从 job 行读出投票次数这一步
  const { runScope } = await importMod();
  const ballots = [true, false, true];
  const calls: string[] = [];
  const agent = {
    ...scopeAgent(),
    aiAct: async () => { calls.push("aiAct"); },
    aiBoolean: async () => { calls.push("aiBoolean"); return ballots.shift() ?? false; },
  };
  const { createSurface } = desktopFactory(agent);
  const { io, events } = scopeIo(createSurface);
  const job = { ...aJob([{ id: "f:1", steps: [step("When", '"打开设置"', 0), step("Then", '"设置页已打开"', 1)] }]), assertionVotes: 3 };
  assert.equal(await runScope(job, io), 0);
  assert.deepEqual(calls, ["aiAct", "aiBoolean", "aiBoolean", "aiBoolean"]);
  assert.deepEqual(events.filter((e) => e.type === "step_done"), [
    { type: "step_done", scenarioId: "f:1", stepIndex: 0, status: "passed" },
    { type: "step_done", scenarioId: "f:1", stepIndex: 1, status: "passed", votes: { yes: 2, total: 3 } },
  ]);
  assert.deepEqual(events.find((e) => e.type === "scenario_done"), { type: "scenario_done", scenarioId: "f:1", status: "passed" });
});

// 加载钩子在 tsx 转译之前改写 worker/surface-desktop.mts 的源码：createDesktopSurface 的 hooks 参数缺省时取 globalThis 上的替身，
// 主流程、自检、事件出口与桌面实现都照真实的执行，只有 AgentCore 控制面、CDP 建连与 Agent 换成替身。参数的写法不是恰好一处时钩子抛错，
// 子进程以非零退出码结束。
const DESKTOP_STAND_IN_HOOK = `
let target;
export function initialize(data) { target = data.target; }
export async function load(url, context, next) {
  const result = await next(url, context);
  if (url.split("?")[0] !== target) return result;
  const source = typeof result.source === "string" ? result.source : Buffer.from(result.source).toString("utf8");
  const declared = "hooks: DesktopSurfaceHooks = {}";
  if (source.split(declared).length !== 2) throw new Error("expected exactly one " + declared);
  return { ...result, source: source.replace(declared, "hooks: DesktopSurfaceHooks = (globalThis as any).gherkaiDesktopStandIns ?? {}") };
}
`;

// 桌面实现替身里缺省的 Agent（一段 JS 表达式）：aiAct 照常返回，aiBoolean 每次投「是」，每次调用往 calls 文件追加一行（record）
const STAND_IN_AGENT = `({
    reportFile: undefined,
    aiAct: async () => { record("aiAct"); },
    aiBoolean: async () => { record("aiBoolean"); return true; },
    destroy: async () => {},
  })`;

/** 主线程一侧：注册上面的钩子，并在 globalThis 上放好桌面实现的替身。Start 给 sess-1、Stop 成功；每次建 Agent 求一次 `agent`
 *  （一段 JS 表达式，缺省为 STAND_IN_AGENT，里面可以用 record 往 calls 文件追加一行）。 */
function desktopStandInRegister(hookHref: string, target: string, calls: string, agent: string = STAND_IN_AGENT): string {
  return `
import { register } from "node:module";
import * as fs from "node:fs";
register(${JSON.stringify(hookHref)}, { data: { target: ${JSON.stringify(target)} } });
const page = { evaluate: async () => undefined, title: async () => "", url: () => "about:blank", goto: async () => null };
const context = { pages: () => [page], newPage: async () => page, addInitScript: async () => {}, setExtraHTTPHeaders: async () => {} };
const record = (name) => fs.appendFileSync(${JSON.stringify(calls)}, name + "\\n");
globalThis.gherkaiDesktopStandIns = {
  client: { send: async (cmd) => {
    if (cmd.constructor.name === "StartBrowserSessionCommand") {
      return { sessionId: "sess-1", streams: { automationStream: { streamEndpoint: "wss://agentcore.test/1" } } };
    }
    if (cmd.constructor.name === "StopBrowserSessionCommand") return {};
    throw new Error("unexpected command " + cmd.constructor.name);
  } },
  signCdpUpgrade: async () => ({}),
  connectOverCDP: async () => ({ contexts: () => [context], newContext: async () => context, close: async () => {} }),
  createAgent: () => ${agent},
};
`;
}

for (const votes of ["null", "absent"] as const) {
  test(`job 的 assertionVotes 缺省（${votes === "null" ? "为 null" : "键不在"}）：只有一个 Then 步的桌面 job 过了真实入口的自检，主流程读作 1，这一步只发一次 AI 断言调用；退出码 0，标准输出是整份事件、其中 step_done 带 votes {yes: 1, total: 1}（真子进程，只把建会话与 Agent 换成替身）`, async () => {
    const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-votes-main-")));
    try {
      const hook = path.join(dir, "desktop-stand-in-hook.mjs");
      fs.writeFileSync(hook, DESKTOP_STAND_IN_HOOK);
      const calls = path.join(dir, "calls.txt");
      fs.writeFileSync(calls, "");
      const target = pathToFileURL(fs.realpathSync(fileURLToPath(new URL("./surface-desktop.mts", import.meta.url)))).href;
      const reg = path.join(dir, "desktop-stand-in-register.mjs");
      fs.writeFileSync(reg, desktopStandInRegister(pathToFileURL(hook).href, target, calls));
      // golden 里桌面那份 job 只留一个 Then 步，按 core 写 job 行的写法（Python json.dumps 的缺省分隔，非 ASCII 字符原样）写出；
      // assertionVotes 写成 null 或整个键不写。与 Nova 一侧的同名用例送同一份字节。
      const votesKey = votes === "null" ? `"assertionVotes": null, ` : "";
      const line = `{"schemaVersion": 2, "scope": {"id": "web", "name": "web"}, "engine": "novaact", "scenarios": [{"id": "f.feature:3", "name": "s", `
        + `"steps": [{"index": 0, "keyword": "Then", "text": "看到标题"}]}], ${votesKey}"timeoutS": null, "target": {"device": "desktop", "uiKind": "web"}, `
        + `"deviceRequest": null}\n`;
      const got = await midsceneWorkerExit([], {
        nodeArgs: ["--import", pathToFileURL(reg).href], stdin: line,
        env: workerEnv({ HOME: dir, TMPDIR: dir, AWS_REGION: "us-east-1", AWS_ENDPOINT_URL: "http://127.0.0.1:9",
                         RUN_ID: "20260629T141207Z-a3f9c1", GHERKAI_NO_ARTIFACTS: "1" }),
      });
      const stdout = [
        '{"type":"session_opened","scopeId":"web","sessionId":"sess-1","name":"sess-1","origin":"created"}',
        '{"type":"scope_started","scopeId":"web","sessionId":"sess-1"}',
        '{"type":"scenario_started","scenarioId":"f.feature:3"}',
        '{"type":"step_started","scenarioId":"f.feature:3","stepIndex":0}',
        '{"type":"step_done","scenarioId":"f.feature:3","stepIndex":0,"status":"passed","votes":{"yes":1,"total":1}}',
        '{"type":"scenario_done","scenarioId":"f.feature:3","status":"passed"}',
        '{"type":"session_closed","scopeId":"web","sessionId":"sess-1","name":"sess-1","release":"confirmed"}',
        '{"type":"scope_done","scopeId":"web","sessionId":"sess-1","reportRefs":[]}',
      ].map((line) => `${line}\n`).join("");
      assert.deepStrictEqual([got, fs.readFileSync(calls, "utf-8")], [{ code: 0, signal: null, stdout, stderr: "" }, "aiBoolean\n"]);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
}

// SDK 的累计用量给出非有限数（与 Nova 侧 test_output_encoding.py 里「time_worked_s 只在是有限数时进 cost」那组用例对照，送同一份 job
// 行）：累计快照一直是 Infinity 或 NaN 时，前后之差是 NaN、不大于 0，按没有新增用量处理，三处 step_done（AI 动作、AI 断言、失败的 act）
// 都不带 cost，事件行是标准 JSON（ADR 0037 决策 7「标准 JSON」条的写的一方；ADR 0024「事件的读法」条第 1、6 项）。对照的一格：累计快照
// 是有限数、每次 AI 调用加 100（失败的 act 在抛出之前加），三处 step_done 都带 cost.tokens 100
const TOKENS_SNAPSHOTS: Record<string, [string, string]> = {
  inf: ["Infinity", ""],
  nan: ["NaN", ""],
  finite: ["tokens", ',"cost":{"tokens":100}'],
};
for (const [name, [snapshot, cost]] of Object.entries(TOKENS_SNAPSHOTS)) {
  test(`SDK 的累计 token 快照是 ${name}：三处 step_done ${cost === "" ? "都不带 cost" : "都带 cost.tokens 100"}；退出码 0，标准输出是整份事件、标准错误为空（真子进程，只把建会话与 Agent 换成替身）`, async () => {
    const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-tokens-main-")));
    try {
      const hook = path.join(dir, "desktop-stand-in-hook.mjs");
      fs.writeFileSync(hook, DESKTOP_STAND_IN_HOOK);
      const calls = path.join(dir, "calls.txt");
      fs.writeFileSync(calls, "");
      const target = pathToFileURL(fs.realpathSync(fileURLToPath(new URL("./surface-desktop.mts", import.meta.url)))).href;
      const reg = path.join(dir, "desktop-stand-in-register.mjs");
      const agent = `(() => {
    let tokens = 0;
    return {
      reportFile: undefined,
      get metrics() { return { totalTokens: ${snapshot} }; },
      aiAct: async (prompt) => { record("aiAct"); tokens += 100; if (prompt === "这一步失败") throw new Error("替身的 aiAct 失败"); },
      aiBoolean: async () => { record("aiBoolean"); tokens += 100; return true; },
      destroy: async () => {},
    };
  })()`;
      fs.writeFileSync(reg, desktopStandInRegister(pathToFileURL(hook).href, target, calls, agent));
      // 与 Nova 一侧那组用例同一份 job 行：两个 scenario，第一个是 AI 动作接 AI 断言（单票），第二个只有一步、它的 act 失败
      const line = '{"schemaVersion": 2, "scope": {"id": "网页", "name": "网页"}, "engine": "novaact", "scenarios": ['
        + '{"id": "f.feature:3", "name": "s", "steps": [{"index": 0, "keyword": "When", "text": "点一下"}, '
        + '{"index": 1, "keyword": "Then", "text": "看到标题"}]}, '
        + '{"id": "f.feature:7", "name": "t", "steps": [{"index": 0, "keyword": "When", "text": "这一步失败"}]}], '
        + '"assertionVotes": 1, "timeoutS": null, "target": {"device": "desktop", "uiKind": "web"}, "deviceRequest": null}\n';
      const got = await midsceneWorkerExit([], {
        nodeArgs: ["--import", pathToFileURL(reg).href], stdin: line,
        env: workerEnv({ HOME: dir, TMPDIR: dir, AWS_REGION: "us-east-1", AWS_ENDPOINT_URL: "http://127.0.0.1:9",
                         RUN_ID: "20260629T141207Z-a3f9c1", GHERKAI_NO_ARTIFACTS: "1" }),
      });
      const stdout = [
        '{"type":"session_opened","scopeId":"网页","sessionId":"sess-1","name":"sess-1","origin":"created"}',
        '{"type":"scope_started","scopeId":"网页","sessionId":"sess-1"}',
        '{"type":"scenario_started","scenarioId":"f.feature:3"}',
        '{"type":"step_started","scenarioId":"f.feature:3","stepIndex":0}',
        `{"type":"step_done","scenarioId":"f.feature:3","stepIndex":0,"status":"passed"${cost}}`,
        '{"type":"step_started","scenarioId":"f.feature:3","stepIndex":1}',
        `{"type":"step_done","scenarioId":"f.feature:3","stepIndex":1,"status":"passed","votes":{"yes":1,"total":1}${cost}}`,
        '{"type":"scenario_done","scenarioId":"f.feature:3","status":"passed"}',
        '{"type":"scenario_started","scenarioId":"f.feature:7"}',
        '{"type":"step_started","scenarioId":"f.feature:7","stepIndex":0}',
        `{"type":"step_done","scenarioId":"f.feature:7","stepIndex":0,"status":"error","errorType":"engine_error","message":"Error: 替身的 aiAct 失败"${cost}}`,
        '{"type":"scenario_done","scenarioId":"f.feature:7","status":"error"}',
        '{"type":"session_closed","scopeId":"网页","sessionId":"sess-1","name":"sess-1","release":"confirmed"}',
        '{"type":"scope_done","scopeId":"网页","sessionId":"sess-1","reportRefs":[]}',
      ].map((l) => `${l}\n`).join("");
      assert.deepStrictEqual([got, fs.readFileSync(calls, "utf-8")],
        [{ code: 0, signal: null, stdout, stderr: "" }, "aiAct\naiBoolean\naiAct\n"]);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
}

test("桌面建连重试：丢弃那次的 Stop 没成功 → 先不发，留到最后一次清理按最终处置发（每个会话恰一条）", async () => {
  const { runScope } = await importMod();
  const core = fakeAgentCore({ stopFails: (sid, nth) => sid === "sess-1" && nth === 1 });
  const logs: string[] = [];
  const { createSurface } = desktopFactory(scopeAgent(), { core, failures: [true, false], logs });
  const { io, events } = scopeIo(createSurface);
  assert.equal(await runScope(aJob([{ id: "f:1", steps: [step("When", '"做事"')] }]), io), 0);
  assert.deepEqual(events.slice(0, 3), [opened("sess-1"), opened("sess-2"), { type: "scope_started", scopeId: SCOPE.id, sessionId: "sess-2" }]);
  const closings = events.filter((e) => e.type === "session_closed");
  assert.deepEqual(closings.map((e) => [e.sessionId, e.release]).sort(), [["sess-1", "confirmed"], ["sess-2", "confirmed"]]);
  assert.ok(events.indexOf(closings[0]) > events.findIndex((e) => e.type === "scenario_done"));
  // 丢弃那次的 Stop 失败只记事实；会话随后由最终清理确认停止，日志里不能出现让使用方手动停止的提示（否则与随后的确认停止矛盾）
  assert.ok(logs.includes("worker: 停止浏览器会话 sess-1 时出错：stop failed: sess-1"), logs.join("\n"));
  assert.equal(logs.filter((m) => m.includes("手动停止")).length, 0, logs.join("\n"));
});

test("桌面建连重试耗尽：每个 attempt 成对 confirmed、不发 scope_started，释放之后排空、以 80 退出；最终仍有会话没停住则改为重抛（释放优先）", async () => {
  const { runScope } = await importMod();
  const { core, createSurface } = desktopFactory(scopeAgent(), { failures: [true, true, true, true] });
  const { io, trace, events } = scopeIo(createSurface);
  assert.equal(await runScope(aJob([{ id: "f:1", steps: [step("When", '"做事"')] }]), io), 80);
  assert.deepEqual(events, [opened("sess-1"), closed("sess-1"), opened("sess-2"), closed("sess-2"),
    opened("sess-3"), closed("sess-3"), opened("sess-4"), closed("sess-4")]);
  assert.deepEqual(core.names.map((n) => n.split(":")[3]), ["1", "2", "3", "4"]);
  assert.ok(trace.lastIndexOf("emit:session_closed") < trace.indexOf("drain:6000"), trace.join(" "));

  const leaking = fakeAgentCore({ stopFails: () => true });
  const leakLogs: string[] = [];
  const { createSurface: leakingSurface } = desktopFactory(scopeAgent(), { core: leaking, failures: [true, true, true, true], logs: leakLogs });
  const { io: io2, events: events2 } = scopeIo(leakingSurface);
  await assert.rejects(runScope(aJob([{ id: "f:1", steps: [] }]), io2), /ECONNRESET/);
  assert.deepEqual(events2.filter((e) => e.type === "session_closed").map((e) => e.release), ["unconfirmed", "unconfirmed", "unconfirmed", "unconfirmed"],
    "丢弃的会话没能确认停止 → 最终清理按 unconfirmed 发，core 改判 release_failed");
  // 处置提示只在最终清理判为未确认时给，每个会话一条、点名会话；丢弃语义那几次的 Stop 失败不给
  assert.deepEqual(leakLogs.filter((m) => m.includes("手动停止")).sort(), ["sess-1", "sess-2", "sess-3", "sess-4"].map((sid) =>
    `worker: 浏览器会话 ${sid} 未能确认停止，可能仍在计费，请在 Amazon Bedrock AgentCore 控制台核对并手动停止`), leakLogs.join("\n"));
});

test("桌面预热失败：释放（session_closed）→ 排空 → scope_done{error, 归因, sessionId}，没有 scope_started，退出码 0", async () => {
  const { runScope } = await importMod();
  const W = await import("../lib/tunnel-warmup.mjs");
  const page = { goto: async () => ({ status: () => 200 }), title: async () => W.WARMUP_TITLES.denied, url: () => "about:blank" };
  const { createSurface } = desktopFactory(scopeAgent(), { page });
  const { io, trace, events } = scopeIo(createSurface, { warmupUrl: "https://tunnel.example/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=t" });
  assert.equal(await runScope(aJob([{ id: "f:1", steps: [step("When", '"做事"')] }]), io), 0);
  assert.deepEqual(events, [opened("sess-1"), closed("sess-1"),
    { type: "scope_done", scopeId: SCOPE.id, sessionId: "sess-1", status: "error", errorType: "precheck_failed", message: W.WARMUP_DENIED_MESSAGE }]);
  const at = (x: string) => trace.indexOf(x);
  assert.ok(at("emit:session_closed") < at("drain:6000") && at("drain:6000") < at("emit:scope_done"), "桌面执行前失败出口的次序不变（ADR 0051 决策 5）");
});

test("桌面停止信号：在途 step 期间收到信号 → Stop（session_closed）先于中断兜底提前上传与排空，退出码 0，之后不再发 step 事件", async () => {
  const { runScope } = await importMod();
  let open!: () => void;
  const gate = new Promise<void>((r) => { open = r; });
  const { createSurface } = desktopFactory(scopeAgent({ gate, reportFile: "/tmp/run/report.html" }));
  const { io, trace, events, signal, exited } = scopeIo(createSurface);
  const running = runScope(aJob([{ id: "f:1", steps: [step("When", '"做事"')] }]), io);
  while (!events.some((e) => e.type === "step_started")) await new Promise((r) => setTimeout(r, 1));
  signal();
  signal();  // 信号重复到达：收尾只进入一次
  while (exited() === undefined) await new Promise((r) => setTimeout(r, 1));
  open();
  await running;
  const tail = trace.slice(trace.indexOf("emit:step_started") + 1, trace.indexOf("exit:0") + 1);
  assert.deepEqual(tail, ["emit:session_closed", "snapshotReport", "drain:6000", "exit:0"]);
  assert.deepEqual(types(events), ["session_opened", "scope_started", "scenario_started", "step_started", "session_closed"]);
  assert.equal(trace.filter((t) => t.startsWith("exit:")).length, 1);
});

test("桌面停止信号落在 Start 在途：等待窗口内没有返回 → 一对 attempted 事件，退出码 1", async () => {
  const { runScope } = await importMod();
  const { createSurface } = desktopFactory(scopeAgent(), { core: fakeAgentCore({ startHangs: () => true }) });
  const { io, events, signal, exited } = scopeIo(createSurface);
  void runScope(aJob([{ id: "f:1", steps: [step("When", '"做事"')] }]), io);
  await new Promise((r) => setTimeout(r, 5));
  signal();
  while (exited() === undefined) await new Promise((r) => setTimeout(r, 1));
  assert.equal(exited(), 1);
  assert.deepEqual(types(events), ["session_opened", "session_closed"]);
  assert.deepEqual([events[0].origin, events[0].sessionId, events[1].release, events[1].sessionId], ["attempted", null, "unconfirmed", null]);
  assert.equal(events[0].name, events[1].name);
});

test("桌面停止信号落在建连退避期间：退避立即结束、不再发第二次 Start", async () => {
  const { runScope } = await importMod();
  const { core, createSurface } = desktopFactory(scopeAgent(), {
    failures: [true, true, true, true], hooks: { backoffMs: [60_000, 60_000, 60_000] },
  });
  const { io, events, signal, exited } = scopeIo(createSurface);
  // 这条路径上建连循环收到停止信号即不再重试、抛出建连异常，runScope 不让它穿出，改为以收尾序列的退出码结束；这里只看它何时结束
  let settled = false;
  void runScope(aJob([{ id: "f:1", steps: [step("When", '"做事"')] }]), io).then(() => { settled = true; }, () => { settled = true; });
  while (!events.some((e) => e.type === "session_closed")) await new Promise((r) => setTimeout(r, 1));
  signal();
  while (exited() === undefined) await new Promise((r) => setTimeout(r, 1));
  assert.equal(core.names.length, 1, "退避被打断后不再发 StartBrowserSession");
  // 只看 exited() 抓不住「退避没被唤醒」：收尾不等建连循环，退出照样很快发生，只是建连循环要等满退避时长才结束
  const deadline = Date.now() + 2_000;
  while (!settled && Date.now() < deadline) await new Promise((r) => setTimeout(r, 1));
  assert.ok(settled, "停止信号唤醒退避，建连循环不等满退避时长");
  assert.deepEqual(types(events), ["session_opened", "session_closed"]);
});

test("桌面停止信号落在 Start 在途、等待窗口内 Start 以网络错误失败：runScope 以收尾序列的退出码 0 结束、不以建连异常拒绝，退出先于它结束", async () => {
  const { runScope } = await importMod();
  let failStart!: (e: Error) => void;
  const startGate = new Promise<void>((_, reject) => { failStart = reject; });
  const { createSurface } = desktopFactory(scopeAgent(), { core: fakeAgentCore({ startWaits: (n) => (n === 1 ? startGate : undefined) }) });
  const { io, trace, events, signal, exited } = scopeIo(createSurface);
  const running = runScope(aJob([{ id: "f:1", steps: [step("When", '"做事"')] }]), io).then(
    (rc) => { trace.push(`resolved:${rc}`); return rc; },
    (e) => { trace.push("rejected"); throw e; });
  await new Promise((r) => setTimeout(r, 5));
  signal();
  failStart(econnreset());  // 等待窗口（settleMs 20 毫秒）之内失败：建连循环见到已进入终结、不再重试
  assert.equal(await running, 0, "进入终结之后，退出码归收尾序列，入口不会以 worker fatal 抢先退出");
  assert.equal(exited(), 0);
  assert.ok(trace.indexOf("exit:0") < trace.indexOf("resolved:0"), trace.join(" "));
  assert.deepEqual(trace.slice(trace.indexOf("drain:6000")), ["drain:6000", "exit:0", "resolved:0"], "收尾序列走完排空才退出");
  assert.deepEqual(types(events), [], "Start 没有返回过会话：不发会话事件，也不发 attempted");
});

test("桌面停止信号落在建连期间、建连在 interrupt 释放的 Stop 应答之前失败 → 丢弃语义的清理等在途那次，同一会话只发一次 Stop", async () => {
  const { createDesktopSurface } = await import("./surface-desktop.mjs");
  const sessionEvents: any[] = [];
  const core = fakeAgentCore();
  // Stop 的请求照常记进 core.stops，应答延后返回：建连失败时 interrupt 释放的那次清理仍在途
  const slowStopClient = { send: async (cmd: any) => {
    const r = await core.client.send(cmd);
    if (cmd instanceof StopBrowserSessionCommand) await new Promise((res) => setTimeout(res, 30));
    return r;
  } };
  let failConnect: (() => void) | undefined;
  const connectOverCDP = () => new Promise<never>((_res, reject) => { failConnect = () => reject(econnreset()); });
  const surface = createDesktopSurface(surfaceDeps({ emit: async (e: any) => { sessionEvents.push(e); } }),
    desktopHooks({}, fakePage, { client: slowStopClient, connectOverCDP }));
  const acquiring = surface.acquire().then(() => undefined, (e: unknown) => e);
  while (failConnect === undefined) await new Promise((r) => setTimeout(r, 1));
  const released = surface.release("interrupt");  // interrupt 释放发出 Stop，应答还没回来
  failConnect();  // 建连此刻失败，进入丢弃语义的清理
  const outcome = await released;
  const err = await acquiring;
  assert.match(String((err as Error | undefined)?.message), /ECONNRESET/, "已收到停止信号：建连异常原样抛出、不再重试");
  assert.deepEqual(core.stops, ["sess-1"], "丢弃语义的清理等在途那次，不对同一会话再发一次 StopBrowserSession");
  assert.deepEqual(sessionEvents, [opened("sess-1"), closed("sess-1")]);
  assert.equal(outcome.releaseFailed, false);
  assert.equal(core.names.length, 1);
});

// ---- 进入终结之后主流程让位（ADR 0051 决策 5「进入终结之后主流程让位」；真实桌面实现 + 假控制面与假 CDP）----
// 三个窗口各一条：act 在途、正常收尾的释放进行中、scope 末的上传 / 排空 / 整目录 flush 在途；另有建连成功返回与异常出口两处。
// 每条都核对：停止信号之后不为新的 step 调模型、除中断兜底上传与排空之外没有新发起的上传、运行目录不被删除，runScope 在收尾
// 序列退出之后才以它的退出码结束（入口按返回值退出进程，先返回会截断收尾序列）。单测只锁门控与次序，真实时序仍要在桌面目标上核对。

/** 在一个临时的 MIDSCENE_RUN_DIR 下执行（evidence 落点、诊断日志目录与整目录 flush 的根都由它决定），结束后还原。 */
async function withRunDir<T>(fn: (dir: string) => Promise<T>): Promise<T> {
  const prev = process.env.MIDSCENE_RUN_DIR;
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "seam-yield-"));
  process.env.MIDSCENE_RUN_DIR = dir;
  try {
    return await fn(dir);
  } finally {
    if (prev === undefined) delete process.env.MIDSCENE_RUN_DIR; else process.env.MIDSCENE_RUN_DIR = prev;
  }
}

/** 逐毫秒让出事件循环，直到条件成立。 */
async function until(cond: () => boolean): Promise<void> {
  while (!cond()) await new Promise((r) => setTimeout(r, 1));
}

/** 让假上传器把报告上传（含 evidence.json）与诊断日志的提前上传也记进 trace。默认的假上传器不记这两项：step 顺序那组按逐项相等
 *  断言 trace。 */
function traceUploads(io: any, trace: string[]): void {
  io.uploader.toReportRef = async (p: string) => { trace.push(`toReportRef:${path.basename(p)}`); return `file://${p}`; };
  io.uploader.snapshotLogs = async () => { trace.push("snapshotLogs"); };
}

/** 应答可以延后的 StopBrowserSession：asked 表示请求已到，answer 放行应答。 */
function slowStopCore() {
  const core = fakeAgentCore();
  let asked = false;
  let answer!: () => void;
  const gate = new Promise<void>((r) => { answer = r; });
  const client = { send: async (cmd: any) => {
    if (cmd instanceof StopBrowserSessionCommand) { asked = true; await gate; }
    return await core.client.send(cmd);
  } };
  return { core: { ...core, client: client as any }, asked: () => asked, answer: () => answer() };
}

/** runScope 结束时在 trace 里记一笔，好断言它排在收尾序列的退出之后。 */
function traced(running: Promise<number>, trace: string[]): Promise<number> {
  return running.then((rc) => { trace.push(`resolved:${rc}`); return rc; });
}

/** 遵守中止信号的 act：一直在途，收到中止即以中止原因失败返回（Midscene 收到 aiAct 的 abortSignal 之后同样结束 act）。
 *  aiAct 的调用记进 agentTrace；act 收到中止的那一刻调用 onAbort，好断言它与会话 Stop 的先后。 */
function abortableAgent(agentTrace: string[], onAbort: () => void, reportFile?: string) {
  const signals: AbortSignal[] = [];
  const agent = {
    ...scopeAgent({ reportFile, trace: agentTrace }),
    aiAct: async (_prompt: string, opts?: { abortSignal?: AbortSignal }) => {
      agentTrace.push("aiAct");
      const s = opts?.abortSignal;
      assert.ok(s instanceof AbortSignal, "桌面的执行窗口给出本次 act 的中止信号");
      signals.push(s);
      await new Promise<void>((_resolve, reject) => {
        s.addEventListener("abort", () => { onAbort(); reject(s.reason); }, { once: true });
      });
    },
  };
  return { agent, signals };
}

test("让位·act 在途时收到停止信号：在途的 act 先于会话释放被中止、以中止失败返回，之后不产 evidence、不提前上传，不再为下一个 step 调模型，不 destroy、不上传报告、不排空、不 flush", async () => {
  const { runScope } = await importMod();
  const { FINALIZING_ACT_MESSAGE } = await import("./surface.mjs");
  await withRunDir(async (dir) => {
    const reportFile = path.join(dir, "report.html");
    fs.writeFileSync(reportFile, "<html>");
    const agentTrace: string[] = [];
    const { agent, signals } = abortableAgent(agentTrace, () => trace.push("act:aborted"), reportFile);
    const { createSurface } = desktopFactory(agent);
    const { io, trace, events, signal, exited } = scopeIo(createSurface);
    traceUploads(io, trace);
    const running = traced(runScope(aJob([
      { id: "f:1", steps: [step("When", '"一"'), step("When", '"二"', 1)] },
      { id: "f:2", steps: [step("When", '"三"')] },
    ]), io), trace);
    await until(() => agentTrace.includes("aiAct"));
    assert.equal(signals[0].aborted, false, "进入终结之前 act 的信号没有中止");
    signal();  // 不放行 act：它只能靠中止返回
    await until(() => exited() !== undefined);
    // 先断言中止、再等 runScope：没有中止时 act 永不返回，等 runScope 只会挂住而不是失败
    assert.equal(signals[0].aborted, true, "进入终结时在途的 act 被中止");
    assert.equal((signals[0].reason as Error).message, FINALIZING_ACT_MESSAGE, "中止原因是产品语言的那一句");
    assert.equal(await running, 0);
    assert.deepEqual(agentTrace, ["aiAct"], "停止信号之后不为新的 step 调模型，也不执行 agent.destroy");
    assert.deepEqual(trace.slice(trace.indexOf("emit:step_started") + 1),
      ["act:aborted", "emit:session_closed", "snapshotReport", "drain:6000", "exit:0", "resolved:0"],
      "在途的 act 先于会话释放被中止；除收尾序列的中断兜底上传与排空之外没有新发起的上传；runScope 在收尾序列退出之后才结束");
    assert.deepEqual(types(events), ["session_opened", "scope_started", "scenario_started", "step_started", "session_closed"]);
    assert.deepEqual(fs.readdirSync(dir), ["report.html"], "运行目录保留，在途 step 的 evidence 不再写出");
  });
});

// 桌面执行窗口的中止信号（ADR 0051 决策 5「进入终结之后主流程让位」①）：直接驱动真实的桌面实现，只换掉控制面与 CDP 建连。

/** 一个已就绪的桌面接缝实现；trace 记控制面的 start / stop。 */
async function readyDesktopSurface(trace: string[]) {
  const { createDesktopSurface } = await import("./surface-desktop.mjs");
  const { FINALIZING_ACT_MESSAGE } = await import("./surface.mjs");
  const surface = createDesktopSurface(surfaceDeps(), desktopHooks({}, fakePage, { client: fakeAgentCore({ trace }).client }));
  assert.ok((await surface.acquire()).ready, "桌面接缝应就绪");
  return { surface, FINALIZING_ACT_MESSAGE };
}

test("桌面执行窗口：interrupt 释放一进入就中止在途 act 的信号（排在会话 Stop 之前），act 以中止失败返回", async () => {
  const trace: string[] = [];
  const { surface, FINALIZING_ACT_MESSAGE } = await readyDesktopSurface(trace);
  let inflight: AbortSignal | undefined;
  const executing = surface.execute((s) => new Promise<never>((_resolve, reject) => {
    inflight = s;
    s.addEventListener("abort", () => { trace.push("act:aborted"); reject(s.reason); }, { once: true });
  }));
  assert.ok(inflight instanceof AbortSignal, "run 收到本次 act 的中止信号");
  assert.equal(inflight.aborted, false);
  const releasing = surface.release("interrupt");
  assert.equal(inflight.aborted, true, "调用的那一刻即中止，不等会话 Stop");
  await assert.rejects(executing, (e: Error) => e.message === FINALIZING_ACT_MESSAGE);
  assert.equal((await releasing).releaseFailed, false);
  assert.deepEqual(trace.filter((t) => !t.startsWith("start:")), ["act:aborted", "stop:sess-1"]);
});

test("桌面执行窗口：不进入终结的 act 信号始终未中止；run 返回或抛出之后不再持有它，之后的 interrupt 释放不中止已结束的 act", async () => {
  const { surface } = await readyDesktopSurface([]);
  const seen: AbortSignal[] = [];
  assert.equal(await surface.execute(async (s) => { seen.push(s); return "done"; }), "done", "run 的返回值原样交回");
  await assert.rejects(surface.execute(async (s) => { seen.push(s); throw new Error("AI boom"); }), /AI boom/, "run 的异常原样抛出");
  assert.equal(seen.length, 2);
  assert.notStrictEqual(seen[0], seen[1], "每次 act 一个新的中止信号");
  assert.deepEqual(seen.map((s) => s.aborted), [false, false], "非终结路径的 act 不被中止");
  await surface.release("interrupt");
  assert.deepEqual(seen.map((s) => s.aborted), [false, false], "已结束的窗口不再被引用，终结只中止在途的 act");
});

test("桌面执行窗口：进入终结之后才打开的窗口，信号一开始即已中止（与设备的守卫在 shutdown 之后打开窗口同一处置）", async () => {
  const { surface, FINALIZING_ACT_MESSAGE } = await readyDesktopSurface([]);
  await surface.release("interrupt");
  let late: AbortSignal | undefined;
  await assert.rejects(surface.execute(async (s) => { late = s; s.throwIfAborted(); }),
    (e: Error) => e.message === FINALIZING_ACT_MESSAGE);
  assert.equal(late?.aborted, true);
});

test("runStep（桌面）：AI 动作把执行窗口的中止信号作为 aiAct 的 abortSignal 传入", async () => {
  const { runStep } = await importMod();
  const got: Array<AbortSignal | undefined> = [];
  const agent = { aiAct: async (_prompt: string, opts?: { abortSignal?: AbortSignal }) => { got.push(opts?.abortSignal); } } as any;
  assert.equal(await runStep(await desktopSeam(agent), "sc:0", step("When", '"点击提交"'), 1, testSink), "passed");
  assert.equal(got.length, 1);
  assert.ok(got[0] instanceof AbortSignal);
  assert.equal(got[0].aborted, false);
});

test("让位·正常收尾的释放进行中收到停止信号：释放返回之后不发 scope_done、不排空、不 flush，运行目录保留", async () => {
  const { runScope } = await importMod();
  await withRunDir(async (dir) => {
    const reportFile = path.join(dir, "report.html");
    fs.writeFileSync(reportFile, "<html>");
    const stop = slowStopCore();
    const { createSurface } = desktopFactory(scopeAgent({ reportFile }), { core: stop.core });
    const { io, trace, events, signal } = scopeIo(createSurface);
    traceUploads(io, trace);
    const running = traced(runScope(aJob([{ id: "f:1", steps: [step("When", '"做事"')] }]), io), trace);
    await until(stop.asked);  // 正常收尾的释放已发出 Stop、应答未回
    signal();
    stop.answer();
    assert.equal(await running, 0);
    assert.deepEqual(trace.slice(trace.indexOf("emit:scenario_done") + 1),
      ["snapshotLogs", "toReportRef:report.html", "emit:session_closed", "snapshotReport", "drain:6000", "exit:0", "resolved:0"],
      "释放汇入进行中的那次终结；之后只剩收尾序列的中断兜底上传与排空");
    assert.ok(!types(events).includes("scope_done"));
    assert.equal(stop.core.stops.length, 1, "同一会话只发一次 Stop");
    assert.ok(fs.existsSync(reportFile), "运行目录没有被删除，收尾序列读得到报告");
  });
});

test("让位·agent.destroy 在途时收到停止信号：destroy 返回之后 scope 级报告上传不再开始", async () => {
  const { runScope } = await importMod();
  await withRunDir(async (dir) => {
    const reportFile = path.join(dir, "report.html");
    fs.writeFileSync(reportFile, "<html>");
    let destroying = false;
    let finishDestroy!: () => void;
    const destroyGate = new Promise<void>((r) => { finishDestroy = r; });
    const agent = { ...scopeAgent({ reportFile }), destroy: async () => { destroying = true; await destroyGate; } };
    const { createSurface } = desktopFactory(agent);
    const { io, trace, events, signal, exited } = scopeIo(createSurface);
    traceUploads(io, trace);
    const running = traced(runScope(aJob([{ id: "f:1", steps: [step("When", '"做事"')] }]), io), trace);
    await until(() => destroying);
    signal();
    await until(() => exited() !== undefined);
    finishDestroy();
    assert.equal(await running, 0);
    assert.ok(!trace.includes("toReportRef:report.html"), trace.join(" "));
    assert.deepEqual(trace.slice(trace.indexOf("snapshotLogs") + 1),
      ["emit:session_closed", "snapshotReport", "drain:6000", "exit:0", "resolved:0"]);
    assert.ok(!types(events).includes("scope_done"));
  });
});

test("让位·诊断日志的提前上传在途时收到停止信号：在途的那次读到终结标志（不再发起下一个文件），之后不开始下一条 scenario", async () => {
  const { runScope } = await importMod();
  await withRunDir(async () => {
    const agentTrace: string[] = [];
    const { createSurface } = desktopFactory(scopeAgent({ trace: agentTrace }));
    const { io, trace, events, signal, exited } = scopeIo(createSurface);
    traceUploads(io, trace);
    let logStop: (() => boolean) | undefined;
    let finishLogs!: () => void;
    const logsGate = new Promise<void>((r) => { finishLogs = r; });
    io.uploader.snapshotLogs = async (_dir: string, _seen: unknown, _budget: number, stopRequested: () => boolean) => {
      trace.push("snapshotLogs"); logStop = stopRequested; await logsGate;
    };
    const running = traced(runScope(aJob([{ id: "f:1", steps: [step("When", '"一"')] }, { id: "f:2", steps: [step("When", '"二"')] }]), io), trace);
    await until(() => logStop !== undefined);
    assert.equal(logStop!(), false);
    signal();
    await until(() => exited() !== undefined);
    assert.equal(logStop!(), true, "在途的提前上传读到终结标志");
    finishLogs();
    assert.equal(await running, 0);
    assert.deepEqual(agentTrace, ["aiAct"], "第二条 scenario 不再开始");
    assert.deepEqual(trace.slice(trace.indexOf("snapshotLogs") + 1), ["emit:session_closed", "drain:6000", "exit:0", "resolved:0"]);
    assert.ok(!types(events).includes("scope_done"));
  });
});

test("让位·scope 级报告上传在途时收到停止信号：在途的上传不中止，之后不排空、不 flush", async () => {
  const { runScope } = await importMod();
  await withRunDir(async (dir) => {
    const reportFile = path.join(dir, "report.html");
    fs.writeFileSync(reportFile, "<html>");
    const { createSurface } = desktopFactory(scopeAgent({ reportFile }));
    const { io, trace, events, signal, exited } = scopeIo(createSurface);
    traceUploads(io, trace);
    let uploading = false;
    let finishUpload!: () => void;
    const uploadGate = new Promise<void>((r) => { finishUpload = r; });
    const recordRef = io.uploader.toReportRef;
    io.uploader.toReportRef = async (p: string) => {
      const ref = await recordRef(p);
      if (path.basename(p) === "report.html") { uploading = true; await uploadGate; }
      return ref;
    };
    const running = traced(runScope(aJob([{ id: "f:1", steps: [step("When", '"做事"')] }]), io), trace);
    await until(() => uploading);
    signal();
    await until(() => exited() !== undefined);
    finishUpload();
    assert.equal(await running, 0);
    assert.deepEqual(trace.slice(trace.indexOf("toReportRef:report.html") + 1),
      ["emit:session_closed", "snapshotReport", "drain:6000", "exit:0", "resolved:0"]);
    assert.ok(!types(events).includes("scope_done"));
    assert.ok(fs.existsSync(reportFile));
  });
});

test("让位·scope 末的排空在途时收到停止信号：排空返回之后不 flush；排不完的那句改用不跟 flush 的说法（截图已放弃）", async () => {
  const { runScope } = await importMod();
  await withRunDir(async () => {
    const { createSurface } = desktopFactory(scopeAgent());
    const { io, trace, signal, exited } = scopeIo(createSurface);
    let finishDrain!: () => void;
    const drainGate = new Promise<void>((r) => { finishDrain = r; });
    io.uploader.drain = async (ms: number) => {
      trace.push(`drain:${ms}`);
      if (ms === 30_000) { await drainGate; return false; }  // 正常收尾的排空：在途、最终没排完
      return true;
    };
    const lines: string[] = [];
    const write = process.stderr.write;
    (process.stderr as any).write = (chunk: unknown) => { lines.push(String(chunk)); return true; };
    try {
      const running = traced(runScope(aJob([{ id: "f:1", steps: [step("When", '"做事"')] }]), io), trace);
      await until(() => trace.includes("drain:30000"));
      signal();
      await until(() => exited() !== undefined);
      finishDrain();
      assert.equal(await running, 0);
    } finally {
      process.stderr.write = write;
    }
    assert.ok(!trace.includes("flush"), trace.join(" "));
    const drained = lines.filter((l) => l.includes("部分证据截图未能在收尾预算内传完"));
    assert.equal(drained.length, 1, lines.join(""));
    assert.ok(drained[0].includes("已放弃") && !drained[0].includes("改由收尾"), `让位之后不再 flush，不许承诺收尾再传：${drained[0]}`);
  });
});

test("让位·整目录 flush 在途时收到停止信号：flush 读到终结标志；runScope 不以自己的结论先返回，等收尾序列退出之后才结束", async () => {
  const { runScope } = await importMod();
  await withRunDir(async () => {
    const { createSurface } = desktopFactory(scopeAgent({ reportFile: "/tmp/run/report.html" }));
    const { io, trace, signal } = scopeIo(createSurface);
    let flushStop: (() => boolean) | undefined;
    let finishFlush!: () => void;
    const flushGate = new Promise<void>((r) => { finishFlush = r; });
    io.uploader.flushAndCleanup = async (_root: string, stopRequested: () => boolean) => {
      trace.push("flush"); flushStop = stopRequested; await flushGate;
    };
    let signalled = false;
    let finishSnapshot!: () => void;
    const snapshotGate = new Promise<void>((r) => { finishSnapshot = r; });
    io.uploader.snapshotReport = async () => { trace.push("snapshotReport"); if (signalled) await snapshotGate; };
    const running = traced(runScope(aJob([{ id: "f:1", steps: [step("When", '"做事"')] }]), io), trace);
    await until(() => flushStop !== undefined);
    assert.equal(flushStop!(), false);
    signalled = true;
    signal();
    await until(() => trace.filter((t) => t === "snapshotReport").length > 0);  // 收尾序列停在中断兜底上传
    assert.equal(flushStop!(), true, "在途的 flush 读到终结标志：不再发起下一个文件、不删目录");
    finishFlush();
    await new Promise((r) => setTimeout(r, 20));
    assert.ok(!trace.some((t) => t.startsWith("resolved:")), "flush 返回之后主流程不以自己的结论返回，等收尾序列");
    finishSnapshot();
    assert.equal(await running, 0);
    assert.deepEqual(trace.slice(trace.indexOf("flush") + 1), ["snapshotReport", "drain:6000", "exit:0", "resolved:0"]);
  });
});

test("让位·桌面建连成功返回时已进入终结：不交出被测对象、不预热、不发 scope_started，runScope 以收尾序列的退出码结束", async () => {
  const { runScope } = await importMod();
  const gotos: string[] = [];
  const page = { goto: async (u: string) => { gotos.push(u); return { status: () => 200 }; } };
  let connecting = false;
  let finishConnect!: () => void;
  const connectGate = new Promise<void>((r) => { finishConnect = r; });
  const { core, createSurface } = desktopFactory(scopeAgent(), {
    page, hooks: { connectOverCDP: async () => { connecting = true; await connectGate; return fakeBrowser(page); } },
  });
  const { io, trace, events, signal, exited } = scopeIo(createSurface, { warmupUrl: "https://tunnel.example/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=t" });
  const running = traced(runScope(aJob([{ id: "f:1", steps: [step("When", '"做事"')] }]), io), trace);
  await until(() => connecting);  // Start 已返回、CDP 握手在途
  signal();
  await until(() => exited() !== undefined);
  finishConnect();  // 建连在会话停止之后成功返回
  assert.equal(await running, 0);
  assert.deepEqual(gotos, [], "不预热、不导航");
  assert.deepEqual(types(events), ["session_opened", "session_closed"], "不发 scope_started");
  assert.deepEqual(core.names.length, 1);
  assert.ok(trace.indexOf("exit:0") < trace.indexOf("resolved:0"), trace.join(" "));
});

test("让位·异常出口的释放进行中收到停止信号：排空不再开始、scope_done 不发，runScope 等收尾序列退出之后以它的退出码结束", async () => {
  const { runScope } = await importMod();
  const W = await import("../lib/tunnel-warmup.mjs");
  const page = { goto: async () => ({ status: () => 200 }), title: async () => W.WARMUP_TITLES.denied, url: () => "about:blank" };
  const stop = slowStopCore();
  const { createSurface } = desktopFactory(scopeAgent({ reportFile: "/tmp/run/report.html" }), { core: stop.core, page });
  const { io, trace, events, signal } = scopeIo(createSurface, { warmupUrl: "https://tunnel.example/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=t" });
  let finishSnapshot!: () => void;
  const snapshotGate = new Promise<void>((r) => { finishSnapshot = r; });
  io.uploader.snapshotReport = async () => { trace.push("snapshotReport"); await snapshotGate; };
  const running = traced(runScope(aJob([{ id: "f:1", steps: [step("When", '"做事"')] }]), io), trace);
  await until(stop.asked);  // 预热失败，异常出口的释放已发出 Stop
  signal();
  stop.answer();
  await until(() => trace.includes("snapshotReport"));
  await new Promise((r) => setTimeout(r, 20));
  assert.ok(!trace.some((t) => t.startsWith("resolved:")), "异常出口不以自己的结论先返回");
  finishSnapshot();
  assert.equal(await running, 0);
  assert.deepEqual(types(events), ["session_opened", "session_closed"], "scope_done 已被门控");
  assert.deepEqual(trace.filter((t) => t.startsWith("drain:")), ["drain:6000"], "只有收尾序列排空一次，异常出口的排空不再开始");
  assert.ok(trace.indexOf("exit:0") < trace.indexOf("resolved:0"), trace.join(" "));
});

test("让位·异常出口的释放进行中收到停止信号、异常随后原样重抛：runScope 不把异常抛给入口，等收尾序列退出之后以它的退出码结束", async () => {
  const { runScope } = await importMod();
  const stop = slowStopCore();
  const { createSurface } = desktopFactory(scopeAgent(), { core: stop.core });
  const { io, trace, events, signal } = scopeIo(createSurface);
  // scope_started 写出失败是异常出口原样重抛的那一类（不是预热失败、也不是建连重试耗尽）
  const emit = io.emit;
  io.emit = async (e: any) => { await emit(e); if (e.type === "scope_started") throw new Error("事件出口写入失败"); };
  const running = traced(runScope(aJob([{ id: "f:1", steps: [step("When", '"做事"')] }]), io), trace);
  await until(stop.asked);  // 异常出口的释放已发出 Stop、应答未回
  signal();
  stop.answer();
  assert.equal(await running, 0, "异常不交给入口：入口的 fatal 出口会以 1 退出、截断收尾序列");
  assert.deepEqual(types(events), ["session_opened", "scope_started", "session_closed"]);
  assert.deepEqual(trace.filter((t) => t.startsWith("drain:")), ["drain:6000"], "只有收尾序列排空一次");
  assert.ok(trace.indexOf("exit:0") < trace.indexOf("resolved:0"), trace.join(" "));
});

test("形态完整的桌面 job、不设 RUN_ID：真实入口在建会话之前以 1 退出，标准输出为空（不发事件），标准错误恰是点名缺这个变量与 worker 的两条启动途径的一行；AWS 端点指向不通的端口与指向记下请求的假端点都一样，假端点一个请求也没有收到（真子进程）", async () => {
  const fixture = path.resolve(import.meta.dirname, "..", "..", "..", "fixtures", "job-lines.json");
  const job = { ...JSON.parse(fs.readFileSync(fixture, "utf-8")).jobs.desktop, engine: "midscene" };
  const requests: string[] = [];
  const server = http.createServer((req, res) => {
    requests.push(`${req.method} ${req.url} ${String(req.headers["x-amz-target"] ?? "")}`);
    req.resume();
    req.on("end", () => { res.writeHead(500, { "Content-Type": "application/json" }); res.end("{}"); });
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address() as AddressInfo;
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-no-run-id-"));
  try {
    for (const endpoint of ["http://127.0.0.1:9", `http://127.0.0.1:${port}`]) {
      const env = workerEnv({
        HOME: dir, AWS_CONFIG_FILE: path.join(dir, "absent"), AWS_SHARED_CREDENTIALS_FILE: path.join(dir, "absent"),
        AWS_REGION: "us-east-1", AWS_ACCESS_KEY_ID: "test-access-key", AWS_SECRET_ACCESS_KEY: "test-secret-key", AWS_ENDPOINT_URL: endpoint,
      });
      assert.deepStrictEqual(await midsceneWorkerExit([], { stdin: JSON.stringify(job) + "\n", env, cwd: dir }), {
        code: 1, signal: null, stdout: "",
        stderr: "worker fatal: Error: 缺少环境变量 RUN_ID（本次运行的编号），无法为浏览器会话或远程访问会话命名。"
          + "worker 应由 gherkai 命令行工具或云端后端启动，两者都会设置该变量。\n",
      }, endpoint);
    }
    assert.deepStrictEqual(requests, []);
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("exitAfterFailure：ScopeTerminationError（会话预热失败）同样先释放、再排空、再发 scope_done；接缝给了产物链接才带 reportRefs", async () => {
  const { exitAfterFailure, ScopeTerminationError } = await importMod();
  const trace: string[] = []; const events: Record<string, unknown>[] = [];
  const failure = { errorType: "engine_error" as const, message: "预热无法确认" };
  assert.equal(await exitAfterFailure(new ScopeTerminationError(failure), exitDeps({ trace, events } as any)), 0);
  assert.deepEqual(trace, ["cleanup", "drain", "emit:scope_done"]);
  assert.deepEqual(events[0], { type: "scope_done", scopeId: "s", sessionId: "sess-1", status: "error", errorType: "engine_error", message: "预热无法确认" });
  const refs = [{ kind: "device_session", ref: "file:///tmp/device-session.json" }];
  const events2: Record<string, unknown>[] = [];
  await exitAfterFailure(new ScopeTerminationError(failure), exitDeps({ trace: [], events: events2, reportRefs: () => refs } as any));
  assert.deepEqual(events2[0].reportRefs, refs);
  const events3: Record<string, unknown>[] = [];
  await exitAfterFailure(new ScopeTerminationError(failure), exitDeps({ trace: [], events: events3, reportRefs: () => [] } as any));
  assert.equal("reportRefs" in events3[0], false, "空链接不带这个键（桌面的这条事件逐字节不变）");
});

test("主入口的完整性判据对设备 job 同样成立：夹具里的 Android 网页 job 有额外请求头、没有预热地址 → 以 0 退出，标准输出恰是那一条 scope_done{precheck_failed}，标准错误恰是一行说明；建会话的请求一次也没有发出（真子进程，AWS 端点是本机回环上记下全部请求的假端点，不联网）", async () => {
  const fixture = path.resolve(import.meta.dirname, "..", "..", "..", "fixtures", "job-lines.json");
  const job = { ...JSON.parse(fs.readFileSync(fixture, "utf-8")).jobs.android_web, engine: "midscene" };
  assert.strictEqual(job.target.device, "android");
  // 建会话这一步的边界是发往 Device Farm 的请求（先列举设备、再建远程访问会话）：凭证、区域与 RUN_ID 都给齐、AWS 端点指向假端点，
  // worker 一旦去建会话，请求就落到这里（同一个 job 带上预热地址时，假端点先收到 ListDevices）
  const requests: string[] = [];
  const server = http.createServer((req, res) => {
    requests.push(`${req.method} ${req.url} ${String(req.headers["x-amz-target"] ?? "")}`);
    req.resume();
    req.on("end", () => { res.writeHead(500, { "Content-Type": "application/x-amz-json-1.1" }); res.end("{}"); });
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address() as AddressInfo;
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-warmup-incomplete-device-"));
  try {
    const env = workerEnv({
      HOME: dir, AWS_CONFIG_FILE: path.join(dir, "absent"), AWS_SHARED_CREDENTIALS_FILE: path.join(dir, "absent"),
      AWS_REGION: "us-east-1", AWS_ACCESS_KEY_ID: "test-access-key", AWS_SECRET_ACCESS_KEY: "test-secret-key",
      AWS_ENDPOINT_URL: `http://127.0.0.1:${port}`, RUN_ID: "20260629T141207Z-a3f9c1",
      GHERKAI_EXTRA_HTTP_HEADERS: '{"ngrok-skip-browser-warning": "1"}',
    });
    // 不设 EVENTS_FD，事件回落到标准输出：多出的任何一行（诊断文字、空行）交给 core 都是协议违约
    assert.deepStrictEqual(await midsceneWorkerExit([], { stdin: JSON.stringify(job) + "\n", env, cwd: dir }), {
      code: 0, signal: null,
      stdout: '{"type":"scope_done","scopeId":"aw","status":"error","errorType":"precheck_failed","message":"后端没有传来会话预热地址，没有执行这个 job。"}\n',
      stderr: "worker: precheck failed — 后端没有传来会话预热地址，没有执行这个 job。\n",
    });
    assert.deepStrictEqual(requests, []);
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("应用目标的 job、读安装包的 HeadObject 回 403：真实入口以 0 退出，标准输出恰是那一条 scope_done{precheck_failed}、说明是没有读取权限那一句（不提版本），标准错误恰是一行；发出的请求整份只有那一次 HeadObject，Device Farm 一次也没有调用（真子进程，AWS 端点是本机回环上记下全部请求的假端点，不联网）", async () => {
  const fixture = path.resolve(import.meta.dirname, "..", "..", "..", "fixtures", "job-lines.json");
  const job = { ...JSON.parse(fs.readFileSync(fixture, "utf-8")).jobs.ios_app, engine: "midscene" };
  assert.deepStrictEqual([job.target.uiKind, job.target.app.bucket, job.target.app.key], ["app", "b", "apps/sha/shop.ipa"]);
  // 假端点对 HEAD 一律回 403（存储桶拒绝读取），其余请求回 500；Device Farm 的请求带 x-amz-target，一旦发出就记在这里
  const requests: string[] = [];
  const server = http.createServer((req, res) => {
    requests.push(`${req.method} ${req.url} ${String(req.headers["x-amz-target"] ?? "")}`);
    req.resume();
    req.on("end", () => {
      res.writeHead(req.method === "HEAD" ? 403 : 500, { "Content-Type": "application/x-amz-json-1.1" });
      res.end(req.method === "HEAD" ? undefined : "{}");
    });
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address() as AddressInfo;
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-app-forbidden-"));
  try {
    const env = workerEnv({
      HOME: dir, AWS_CONFIG_FILE: path.join(dir, "absent"), AWS_SHARED_CREDENTIALS_FILE: path.join(dir, "absent"),
      AWS_REGION: "us-east-1", AWS_ACCESS_KEY_ID: "test-access-key", AWS_SECRET_ACCESS_KEY: "test-secret-key",
      AWS_ENDPOINT_URL: `http://127.0.0.1:${port}`, RUN_ID: "20260629T141207Z-a3f9c1",
    });
    const forbidden = "没有读取安装包的权限，存储桶拒绝了读取请求：使用云端后端时，读取安装包的是部署建立的 worker 任务角色，"
      + "请部署方确认它能读取产物桶里的这个安装包；使用本机后端时请确认当前凭证以及应用桶的访问策略和加密密钥允许读取这个安装包。核对后重新提交";
    assert.deepStrictEqual(await midsceneWorkerExit([], { stdin: JSON.stringify(job) + "\n", env, cwd: dir }), {
      code: 0, signal: null,
      stdout: `{"type":"scope_done","scopeId":"ia","sessionId":null,"status":"error","errorType":"precheck_failed","message":"${forbidden}","reportRefs":[]}\n`,
      stderr: `worker: target not ready — precheck_failed: ${forbidden}\n`,
    });
    assert.deepStrictEqual(requests, ["HEAD /b/apps/sha/shop.ipa "]);
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// 诊断流写错误不致命（ADR 0024 终止契约「诊断流写错误不致命」条）：父进程这端先关掉 stderr 的读端再喂 job，worker 的第一行诊断
// （预检失败那行）就撞上 EPIPE。没有错误监听时它变成 uncaughtException、worker 以非零退出且发不出 scope_done；有监听时丢弃这一行、
// 事件照常写到 EVENTS_FD、以 0 退出。job 记下的协议版本不是整数，以此触发预检失败：不建会话、不需要凭证；凭证与端点仍按上一条测试的方式隔离。
test("stderr 管道断开后诊断写失败只丢弃这一行：预检失败的 job 仍发 scope_done 并以 0 退出", { timeout: 120_000 }, async () => {
  const fixture = path.resolve(import.meta.dirname, "..", "..", "..", "fixtures", "job-lines.json");
  const job = { ...JSON.parse(fs.readFileSync(fixture, "utf-8")).jobs.desktop, engine: "midscene", schemaVersion: "0" };
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-stderr-epipe-"));
  const eventsPath = path.join(dir, "events.jsonl");
  const eventsFd = fs.openSync(eventsPath, "w");
  try {
    const env: Record<string, string> = {};
    for (const k of ["PATH", "TMPDIR", "LANG", "LC_ALL"]) if (process.env[k] !== undefined) env[k] = process.env[k]!;
    Object.assign(env, {
      HOME: dir,
      AWS_CONFIG_FILE: path.join(dir, "aws-config-absent"),
      AWS_SHARED_CREDENTIALS_FILE: path.join(dir, "aws-credentials-absent"),
      AWS_EC2_METADATA_DISABLED: "true",
      AWS_REGION: "us-east-1",
      AWS_ACCESS_KEY_ID: "test-access-key",
      AWS_SECRET_ACCESS_KEY: "test-secret-key",
      AWS_ENDPOINT_URL: "http://127.0.0.1:9",
      RUN_ID: "20260629T141207Z-a3f9c1",
      EVENTS_FD: "3",
    });
    const proc = spawn(process.execPath, ["--import", import.meta.resolve("tsx"), path.join(import.meta.dirname, "..", "bin.mts")],
      { env, cwd: dir, stdio: ["pipe", "pipe", "pipe", eventsFd] });
    const out: Buffer[] = [];
    proc.stdout.on("data", (c) => out.push(c));
    proc.stderr.destroy();  // 父进程这端关掉读端：worker 之后每次写 stderr 都是 EPIPE
    const code: number = await new Promise((resolve) => {
      proc.on("close", resolve);
      proc.stdin.end(JSON.stringify(job) + "\n");
    });
    const events = fs.readFileSync(eventsPath, "utf-8").split("\n").filter(Boolean).map((l) => JSON.parse(l));
    assert.equal(code, 0, `应以 0 结束，stdout=${Buffer.concat(out).toString("utf-8")}`);
    assert.deepEqual(events.map((e) => e.type), ["scope_done"]);
    assert.equal(events[0].status, "error");
    assert.equal(events[0].errorType, "precheck_failed");
  } finally {
    fs.closeSync(eventsFd);
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// AgentCore 浏览器会话超时按 job 的墙钟预算设定（ADR 0024 终止契约「泄漏兜底」条）：有预算时 Start 带 sessionTimeoutSeconds，取预算加 120 秒余量。
test("job 有墙钟预算时 StartBrowserSession 带 sessionTimeoutSeconds（预算加余量）", async () => {
  const { runScope } = await importMod();
  const prevRunDir = process.env.MIDSCENE_RUN_DIR;
  process.env.MIDSCENE_RUN_DIR = fs.mkdtempSync(path.join(os.tmpdir(), "seam-run-"));
  try {
    const { core, createSurface } = desktopFactory(scopeAgent());
    const { io, events } = scopeIo(createSurface);
    assert.equal(await runScope({ ...aJob([{ id: "f:1", steps: [step("When", '"做事"')] }]), timeoutS: 300 }, io), 0);
    assert.deepEqual(core.timeouts, [420]);
    assert.equal(types(events).at(-1), "scope_done");
  } finally {
    if (prevRunDir === undefined) delete process.env.MIDSCENE_RUN_DIR; else process.env.MIDSCENE_RUN_DIR = prevRunDir;
  }
});
