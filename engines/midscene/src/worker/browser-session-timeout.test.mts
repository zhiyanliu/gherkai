// AgentCore 浏览器会话超时的取值规则（ADR 0024 终止契约「泄漏兜底」条）：与 Nova 桌面 worker 经 engines/fixtures/browser-session-timeout.json 对拍。
// 运行：npm test（只执行本文件的命令见 DEVELOPMENT.md「测试」节）。
import { test } from "node:test";
import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as path from "node:path";
import { BROWSER_SESSION_TIMEOUT, browserSessionTimeoutS } from "./surface-desktop.mjs";
import "../../testing/preload-check.mjs";

const fixture = JSON.parse(fs.readFileSync(path.resolve(import.meta.dirname, "..", "..", "..", "fixtures", "browser-session-timeout.json"), "utf-8"));

test("余量与区间与共用夹具一致", () => {
  // 余量 120 秒、区间 60 到 28800 秒，只写这一份：本侧的常量与夹具都与它相比（Nova 侧把它的常量与夹具相比），一侧改了值而另一侧没
  // 跟上时，改这份字面量只能让其中一侧通过。job-timeout-cap.test.mts 引用这个常量，字面值在这里钉住
  const timeout = { marginS: 120, minS: 60, maxS: 28800 };
  assert.deepStrictEqual(BROWSER_SESSION_TIMEOUT, timeout);
  assert.deepStrictEqual({ marginS: fixture.margin_s, minS: fixture.min_s, maxS: fixture.max_s }, timeout);
});

test("各用例：预算为空不传，其余向上取整加余量并夹在区间内", () => {
  for (const c of fixture.cases) assert.equal(browserSessionTimeoutS(c.timeout_s), c.expected, JSON.stringify(c));
  assert.equal(browserSessionTimeoutS(undefined), null);
});
