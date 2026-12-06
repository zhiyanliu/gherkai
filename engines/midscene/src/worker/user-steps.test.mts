// 使用方 steps/ 目录加载的单测（ADR 0037 决策 4）——遍历规则 + 两条 fail-loud。
// 运行：npm test（node --import tsx --test "src/**/*.test.mts"）。
//
// **分两层，刻意**：
//   - 纯逻辑层（遍历排序/扩展名过滤、注入 importer+size 后的 fail-loud 判定）→ 注入依赖、不碰真 ESM 加载器；
//   - **真实运行层**（文件末）→ spawn 真入口 `bin.mts`、真 temp 目录（repo 外）、真 dynamic import：裸 specifier
//     `@gherkai/worker-midscene` 的 resolve hook 与「同一模块实例」这两条**只在真 loader 里成立**，
//     注 fake 的单测看不见（ADR 0037 实测项 3 明写「在 repo 内预演会被 repo 自己的 node_modules 掩盖成假绿」）。
import { test } from "node:test";
import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { pathToFileURL } from "node:url";
import { collectStepFiles, loadUserSteps } from "./user-steps.mjs";
import { midsceneWorkerExit, workerEnv, type WorkerExit } from "../../testing/worker-exit.mjs";  // 真实入口的整份出口

/** 抛出物的确切类型、说明与可枚举的自有属性，供与写出的期望整份相比。 */
function described(e: unknown): unknown {
  return e instanceof Error ? { ...e, type: e.constructor, message: e.message } : { thrown: e };
}
/** assert.throws 与 assert.rejects 的校验函数：抛出物与 expected 整份相等。 */
const exactly = (expected: unknown) => (e: unknown): true => {
  assert.deepStrictEqual(described(e), expected);
  return true;
};

function tmpSteps(files: Record<string, string>): string {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-steps-test-"));
  for (const [rel, content] of Object.entries(files)) {
    const p = path.join(root, rel);
    fs.mkdirSync(path.dirname(p), { recursive: true });
    fs.writeFileSync(p, content);
  }
  return root;
}

// ---- 遍历规则：排序、递归、扩展名、排除 _* 与 *.test.* ----
test("collectStepFiles: 排序递归、只取 .mts/.mjs、排除 _* 与 *.test.*", () => {
  const root = tmpSteps({
    "b.mts": "", "a.mjs": "", "a.test.mts": "", "notes.md": "", "old.ts": "",
    "_helpers.mts": "", "m/_shared.mjs": "",   // 辅助模块面（不自动加载，供 step 文件相对 import）
    "_pages/selectors.mts": "", "_pages/deep/more.mjs": "",   // 目录形态的辅助模块：`_` 在路径任一段即整棵跳过
    "z/deep/x.mts": "", "m/y.mjs": "", "m/y.test.mjs": "",
  });
  // 临时目录每次执行都不同：期望的路径以用例的临时目录拼出
  assert.deepStrictEqual(collectStepFiles(root),
    [path.join(root, "a.mjs"), path.join(root, "b.mts"), path.join(root, "m", "y.mjs"), path.join(root, "z", "deep", "x.mts")]);
});

// steps 根与它旁边的 `shared/` 同建在一个临时目录下：链接目标放在 steps 根之外，才是使用方共用文件的真实形态。
function tmpStepsWithShared(shared: Record<string, string>): { steps: string; shared: string } {
  const base = fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-steps-link-test-"));
  const steps = path.join(base, "steps");
  const sharedDir = path.join(base, "shared");
  fs.mkdirSync(steps);
  fs.mkdirSync(sharedDir);
  for (const [rel, content] of Object.entries(shared)) {
    const p = path.join(sharedDir, rel);
    fs.mkdirSync(path.dirname(p), { recursive: true });
    fs.writeFileSync(p, content);
  }
  return { steps, shared: sharedDir };
}

test("collectStepFiles: 指向文件的符号链接收进清单，指向目录的不进入，`_*` 链接不收（与 Nova 侧 rglob 对称）", () => {
  const { steps, shared } = tmpStepsWithShared({
    "login.mts": "", "helper.mts": "", "dir/inner.mts": "",
  });
  fs.writeFileSync(path.join(steps, "plain.mts"), "");
  fs.symlinkSync(path.join(shared, "login.mts"), path.join(steps, "login.mts"));      // 指向文件：收
  fs.symlinkSync(path.join(shared, "helper.mts"), path.join(steps, "_helper.mts"));   // `_` 前缀：辅助模块面，不收
  fs.symlinkSync(path.join(shared, "dir"), path.join(steps, "linkdir"));              // 指向目录：不进入
  fs.symlinkSync(path.join(shared, "gone.mts"), path.join(steps, "gone.mts"));        // 悬空、名字通过筛选：收，交给 import 失败点名
  fs.symlinkSync(path.join(shared, "notes.txt"), path.join(steps, "notes.txt"));      // 悬空、名字不通过筛选：不收、也不报错
  // 期望的路径以用例的临时目录拼出（临时目录每次执行都不同）
  assert.deepStrictEqual(collectStepFiles(steps), [path.join(steps, "gone.mts"), path.join(steps, "login.mts"), path.join(steps, "plain.mts")]);
});

test("collectStepFiles: 名字通过筛选却指向目录的符号链接 → 点名报错，不静默跳过（Nova 侧对同名目录同样起不来）", () => {
  const { steps, shared } = tmpStepsWithShared({ "dir/inner.mts": "" });
  fs.writeFileSync(path.join(steps, "plain.mts"), "");
  fs.symlinkSync(path.join(shared, "dir"), path.join(steps, "odd.mts"));
  assert.throws(() => collectStepFiles(steps),
    exactly({ type: Error, message: `steps 文件加载失败 ${path.join(steps, "odd.mts")}：它是指向目录的符号链接` }));
});

test("loadUserSteps: _* 辅助模块（文件与目录两形态）不进加载清单（ADR 0037 决策 4）", async () => {
  // 辅助模块（页面对象/选择器常量）一条 step 都不注册，若被自动加载就会撞上零注册 fail-loud。
  const root = tmpSteps({ "_helpers.mts": "", "_pages/selectors.mts": "", "a.mts": "" });
  let n = 0;
  const imported: string[] = [];
  const logged: string[] = [];
  const files = await loadUserSteps({
    stepsDir: root,
    importer: async (url) => { imported.push(url); n += 1; },   // 每个被加载的文件都让 size 涨一格：这条只锁住「辅助模块不进加载清单」；守卫本身由下面的真实运行那条锁住（fake 下守卫永不开火）
    size: () => n,
    logFn: (m) => { logged.push(m); },
  });
  // 加载清单、交给 importer 的模块地址与诊断行整份比对：路径以用例的临时目录拼出，importer 收到的是文件的 file URL
  assert.deepStrictEqual({ files, imported, logged }, {
    files: [path.join(root, "a.mts")],
    imported: [pathToFileURL(path.join(root, "a.mts")).href],
    logged: [`worker: 已加载使用方 steps 1 个文件（${root}）`],
  });
});

// ---- env 未设 / 目录缺失 ----
test("loadUserSteps: stepsDir 未给 → no-op（返回空）", async () => {
  assert.deepEqual(await loadUserSteps({ stepsDir: undefined }), []);
});

test("loadUserSteps: 目录不存在 → 抛（尚未运行就被拒，不装作没有确定性 step）", async () => {
  const stepsDir = path.join(os.tmpdir(), "gherkai-not-here-" + Date.now());
  await assert.rejects(() => loadUserSteps({ stepsDir }), exactly({ type: Error, message: `GHERKAI_STEPS_DIR 不是目录：${stepsDir}` }));
});

// ---- fail-loud ①：import 失败 ----
test("loadUserSteps: 某文件 import 失败 → 抛，带文件名 + 原因压成一行", async () => {
  const root = tmpSteps({ "boom.mts": "" });
  const imported: string[] = [];
  await assert.rejects(
    () => loadUserSteps({
      stepsDir: root,
      importer: async (url) => { imported.push(url); throw new Error("Transform failed\n  第二行细节"); },
      size: () => 0,
    }),
    // 诊断是一行：原因的两行以「 | 」接起，第二行行首的空白一并去掉
    exactly({ type: Error, message: `steps 文件加载失败 ${path.join(root, "boom.mts")}：Transform failed | 第二行细节` }),
  );
  // importer 恰收到这个文件的 file URL 一次
  assert.deepStrictEqual(imported, [pathToFileURL(path.join(root, "boom.mts")).href]);
});

// ---- fail-loud ②：零注册（双实例守卫）----
test("loadUserSteps: 文件一条都没注册 → 抛并点名该文件（双实例守卫）", async () => {
  const root = tmpSteps({ "silent.mts": "" });
  const imported: string[] = [];
  await assert.rejects(
    () => loadUserSteps({ stepsDir: root, importer: async (url) => { imported.push(url); }, size: () => 7 }),
    exactly({ type: Error, message: `steps 文件 ${path.join(root, "silent.mts")} 一条确定性 step 都没注册——`
      + `请确认它 import 的是 "@gherkai/worker-midscene" 并在顶层调用了 deterministic(...)` }),
  );
  // importer 恰收到这个文件的 file URL 一次
  assert.deepStrictEqual(imported, [pathToFileURL(path.join(root, "silent.mts")).href]);
});

test("loadUserSteps: 每个文件都注册 → 返回加载清单（逐文件比对增量，非只看总量）", async () => {
  const root = tmpSteps({ "a.mts": "", "b.mts": "" });
  let n = 0;
  const imported: string[] = [];
  const logged: string[] = [];
  const files = await loadUserSteps({
    stepsDir: root,
    importer: async (url) => { imported.push(url); n += 1; },   // 每个文件注册一条
    size: () => n,
    logFn: (m) => { logged.push(m); },
  });
  // 加载清单、交给 importer 的模块地址与诊断行整份比对：路径以用例的临时目录拼出，每个文件按顺序以 file URL 交给 importer 一次
  assert.deepStrictEqual({ files, imported, logged }, {
    files: [path.join(root, "a.mts"), path.join(root, "b.mts")],
    imported: [pathToFileURL(path.join(root, "a.mts")).href, pathToFileURL(path.join(root, "b.mts")).href],
    logged: [`worker: 已加载使用方 steps 2 个文件（${root}）`],
  });
});

// ---- 真实运行层：起真入口的子进程，验 resolve hook + 同一注册表实例 + fail-loud 真触发 ----
// steps 目录建在 os.tmpdir()（**repo 外**）：目录里没有 node_modules、没有 package.json，
// 裸 specifier 只能靠 bin 注册的 resolve hook 解析——这正是「全局装 / npx」形态下使用方的真实处境。
// 子进程经 midsceneWorkerExit 起：`--import tsx` 传的是从测试文件解析出的**绝对 URL**，与 cwd 无关（`--import tsx` 的裸 specifier
// 会按 cwd 上溯 node_modules 解析，ADR 0037 决策 3 实测过的坑，而本测试刻意把 cwd 放在 repo 外）；也不靠 Node 的原生 type
// stripping（那要 Node ≥22.18，而包只声明 >=22）。环境只有 workerEnv 的几项加 GHERKAI_STEPS_DIR。
// 入口是自述入口 `--capabilities`（ADR 0036「5.」）：本文件的真实运行层要看的是「注册进了同一张表」，而表的清单是自述对象的
// `deterministic_steps` 键（没有独立的清单 flag）。
function runBin(stepsDir: string): Promise<WorkerExit> {
  // cwd 也在 repo 外：任何靠 cwd 上溯 node_modules 的解析都会现形
  return midsceneWorkerExit(["--capabilities"], { env: workerEnv({ GHERKAI_STEPS_DIR: stepsDir }), cwd: os.tmpdir() });
}

// 自述对象里与 steps 目录无关的部分（同 run-scope.test.mts 里整份自述那一条）：清单的第一项是内建导航，使用方的条目排在它之后
const WEB_AND_APP = ["web", "app"];
const BUILTIN_NAVIGATION = {
  pattern: String.raw`^[ \t\r\n\f\v\u00a0\u3000]*(?![^" \t\r\n\f\v\u00a0\u3000]*[.,;:!?)\]}。，、；：！？）】」』〉》］｝〕．…”’〗][ \t\r\n\f\v\u00a0\u3000]*$)(?<q1>"?)(?<url>[A-Za-z][A-Za-z0-9+.\-]*://[^" \t\r\n\f\v\u00a0\u3000]+)(?<q2>")?[ \t\r\n\f\v\u00a0\u3000]*$`,
  description: "内建导航：整句只是一个地址时直接打开它（网页目标只接受 http(s) 地址；应用目标上经 DeepLink 交给被测应用）",
  example: `Given "https://www.wikipedia.org/"`,
  keywords: ["Given", "When"],
  targets: [{ device: "desktop", ui_kinds: ["web"] }, { device: "android", ui_kinds: WEB_AND_APP }, { device: "ios", ui_kinds: WEB_AND_APP }],
};
/** 加载了 steps 目录之后的整份出口：以 0 退出，标准输出恰是一行自述对象（清单是内建导航加 userSteps），标准错误恰是加载那一行。 */
function loadedExit(stepsDir: string, files: number, userSteps: object[]): WorkerExit {
  const capabilities = {
    schema_version: 2, engine: "midscene", min_grace_s: 63.5,
    targets: [
      { device: "desktop", ui_kinds: ["web"] },
      { device: "android", ui_kinds: WEB_AND_APP, max_session_s: 8880 },
      { device: "ios", ui_kinds: WEB_AND_APP, max_session_s: 8880 },
    ],
    deterministic_steps: [BUILTIN_NAVIGATION, ...userSteps],
    model_id: "us.openai.gpt-5.6-terra", session_warmup: true,
  };
  return { code: 0, signal: null, stdout: JSON.stringify(capabilities) + "\n", stderr: `worker: 已加载使用方 steps ${files} 个文件（${stepsDir}）\n` };
}
/** 只有 playwright 句柄、没有写 keywords 的使用方条目：三种关键字都接，目标只有桌面网页。 */
function desktopStep(pattern: string, description: string, example: string): object {
  return { pattern, description, example, keywords: ["Given", "When", "Then"], targets: [{ device: "desktop", ui_kinds: ["web"] }] };
}
/** 加载 steps 目录失败的整份出口：以 1 退出，标准输出为空（没有半份能力声明），标准错误恰是 bin 的那一行 fatal。 */
function refusedExit(sentence: string): WorkerExit {
  return { code: 1, signal: null, stdout: "", stderr: `worker fatal: Error: ${sentence}\n` };
}

test("实际运行: repo 外 steps 目录里的 .mts/.mjs 注册进**同一张**注册表（裸 specifier 经 resolve hook）", async () => {
  const root = tmpSteps({
    "demo.mts": `import { deterministic } from "@gherkai/worker-midscene";
deterministic('自定义 step "(?<x>[^"]+)"', () => {}, { description: "d", example: "e" });\n`,
    "sub/nested.mjs": `import { deterministic } from "@gherkai/worker-midscene";
deterministic('嵌套 step', () => {}, { description: "d2", example: "e2" });\n`,
  });
  // 内建脚手架 + 两个使用方 step 同在一张表里（ADR 0036「真值单一」：注册表是内建加使用方）
  assert.deepStrictEqual(await runBin(root), loadedExit(root, 2, [
    desktopStep('自定义 step "(?<x>[^"]+)"', "d", "e"), desktopStep("嵌套 step", "d2", "e2"),
  ]));
});

test("实际运行: _* 辅助模块由 step 文件 import 后注册照样算（ESM 缓存不让零注册守卫误报）", async () => {
  // 真 loader 才照得出这条：注册发生在 `_shared.mts` 的顶层，`a.mts` 只是 import 它。若 `_shared.mts` 也被
  // 自动加载（排序在前），它先注册完、`a.mts` 命中 ESM 缓存不再注册、条数不涨 → 守卫会在 `a.mts` 上误开火。
  const root = tmpSteps({
    "_shared.mts": `import { deterministic } from "@gherkai/worker-midscene";
export const SUBMIT = "#submit";
deterministic('共享 step "(?<x>[^"]+)"', () => {}, { description: "d", example: "e" });\n`,
    "a.mts": `import { SUBMIT } from "./_shared.mts";
export const used = SUBMIT;\n`,
  });
  // 辅助模块不自动加载、注册经 import 链完成：加载清单只有 a.mts 一个文件
  assert.deepStrictEqual(await runBin(root), loadedExit(root, 1, [desktopStep('共享 step "(?<x>[^"]+)"', "d", "e")]));
});

test("实际运行: `_*` 目录里的辅助模块不自动加载（不撞零注册守卫），step 文件相对 import 它照样可用", async () => {
  // 按目录分组辅助模块是使用方的自然写法（`steps/_pages/` 放页面对象）。这类文件一条 step 都不注册，
  // 只判文件名的排除会把它收进加载清单 → 零注册守卫开火、worker 起不来，诊断还把人指向「双实例」，
  // 离真因极远。相对 import 这一半只有真 loader 照得出（合成路径/缓存都在真 ESM 里）。
  const root = tmpSteps({
    "_pages/selectors.mts": `export const SUBMIT = "#submit";\n`,
    "a.mts": `import { deterministic } from "@gherkai/worker-midscene";
import { SUBMIT } from "./_pages/selectors.mts";
deterministic('目录辅助模块 step "(?<x>[^"]+)"', () => { void SUBMIT; }, { description: "d", example: "e" });\n`,
  });
  assert.deepStrictEqual(await runBin(root), loadedExit(root, 1, [desktopStep('目录辅助模块 step "(?<x>[^"]+)"', "d", "e")]));
});

test("实际运行: 经符号链接放进 steps 目录的 .mts（目标在 steps 之外）注册进同一张注册表", async () => {
  // 链接目标的真实路径在 steps 根之外：Node 按真实路径定模块 URL，裸 specifier 仍要靠 resolve hook 解析。
  // 只判 `isFile()` 时这类文件被静默跳过、零注册守卫也不开火，同一份 steps/ 在 Nova 上注册、在这里落回 AI。
  const { steps, shared } = tmpStepsWithShared({
    "login.mts": `import { deterministic } from "@gherkai/worker-midscene";
deterministic('链接 step "(?<x>[^"]+)"', () => {}, { description: "d", example: "e" });\n`,
  });
  fs.symlinkSync(path.join(shared, "login.mts"), path.join(steps, "login.mts"));
  assert.deepStrictEqual(await runBin(steps), loadedExit(steps, 1, [desktopStep('链接 step "(?<x>[^"]+)"', "d", "e")]));
});

// 语法错的 steps 文件：说明的后半是 tsx 转译器的原话，点名的是文件按真实路径（/tmp 这类经符号链接的目录在这里是解析之后的路径）
// 改成 .ts 扩展名之后的名字
function syntaxErrorSentence(root: string): string {
  return `steps 文件加载失败 ${path.join(root, "broken.mts")}：Transform failed with 1 error: | `
    + `${path.join(fs.realpathSync(root), "broken.ts")}:2:0: ERROR: Unexpected end of file`;
}

test("实际运行: 语法错的 steps 文件 → 非零退出 + stderr 点名该文件（绝不静默跳过）", async () => {
  const root = tmpSteps({ "broken.mts": `import { deterministic } from "@gherkai/worker-midscene"; deterministic(\n` });
  assert.deepStrictEqual(await runBin(root), refusedExit(syntaxErrorSentence(root)));
});

test("实际运行: --capabilities 同样先加载 steps：语法错的目录 → 非零退出 + 点名 + stdout 不吐半份能力声明", async () => {
  // 两个非 job 入口对称（ADR 0037 决策 4）：能力自述本身不需要 steps，「反正用不上、把分支挪到加载之前」是很自然的
  // 想法——但那会让坏 steps 目录在 run 的下限查询这一步静默通过、到实际运行时才失败。Nova 侧有同样的用例，这里锁住位置契约。
  const root = tmpSteps({ "broken.mts": `import { deterministic } from "@gherkai/worker-midscene"; deterministic(\n` });
  assert.deepStrictEqual(await runBin(root), refusedExit(syntaxErrorSentence(root)));
});

// steps 文件抛出的异常说明里带换行：loadUserSteps 把说明的各行以「 | 」接成一行（CR、LF 与 CRLF 都算分行），fatal 那一行因此仍是一行
test("实际运行: steps 文件抛出说明里带换行的异常 → 以 1 结束，标准错误恰是一行 fatal，说明的两行以「 | 」接成一行（LF、CR、CRLF 同样）", async () => {
  const got = await Promise.all(["\\n", "\\r", "\\r\\n"].map(async (sep) => {
    const root = tmpSteps({ "bad.mjs": `throw new Error("第一行说明${sep}第二行细节");\n` });
    return [sep, root, await runBin(root)] as const;
  }));
  assert.deepStrictEqual(got, got.map(([sep, root]) =>
    [sep, root, refusedExit(`steps 文件加载失败 ${path.join(root, "bad.mjs")}：第一行说明 | 第二行细节`)]));
});

test("实际运行: 一条都不注册的 steps 文件 → 非零退出 + 点名（双实例守卫的显式失败）", async () => {
  const root = tmpSteps({ "noop.mts": "export const nothing = 1;\n" });
  assert.deepStrictEqual(await runBin(root), refusedExit(`steps 文件 ${path.join(root, "noop.mts")} 一条确定性 step 都没注册——`
    + `请确认它 import 的是 "@gherkai/worker-midscene" 并在顶层调用了 deterministic(...)`));
});

test("实际运行: 使用方 steps 文件用多句柄形态注册 → --capabilities 的 targets 带设备条目（ADR 0050 决策 1；0037 决策 4）", async () => {
  const root = tmpSteps({
    "multi.mts": `import { deterministic, DeterministicAssertion } from "@gherkai/worker-midscene";
import type { WebdriverCtx } from "@gherkai/worker-midscene";
deterministic('页面地址匹配 "(?<pattern>[^"]+)"', {
  playwright: ({ page }, { pattern }) => { if (!new RegExp(pattern).test(page.url())) throw new DeterministicAssertion("x"); },
  webdriver: [{ uiKinds: ["web"], requires: ["web_context"], handler: async (ctx: WebdriverCtx, { pattern }) =>
    ctx.withWebContext(async () => { if (!new RegExp(pattern).test(await ctx.driver.getUrl())) throw new DeterministicAssertion("x"); }) }],
}, { description: "d", example: 'Then 页面地址匹配 "/x"', keywords: ["Then"] });\n`,
  });
  assert.deepStrictEqual(await runBin(root), loadedExit(root, 1, [{
    pattern: '页面地址匹配 "(?<pattern>[^"]+)"', description: "d", example: 'Then 页面地址匹配 "/x"', keywords: ["Then"],
    targets: [
      { device: "desktop", ui_kinds: ["web"] },
      { device: "android", ui_kinds: ["web"], requires: ["web_context"] },
      { device: "ios", ui_kinds: ["web"], requires: ["web_context"] },
    ],
  }]));
});

test("实际运行: 注册期校验失败的 steps 文件（两个条目覆盖同一组合）→ 非零退出 + 点名该文件（ADR 0050 决策 1；0037 决策 4）", async () => {
  const root = tmpSteps({
    "overlap.mts": `import { deterministic } from "@gherkai/worker-midscene";
deterministic("重叠", { webdriver: [{ devices: ["android"], handler: () => {} }, { uiKinds: ["web"], devices: ["android"], handler: () => {} }] },
  { description: "d", example: "When 重叠" });\n`,
  });
  assert.deepStrictEqual(await runBin(root), refusedExit(`steps 文件加载失败 ${path.join(root, "overlap.mts")}：`
    + 'deterministic("重叠") 的两个 webdriver 条目覆盖同一个（设备, 界面类型）组合 android/web：一个 step 在一个目标上只能有一份实现，'
    + "不论 requires 是否相同"));
});

// 使用方 step 文件里一条注册的写法，与 worker 加载这个文件时报出的那一句。类型不对的几种（ADR 0036「边界与互链」节的注册契约一条）：
// description 是数字（含 0 与 NaN）、example 是列表（含空列表）、pattern 是正则对象、数字或数组，以及模式与 description 都不对；缺
// description 的对照：空串、省略这个键与 null。0 与空列表在 Python 里为假、NaN 在 JavaScript 里为假，这几格说的仍是类型那一句：缺只指
// 没有给出或是空串。与 Nova 侧 test_user_steps.py 的同一组用例逐字相同，只差模式的写法（这里是 JSON 字符串或使用方传入的那个值的字面
// 写法）与没有给出的写法（这里是省略这个键或 null，那边是 None）。数组的模式有 16 项、写成一行超过 80 个字符：字面写法仍在一行之内
const REGISTRATIONS: Record<string, [string, string]> = {
  numeric_description: ['deterministic("^数字说明$", () => {}, { description: 5, example: "When 数字说明" });',
    'deterministic("^数字说明$") 的 description 不是字符串：description 与 example 都要写成字符串'],
  zero_description: ['deterministic("^零说明$", () => {}, { description: 0, example: "When 零说明" });',
    'deterministic("^零说明$") 的 description 不是字符串：description 与 example 都要写成字符串'],
  nan_description: ['deterministic("^非数说明$", () => {}, { description: NaN, example: "When 非数说明" });',
    'deterministic("^非数说明$") 的 description 不是字符串：description 与 example 都要写成字符串'],
  list_example: ['deterministic("^列表示例$", () => {}, { description: "d", example: ["When 列表示例"] });',
    'deterministic("^列表示例$") 的 example 不是字符串：description 与 example 都要写成字符串'],
  empty_list_example: ['deterministic("^空列表示例$", () => {}, { description: "d", example: [] });',
    'deterministic("^空列表示例$") 的 example 不是字符串：description 与 example 都要写成字符串'],
  regexp_pattern: ['deterministic(/^编译好的$/, () => {}, { description: "d", example: "When 编译好的" });',
    "deterministic(/^编译好的$/) 的 pattern 不是字符串：模式要写成字符串形式的正则表达式，不传正则对象"],
  numeric_pattern: ['deterministic(5, () => {}, { description: "d", example: "When 5" });',
    "deterministic(5) 的 pattern 不是字符串：模式要写成字符串形式的正则表达式，不传正则对象"],
  list_pattern: ['deterministic(["^a$", "^b$", "^c$", "^d$", "^e$", "^f$", "^g$", "^h$", "^i$", "^j$", "^k$", "^l$", "^m$", "^n$", "^o$", '
    + '"^p$"], () => {}, { description: "d", example: "When a" });',
    "deterministic([ '^a$', '^b$', '^c$', '^d$', '^e$', '^f$', '^g$', '^h$', '^i$', '^j$', '^k$', '^l$', '^m$', '^n$', '^o$', '^p$' ]) "
    + "的 pattern 不是字符串：模式要写成字符串形式的正则表达式，不传正则对象"],
  // 模式先核：模式不是字符串、description 又是空的时，说的是模式那一句（缺元数据那一句要引用模式）
  regexp_pattern_and_empty_description: ['deterministic(/^编译好的$/, () => {}, { description: "", example: "When 编译好的" });',
    "deterministic(/^编译好的$/) 的 pattern 不是字符串：模式要写成字符串形式的正则表达式，不传正则对象"],
  empty_description: ['deterministic("^缺说明$", () => {}, { description: "", example: "When 缺说明" });',
    'deterministic("^缺说明$") 注册缺 description/example：两者必填——缺了这条 step 不会出现在能力清单里，feature 作者发现不了它'],
  // 缺先于类型核：省略的键与 null 都不是字符串，说的仍是缺的那一句
  omitted_description: ['deterministic("^无说明$", () => {}, { example: "When 无说明" });',
    'deterministic("^无说明$") 注册缺 description/example：两者必填——缺了这条 step 不会出现在能力清单里，feature 作者发现不了它'],
  null_description: ['deterministic("^空值说明$", () => {}, { description: null, example: "When 空值说明" });',
    'deterministic("^空值说明$") 注册缺 description/example：两者必填——缺了这条 step 不会出现在能力清单里，feature 作者发现不了它'],
};
// worker 的三个入口：参数与标准输入（job 模式接 /dev/null；匹配查询给一份合形态的输入，见得到拒绝出在加载 steps 目录、不在读输入）
const ENTRIES: Record<string, [string[], string | null]> = {
  capabilities: [["--capabilities"], null],
  match_steps: [["--match-steps"], '[{"keyword":"Given","text":"x"}]'],
  job: [[], null],
};

for (const [registration, [line, sentence]] of Object.entries(REGISTRATIONS)) {
  for (const [entry, [args, stdin]] of Object.entries(ENTRIES)) {
    test(`实际运行: 注册写法 ${registration} 的 steps 文件 → ${entry} 入口在加载 steps 目录时就以 1 结束，标准错误恰是点名文件与模式的一行`, async () => {
      // description 是数字、example 是列表、pattern 是正则对象、数字或数组（使用方的 step 文件加载时不经类型检查）：worker 在加载 steps
      // 目录时就拒绝，与缺 description 的注册走同一条出口（ADR 0036「边界与互链」节；ADR 0037 决策 4），标准输出为空、没有能力自述。
      const root = tmpSteps({ "bad.mjs": `import { deterministic } from "@gherkai/worker-midscene";\n${line}\n` });
      assert.deepStrictEqual(
        await midsceneWorkerExit(args, { stdin, env: workerEnv({ GHERKAI_STEPS_DIR: root }), cwd: os.tmpdir() }),
        { code: 1, signal: null, stdout: "", stderr: `worker fatal: Error: steps 文件加载失败 ${path.join(root, "bad.mjs")}：${sentence}\n` });
    });
  }
}

// 没有给出元数据的四种写法（ADR 0036「边界与互链」节的注册契约一条：「缺」指没有给出或是空串，两个引擎同一条规则）：第三个参数里省略
// example、省略 description、两项都省略、example 给空串。四种说的是同一句缺的那一句。与 Nova 侧 test_user_steps.py 的同一组用例对照：
// 模式里带单引号，那边 Python 的 repr 因此也写成双引号，前缀之后的这一句两边逐字相同
const MISSING_METADATA: Record<string, string> = {
  omitted_example: `deterministic("^打开'设置'页$", () => {}, { description: "打开设置页" });`,
  omitted_description: `deterministic("^打开'设置'页$", () => {}, { example: "Given 打开'设置'页" });`,
  omitted_both: `deterministic("^打开'设置'页$", () => {}, {});`,
  empty_example: `deterministic("^打开'设置'页$", () => {}, { description: "打开设置页", example: "" });`,
};
const MISSING_METADATA_SAID = `deterministic("^打开'设置'页$") 注册缺 description/example：两者必填——缺了这条 step 不会出现在能力清单里，`
  + "feature 作者发现不了它";

for (const [registration, line] of Object.entries(MISSING_METADATA)) {
  for (const [entry, [args, stdin]] of Object.entries(ENTRIES)) {
    test(`实际运行: 注册写法 ${registration}（没有给出元数据）的 steps 文件 → ${entry} 入口以 1 结束，标准错误恰是缺元数据的那一句`, async () => {
      const root = tmpSteps({ "bad.mjs": `import { deterministic } from "@gherkai/worker-midscene";\n${line}\n` });
      assert.deepStrictEqual(
        await midsceneWorkerExit(args, { stdin, env: workerEnv({ GHERKAI_STEPS_DIR: root }), cwd: os.tmpdir() }),
        { code: 1, signal: null, stdout: "",
          stderr: `worker fatal: Error: steps 文件加载失败 ${path.join(root, "bad.mjs")}：${MISSING_METADATA_SAID}\n` });
    });
  }
}
