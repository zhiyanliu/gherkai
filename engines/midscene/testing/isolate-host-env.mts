// 测试进程预先载入的模块：在载入任何测试文件与被测模块之前，把宿主为 worker 设的环境变量与 AWS 配置从测试进程里去掉（worker-exit.mts
// 的 isolateHostEnv）。package.json 的测试脚本与 DEVELOPMENT.md 写的命令都以 --import 带上它，排在 tsx 之后；node --test 把这两个
// 参数交给它为每个测试文件起的进程。每个测试文件在载入时经 testing/preload-check.mts 核对带上了它，没有带上时以说明怎样执行的错误失败。
//
// 先设上记号、再动态导入 worker-exit.mts：静态导入会先于本文件的语句执行，而那个模块经 preload-check.mts 在载入时核对这个记号
// （preload-check.mts 与这里用同一个键）。
(globalThis as Record<symbol, unknown>)[Symbol.for("gherkai.midscene.isolate-host-env")] = true;
const { isolateHostEnv } = await import("./worker-exit.mjs");
isolateHostEnv();
