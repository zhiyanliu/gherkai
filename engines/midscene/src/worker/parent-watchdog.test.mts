// 所属进程核验单测（ADR 0024 终止契约「父进程消失」条）。运行：npm test（只执行本文件的命令见 DEVELOPMENT.md「测试」节）。
import { test } from "node:test";
import assert from "node:assert/strict";
import { ownerPidFromEnv, processAlive, startParentWatchdog } from "../lib/parent-watchdog.mjs";
import "../../testing/preload-check.mjs";

const tick = (ms: number) => new Promise((r) => setTimeout(r, ms));

test("所属进程退出后调一次 onGone，之后不再核验", async () => {
  const alive = [true, true, false, false];
  let polls = 0;
  const calls: string[] = [];
  const stop = startParentWatchdog(() => { calls.push("onGone"); }, {
    ownerPid: 4242, isAlive: (pid) => { calls.push(`isAlive ${pid}`); return alive[Math.min(polls++, alive.length - 1)]; }, intervalMs: 2,
  });
  await tick(60);
  stop();
  // 启动时核验一次，之后一次存活、再一次已退出即调 onGone 并停
  assert.deepStrictEqual(calls, ["isAlive 4242", "isAlive 4242", "isAlive 4242", "onGone"]);
});

test("所属进程一直存活则不触发", async () => {
  const calls: string[] = [];
  const stop = startParentWatchdog(() => { calls.push("onGone"); }, {
    ownerPid: 4242, isAlive: (pid) => { calls.push(`isAlive ${pid}`); return true; }, intervalMs: 2,
  });
  await tick(30);
  stop();
  // 30 毫秒里核验几次随计时器的实际间隔而变、不受控：按要素比，至少有启动时那一次，每一次都是核验所属进程，没有调 onGone
  assert.deepStrictEqual(calls, Array.from({ length: Math.max(calls.length, 1) }, () => "isAlive 4242"));
});

test("装上之前所属进程已退出：首次核验即触发（不把当前父进程号当基准）", () => {
  const calls: string[] = [];
  startParentWatchdog(() => { calls.push("onGone"); }, {
    ownerPid: 4242, isAlive: (pid) => { calls.push(`isAlive ${pid}`); return false; }, intervalMs: 2,
  });
  assert.deepStrictEqual(calls, ["isAlive 4242", "onGone"]);
});

test("未传入所属进程号（容器主进程）则不启动", async () => {
  const calls: string[] = [];
  startParentWatchdog(() => { calls.push("onGone"); }, {
    ownerPid: null, isAlive: (pid) => { calls.push(`isAlive ${pid}`); return false; }, intervalMs: 2,
  });
  await tick(20);
  // 启动了的话，所属进程已退出的回答会让它核验一次并调 onGone
  assert.deepStrictEqual(calls, []);
});

test("直接子进程：所属进程退出后尚未被回收（空信号仍报存在）也靠父进程号变化触发", async () => {
  const ppids = [4242, 4242, 1, 1];
  let polls = 0;
  const calls: string[] = [];
  const stop = startParentWatchdog(() => { calls.push("onGone"); }, {
    ownerPid: 4242, isAlive: (pid) => { calls.push(`isAlive ${pid}`); return true; },
    getPpid: () => { const ppid = ppids[Math.min(polls++, ppids.length - 1)]; calls.push(`getPpid ${ppid}`); return ppid; }, intervalMs: 2,
  });
  await tick(60);
  stop();
  // 启用时读到的父进程号等于所属进程号，即直接子进程；之后每次核验先问存活、再看父进程号，父进程号变成 1 时调 onGone 并停
  assert.deepStrictEqual(calls, ["getPpid 4242", "isAlive 4242", "getPpid 4242", "isAlive 4242", "getPpid 1", "onGone"]);
});

test("经包装进程启动（父进程不是所属进程）：父进程号变化不作依据，只看所属进程是否存活", async () => {
  const alive = [true, true, true, false];
  let polls = 0;
  const calls: string[] = [];
  const stop = startParentWatchdog(() => { calls.push("onGone"); }, {
    ownerPid: 4242, isAlive: (pid) => { calls.push(`isAlive ${pid}`); return alive[Math.min(polls++, alive.length - 1)]; },
    getPpid: () => { calls.push("getPpid"); return 9999; }, intervalMs: 2,
  });
  await tick(60);
  stop();
  // 父进程号只在启用时读一次（不等于所属进程号，之后不再看它）；所属进程第四次核验时已退出
  assert.deepStrictEqual(calls, ["getPpid", "isAlive 4242", "isAlive 4242", "isAlive 4242", "isAlive 4242", "onGone"]);
});

test("环境变量解析：正整数取用，缺失或非法为 null", () => {
  assert.equal(ownerPidFromEnv({ GHERKAI_PARENT_PID: "123" }), 123);
  assert.equal(ownerPidFromEnv({}), null);
  assert.equal(ownerPidFromEnv({ GHERKAI_PARENT_PID: "" }), null);
  assert.equal(ownerPidFromEnv({ GHERKAI_PARENT_PID: "abc" }), null);
  assert.equal(ownerPidFromEnv({ GHERKAI_PARENT_PID: "0" }), null);
});

test("processAlive：本进程存活；已退出的子进程不存活", async () => {
  assert.equal(processAlive(process.pid), true);
  const { spawn } = await import("node:child_process");
  const child = spawn(process.execPath, ["-e", "0"]);
  const pid = child.pid!;
  await new Promise((r) => child.on("exit", r));
  assert.equal(processAlive(pid), false);  // 已被回收的进程：ESRCH
});
