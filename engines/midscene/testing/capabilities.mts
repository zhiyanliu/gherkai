// 测试共用的期望字面量（Midscene 一侧）：worker 在没有环境变量覆盖时（不设 MIDSCENE_MODEL_ID 与 GHERKAI_STEPS_DIR，环境只有
// workerEnv 的几项）以 --capabilities 报出的整份能力自述。这是期望，不取被测模块的常量；它与真实子进程的整份出口相比的用例在
// src/worker/run-scope.test.mts 的「能力自述」一节，别的测试文件在它上面换一个键、或在清单之后接上使用方的条目。测试文件经相对路径
// 导入，例如 src/worker 下：
//   import { CAPABILITIES } from "../../testing/capabilities.mjs";

const WEB_AND_APP = ["web", "app"];

export const CAPABILITIES = {
  schema_version: 2, engine: "midscene", min_grace_s: 63.5,
  targets: [
    { device: "desktop", ui_kinds: ["web"] },
    { device: "android", ui_kinds: WEB_AND_APP, max_session_s: 8880 },
    { device: "ios", ui_kinds: WEB_AND_APP, max_session_s: 8880 },
  ],
  // 清单只有内建导航一条：整句为地址、只接 Given 与 When，目标是桌面网页加两种设备的网页与应用
  deterministic_steps: [{
    pattern: String.raw`^[ \t\r\n\f\v\u00a0\u3000]*(?![^" \t\r\n\f\v\u00a0\u3000]*[.,;:!?)\]}。，、；：！？）】」』〉》］｝〕．…”’〗][ \t\r\n\f\v\u00a0\u3000]*$)(?<q1>"?)(?<url>[A-Za-z][A-Za-z0-9+.\-]*://[^" \t\r\n\f\v\u00a0\u3000]+)(?<q2>")?[ \t\r\n\f\v\u00a0\u3000]*$`,
    description: "内建导航：整句只是一个地址时直接打开它（网页目标只接受 http(s) 地址；应用目标上经 DeepLink 交给被测应用）",
    example: `Given "https://www.wikipedia.org/"`,
    keywords: ["Given", "When"],
    targets: [{ device: "desktop", ui_kinds: ["web"] }, { device: "android", ui_kinds: WEB_AND_APP }, { device: "ios", ui_kinds: WEB_AND_APP }],
  }],
  model_id: "us.openai.gpt-5.6-terra", session_warmup: true,
};
