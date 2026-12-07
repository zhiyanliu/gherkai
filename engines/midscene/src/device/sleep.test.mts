// 设备模块缺省等待的单测。运行：npm test（只执行本文件的命令见 DEVELOPMENT.md「测试」节）。
//
// 引用方的单测都注入自己的等待，缺省实现只在这里核：到时结束、信号中止时提前结束且不抛出、已中止的信号立即结束，结束之后信号上
// 不残留监听（应用启动采样等调用方在同一个获取预算信号上多次等待，残留的监听会随等待次数累积）。用真实计时器，等待取短值。
import { test } from "node:test";
import assert from "node:assert/strict";
import { getEventListeners } from "node:events";
import { defaultSleep } from "./sleep.mjs";
import "../../testing/preload-check.mjs";

test("不带信号：到时结束", async () => {
  const start = performance.now();
  await defaultSleep(30);
  assert.ok(performance.now() - start >= 25, "应等到给定的时长");
});

test("带信号且到时结束：结束之后摘掉信号上的监听", async () => {
  const controller = new AbortController();
  await defaultSleep(10, controller.signal);
  assert.deepStrictEqual(getEventListeners(controller.signal, "abort"), []);
});

test("等待中信号中止：提前结束、不抛出，并摘掉监听", async () => {
  const controller = new AbortController();
  const start = performance.now();
  const pending = defaultSleep(10_000, controller.signal);
  // 等待期间挂着的监听是 defaultSleep 内部的函数，测试拿不到它本身，所以按要素比：恰有一项，是函数
  assert.deepStrictEqual(getEventListeners(controller.signal, "abort").map((l) => typeof l), ["function"], "等待期间应挂着一个中止监听");
  setTimeout(() => controller.abort(new Error("stop")), 10);
  await pending;
  assert.ok(performance.now() - start < 5_000, "中止之后应立即结束，不等满给定的时长");
  assert.deepStrictEqual(getEventListeners(controller.signal, "abort"), []);
});

test("信号已中止：立即结束，不挂监听", async () => {
  const controller = new AbortController();
  controller.abort(new Error("stop"));
  const start = performance.now();
  await defaultSleep(10_000, controller.signal);
  assert.ok(performance.now() - start < 5_000);
  assert.deepStrictEqual(getEventListeners(controller.signal, "abort"), []);
});
