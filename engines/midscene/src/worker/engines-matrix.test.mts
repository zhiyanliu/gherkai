// 引擎能力矩阵（docs/user-guide/engines.md）的差集护栏，Midscene 侧（ADR 0049 决策 8）。
//
// 真值集是本 worker 在无环境变量覆盖时的能力自述：目标列对 targets、默认模型列对 model_id、句柄列由目标按 ADR 0050
// 决策 1 的固定规则推出（desktop → playwright，设备 → webdriver）。Nova 的行与表格结构由 cli/tests/test_engines_matrix.py
// 在 pytest 里核；两侧分开是因为 pytest 的 CI job 装不出 Midscene 的 dist。**真起子进程**：矩阵对的是实际会自报的值，
// in-process 读常量证不到「自报的就是这个」。用例先把子进程的整份出口与写出的 CAPABILITIES 相比，再由 CAPABILITIES 推出矩阵行。
import { test } from "node:test";
import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as path from "node:path";
import { midsceneWorkerExit } from "../../testing/worker-exit.mjs";

const MATRIX = path.resolve(path.dirname(new URL(import.meta.url).pathname), "../../../../docs/user-guide/engines.md");
const HANDLE_BY_DEVICE: Record<string, string> = { desktop: "playwright", android: "webdriver", ios: "webdriver" };
// 目标的产品语言名称（与 runtime/gherkai_runtime/compose.py 的 target_label 同一口径；文档用的是人读名称，不是协议取值）
const DEVICE_LABEL: Record<string, string> = { desktop: "桌面", android: "Android", ios: "iOS" };
const UI_KIND_LABEL: Record<string, string> = { web: "网页", app: "应用" };
const targetLabel = (device: string, kind: string) =>
  device === "desktop" ? `${DEVICE_LABEL[device]}${UI_KIND_LABEL[kind]}` : `${DEVICE_LABEL[device]} ${UI_KIND_LABEL[kind]}`;

interface Row { engine: string; target: string; handle: string; model: string }

// worker 无覆盖时的整份自述（环境只有 workerEnv 的几项：不设 MIDSCENE_MODEL_ID 与 GHERKAI_STEPS_DIR）；run-scope.test.mts 里
// --capabilities 那一条写出的是同一份
const WEB_AND_APP = ["web", "app"];
const CAPABILITIES = {
  schema_version: 2, engine: "midscene", min_grace_s: 63.5,
  targets: [
    { device: "desktop", ui_kinds: ["web"] },
    { device: "android", ui_kinds: WEB_AND_APP, max_session_s: 8880 },
    { device: "ios", ui_kinds: WEB_AND_APP, max_session_s: 8880 },
  ],
  deterministic_steps: [{
    pattern: String.raw`^[ \t\r\n\f\v\u00a0\u3000]*(?![^" \t\r\n\f\v\u00a0\u3000]*[.,;:!?)\]}。，、；：！？）】」』〉》］｝〕．…”’〗][ \t\r\n\f\v\u00a0\u3000]*$)(?<q1>"?)(?<url>[A-Za-z][A-Za-z0-9+.\-]*://[^" \t\r\n\f\v\u00a0\u3000]+)(?<q2>")?[ \t\r\n\f\v\u00a0\u3000]*$`,
    description: "内建导航：整句只是一个地址时直接打开它（网页目标只接受 http(s) 地址；应用目标上经 DeepLink 交给被测应用）",
    example: `Given "https://www.wikipedia.org/"`,
    keywords: ["Given", "When"],
    targets: [{ device: "desktop", ui_kinds: ["web"] }, { device: "android", ui_kinds: WEB_AND_APP }, { device: "ios", ui_kinds: WEB_AND_APP }],
  }],
  model_id: "us.openai.gpt-5.6-terra", session_warmup: true,
};

function matrixRows(): Row[] {
  const lines = fs.readFileSync(MATRIX, "utf8").split(/\r?\n/);
  const start = lines.findIndex((ln) => ln.startsWith("| 引擎 |"));
  assert.ok(start >= 0, "engines.md 里找不到以「| 引擎 |」开头的矩阵表");
  const rows: Row[] = [];
  for (const ln of lines.slice(start + 2)) {
    if (!ln.startsWith("|")) break;
    const cells = ln.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
    const code = /`([a-z]+)`/.exec(cells[0]); const handle = /`([a-z]+)`/.exec(cells[2]); const model = /`([^`]+)`/.exec(cells[3]);
    assert.ok(code && handle && model, `矩阵行形态不对：${ln}`);
    rows.push({ engine: code![1], target: cells[1], handle: handle![1], model: model![1] });
  }
  return rows;
}

test("engines.md 的 Midscene 行与 worker 无覆盖时的自述逐行一致（多一行、少一行、值不符都失败，ADR 0049 决策 8）", async () => {
  // 环境只有 workerEnv 的几项，不带模型覆盖与 steps 目录：矩阵写的是发行版默认值。整份出口：以 0 退出，标准输出恰是一行自述对象，
  // 标准错误为空
  assert.deepStrictEqual(await midsceneWorkerExit(["--capabilities"]),
    { code: 0, signal: null, stdout: JSON.stringify(CAPABILITIES) + "\n", stderr: "" });
  // 这条比的是文档与自述的差集：矩阵行由上面与实际出口相等的 CAPABILITIES 推出，每个目标的每种界面类型一行
  const expected: Row[] = [];
  for (const t of CAPABILITIES.targets) {
    for (const k of t.ui_kinds) {
      expected.push({ engine: "midscene", target: targetLabel(t.device, k), handle: HANDLE_BY_DEVICE[t.device], model: CAPABILITIES.model_id });
    }
  }
  const documented = matrixRows().filter((r) => r.engine === "midscene");
  assert.deepStrictEqual(documented, expected,
    `docs/user-guide/engines.md 的 Midscene 行与 worker 自述不一致：\n文档 ${JSON.stringify(documented)}\n自述推出 ${JSON.stringify(expected)}`);
});
