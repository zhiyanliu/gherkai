// 凭据脱敏三条规则的单测（Midscene worker 的那份实现，ADR 0035 决策 5；0051 决策 11）。运行：npm test（只执行本文件的命令见 DEVELOPMENT.md「测试」节）。
// 用例表只有一份：engines/fixtures/redaction-cases.json，与 core、Nova 三份实现各自读它、逐条断言。本实现只收字符串，故没有 None 那一条。
// 文件后半是出口级用例：规则由用例表守，出口级用例守的是 worker 自己写 stderr 的几处出口与设备目标的两处写盘出口（原始控件树、device-session.json）都接上了规则。
import { test } from "node:test";
import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as path from "node:path";
import * as os from "node:os";
import { fileURLToPath } from "node:url";
import { MASK, SECRET_MASK, redactSecrets } from "../lib/redact.mjs";
import { captureStderr, midsceneWorkerExit, readText, workerEnv } from "../../testing/worker-exit.mjs";

const FIXTURE = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../../fixtures/redaction-cases.json");
const CASES = (JSON.parse(fs.readFileSync(FIXTURE, "utf8")) as { cases: Array<[string, string]> }).cases;

test("redactSecrets：跨语言用例表逐条通过", () => {
  assert.ok(CASES.length > 10);
  for (const [input, expected] of CASES) {
    assert.equal(redactSecrets(input), expected, `输入 ${JSON.stringify(input)}`);
  }
});

test("MASK 是 ***@、SECRET_MASK 是 ***", () => {
  assert.equal(MASK, "***@");
  assert.equal(SECRET_MASK, "***");
});

test("redactSecrets：同一个正则对象连续调用不残留 lastIndex（全局标志的常见陷阱）", () => {
  // 全局正则若误用 test / exec，会在调用之间记住位置、下一次漏掉匹配；replace 不受影响，这里锁住它。
  for (let i = 0; i < 3; i++) {
    assert.equal(redactSecrets("https://u1:p1@h.example/?gherkai_tunnel_token=t"), "https://***@h.example/?gherkai_tunnel_token=***");
  }
});

test("redactSecrets：已序列化的整行仍能解析，字段值里的凭据被换掉", () => {
  const line = JSON.stringify({ type: "step_done", message: "页面停在 https://u1:p1@h.example/x 未跳转",
    url: "https://h/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=abc", ep: "https://x.amazonaws.com/remote-endpoint/tok123/wd/hub" });
  // 返回的整行与期望逐字相等：引号与逗号都在原位（仍是一行合法的 JSON），三处凭据换成掩码
  assert.equal(redactSecrets(line), '{"type":"step_done","message":"页面停在 https://***@h.example/x 未跳转",'
    + '"url":"https://h/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=***","ep":"https://x.amazonaws.com/remote-endpoint/***/wd/hub"}');
});

test("redactSecrets：匹配停在引号处，不跨字段吞掉内容", () => {
  // 前一个字段的地址不带 @、后一个字段里有 @
  const line = '{"url":"https://h.example","who":"x@y"}';
  assert.equal(redactSecrets(line), line);
});


// ---- 出口级用例（ADR 0051 决策 11、0035 决策 5）----
// worker 自己写 stderr 的五处出口：run-scope 的 log()、bin 的 worker fatal 行与运行时下限的说明、ArtifactUploader 的缺省 logFn、loadUserSteps 的
// 缺省 logFn、evidence 的缺省 logFn（运行期用例在 evidence.test.mts）；出口集合恰为这五处由 stderr-outlets.test.mts 的静态差集守。
// 设备目标另有两处写盘出口：原始控件树（page source）与 device-session.json。样本取用例表里输入与期望不同的那些条目
// （即带凭据的输入）：出口写出的文字整份比对，凭据的位置上是期望的脱敏结果、原始输入一个字也不在其中。事件行与 evidence 写盘
// 两处出口由 event-sink 与 evidence 各自的测试守。
const SECRET_CASES = CASES.filter(([input, expected]) => input !== expected);

test("出口：用例表里带凭据的样本足够覆盖三条规则", () => {
  // 防止样本被筛空后出口用例全部空转
  assert.ok(SECRET_CASES.some(([i]) => i.includes("@")), "userinfo 样本");
  assert.ok(SECRET_CASES.some(([i]) => /X-Amz-Signature=/i.test(i)), "签名参数样本");
  assert.ok(SECRET_CASES.some(([i]) => i.includes("/remote-endpoint/")), "设备端点样本");
});

test("出口：run-scope 的 log() 写 stderr 前经 redactSecrets（经 interruptSnapshot 的缺省诊断出口）", async () => {
  const { interruptSnapshot } = await import("./run-scope.mjs");
  const got: string[][] = [];
  for (const [input] of SECRET_CASES) {
    const uploader = { snapshotReport: async (_p: string) => { throw new Error(input); } };
    got.push([input, await captureStderr(() => interruptSnapshot(uploader, "report.html"))]);
  }
  // 每个样本写出的标准错误恰是 log() 的一行
  assert.deepStrictEqual(got, SECRET_CASES.map(([input, expected]) =>
    [input, `worker: 引擎原生报告未能在中断退出前上传（不影响判定与退出；这次中断的引擎报告可能看不到）：${expected}\n`]));
});

test("出口：ArtifactUploader 的缺省 logFn 写 stderr 前经 redactSecrets", async () => {
  const { ArtifactUploader } = await import("../lib/artifact-upload.mjs");
  const saved = process.env.ARTIFACT_S3_BUCKET;
  delete process.env.ARTIFACT_S3_BUCKET;  // 只要一个上传器实例取它的缺省 logFn；不注入落点即不上传
  try {
    const uploader = ArtifactUploader.fromEnv();
    const got: string[][] = [];
    for (const [input] of SECRET_CASES) got.push([input, await captureStderr(() => uploader.logFn(`worker: 证据截图上传失败：${input}`))]);
    // 每个样本写出的标准错误恰是一行
    assert.deepStrictEqual(got, SECRET_CASES.map(([input, expected]) => [input, `worker: 证据截图上传失败：${expected}\n`]));
  } finally {
    if (saved !== undefined) process.env.ARTIFACT_S3_BUCKET = saved;
  }
});

test("出口：loadUserSteps 的缺省 logFn 写 stderr 前经 redactSecrets（目录路径里带设备端点令牌与签名参数）", async () => {
  const { loadUserSteps } = await import("./user-steps.mjs");
  // 目录路径取用例表里设备端点样本的路径部分，末段再接一个带隧道令牌参数的样本的末段（文件系统允许 ? 与 &）
  const [endpointSample, endpointRedacted] = SECRET_CASES.find(([i]) => i.includes("/remote-endpoint/") && i.startsWith("https://"))!;
  const [querySample, queryRedacted] = SECRET_CASES.find(([i]) => /^https:\/\/[^ ]*\?[^ ]*&gherkai_tunnel_token=/.test(i))!;
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-redact-steps-"));
  const lastSegment = (url: string) => url.slice(url.lastIndexOf("/") + 1);
  const stepsDir = path.join(root, new URL(endpointSample).pathname, lastSegment(querySample));
  // 目录路径按两个样本在用例表里的期望拼出：令牌段与令牌参数的值是 ***，临时目录本身不带凭据
  const redactedDir = path.join(root, new URL(endpointRedacted).pathname, lastSegment(queryRedacted));
  fs.mkdirSync(stepsDir, { recursive: true });
  fs.writeFileSync(path.join(stepsDir, "a.mts"), "");
  let registered = 0;
  try {
    const out = await captureStderr(() => loadUserSteps({ stepsDir, importer: async () => { registered++; }, size: () => registered }));
    // 标准错误恰是加载那一行
    assert.deepStrictEqual({ redactedDir, out }, {
      redactedDir: path.join(root, `/remote-endpoint/${SECRET_MASK}/wd/hub/session`, `x?a=1&gherkai_tunnel_token=${SECRET_MASK}&b=2`),
      out: `worker: 已加载使用方 steps 1 个文件（${redactedDir}）\n`,
    });
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

// bin 的 fatal 行：启动期失败取 GHERKAI_STEPS_DIR 指向不存在的目录，异常文字原样带着这个值，fatal 行对整段文字脱敏。每个样本单独启动
// 一个 worker（并行），各自的整份出口与期望相比，样本之间不互相影响脱敏结果。
test("出口：bin 的 worker fatal 行经 redactSecrets（真入口子进程，启动期失败的异常文字带凭据，用例表里带凭据的样本逐条）", async () => {
  const got = await Promise.all(SECRET_CASES.map(async ([input]) =>
    [input, await midsceneWorkerExit([], { env: workerEnv({ GHERKAI_STEPS_DIR: input }) })] as const));
  // 以 1 退出、标准输出为空，标准错误恰是 fatal 那一行，说的是脱敏之后的样本，原始输入一个字也不在其中
  assert.deepStrictEqual(got, SECRET_CASES.map(([input, expected]) =>
    [input, { code: 1, signal: null, stdout: "", stderr: `worker fatal: Error: GHERKAI_STEPS_DIR 不是目录：${expected}\n` }] as const));
});

test("出口：原始控件树写盘经 redactSecrets，写出的内容即脱敏结果", async () => {
  const { writePageSourceFile } = await import("../device/surface.mjs");
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-redact-page-source-"));
  try {
    SECRET_CASES.forEach(([input, expected], i) => {
      const file = path.join(dir, `step-${i}.xml`);
      assert.deepEqual(writePageSourceFile(file, input), { truncated: false });
      assert.strictEqual(readText(file), expected, `输入 ${JSON.stringify(input)}`);
    });
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("出口：原始控件树先脱敏再按 1 MiB 截断，截断点上的凭据不留片段，多字节字符不被切断", async () => {
  const { writePageSourceFile } = await import("../device/surface.mjs");
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-redact-page-source-"));
  try {
    // userinfo 跨过截断点：先截断会留下没有 @ 的「https://user:supersec」，脱敏规则认不出，口令片段就进了文件
    const secret = "https://user:supersecretpassword@h.example/login";
    // 截断上限是 1 MiB（1048576 个字节）：head 占去其中的 1048556 个，地址的前 20 个字符恰好落在上限之内
    const head = "<a>" + "x".repeat(1_048_553);
    const boundary = path.join(dir, "boundary.xml");
    assert.deepEqual(writePageSourceFile(boundary, `${head}${secret}"/></a>`), { truncated: true });
    // 写出的文件整份比对：恰是 1 MiB，末尾是脱敏之后的地址的前 20 个字符，口令与它的片段都不在其中
    assert.strictEqual(readText(boundary), head + "https://***@h.exampl");

    // 截断点落在三字节字符中间：退到字符起点，不写出半个字符（写出半个字符时 readText 的严格解码抛出）。写出的文件整份比对：开头的
    // <a> 加放得进 1 MiB 的整字符：<a> 之后的 1048573 个字节放得下 349524 个三字节字符，输入比它多 11 个
    const wide = path.join(dir, "wide.xml");
    assert.deepEqual(writePageSourceFile(wide, "<a>" + "控".repeat(349_535) + "</a>"), { truncated: true });
    assert.strictEqual(readText(wide), "<a>" + "控".repeat(349_524));
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// device-session.json 读回整段文本与期望相比：文件是缩进两格的 JSON 加一个换行，读一个 JSON 值的辅助不接受末尾的换行，所以按文本比
const deviceSessionText = (reason: string) => [
  "{",
  '  "target": {',
  '    "device": "android",',
  '    "ui_kind": "web",',
  '    "app_id": null',
  "  },",
  '  "session": null,',
  '  "replaced_sessions": [',
  "    {",
  '      "arn": "arn:aws:devicefarm:us-west-2:123456789012:session:p/r/1",',
  '      "name": "gherkai:r:s:1:x",',
  `      "reason": ${JSON.stringify(reason)}`,
  "    }",
  "  ],",
  '  "automation_name": null,',
  '  "probe": null,',
  '  "timings": {',
  '    "acquire_started_at": null,',
  '    "session_created_at": null,',
  '    "session_running_at": null,',
  '    "appium_connected_at": null,',
  '    "probe_done_at": null,',
  '    "ready_at": null,',
  '    "warmup_done_at": null,',
  '    "released_at": null',
  "  },",
  '  "acquire_failure": {',
  '    "error_type": "precheck_failed",',
  `    "message": ${JSON.stringify(reason)}`,
  "  },",
  '  "release_failed": false',
  "}",
  "",
].join("\n");

test("出口：device-session.json 整份经 redactSecrets（换台原因与执行前失败消息里带凭据）", async () => {
  const { writeDeviceSessionFile } = await import("../device/device-session.mjs");
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-redact-device-session-"));
  try {
    const got: string[][] = [];
    for (const [input] of SECRET_CASES) {
      const file = writeDeviceSessionFile(dir, {
        target: { device: "android", ui_kind: "web", app_id: null },
        session: null,
        replaced_sessions: [{ arn: "arn:aws:devicefarm:us-west-2:123456789012:session:p/r/1", name: "gherkai:r:s:1:x", reason: input }],
        automation_name: null,
        probe: null,
        timings: {
          acquire_started_at: null, session_created_at: null, session_running_at: null, appium_connected_at: null,
          probe_done_at: null, ready_at: null, warmup_done_at: null, released_at: null,
        },
        acquire_failure: { error_type: "precheck_failed", message: input },
        release_failed: false,
      });
      got.push([input, file, readText(file)]);
    }
    // 每个样本写下的文件整份比对：两处带凭据的字段是期望的脱敏结果，其余字段原样
    assert.deepStrictEqual(got, SECRET_CASES.map(([input, expected]) => [input, path.join(dir, "device-session.json"), deviceSessionText(expected)]));
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
