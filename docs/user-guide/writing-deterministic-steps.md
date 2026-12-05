# 编写确定性 step

把必须精确、不能因模型判断而波动的检查写成代码，涉及以下内容：`steps/` 目录约定、Python（Nova Act 引擎）与 TypeScript（Midscene 引擎）两侧并排的注册 API、给设备目标加第二份实现（`playwright` 与 `webdriver` 两种句柄，以及 `webdriver` 句柄拿到的上下文）、`description` / `example` 的作用、加载失败的表现，以及如何核对与带到云端。哪些判定该写成确定性 step、哪些留给 AI 由 [`writing-features.md`](./writing-features.md) 讲；命令、退出码与报告见 [`running-and-results.md`](./running-and-results.md)；镜像与部署流程见 [`cloud-backend.md`](./cloud-backend.md)。

## 写之前

按 [`writing-features.md`](./writing-features.md) 定下哪些 step 要精确、哪些留给 AI 之后，动手写代码前先确认两点：

- 确定性 step 命中后走你自己的函数：不调模型、不投票、不产生模型费用，同一个页面状态永远给同一个判定。代价是它**不产生 AI 证据**——这一步的判定与耗时照常记进报告和退出码，但没有轨迹页或回放页可看；设备目标上判为 failed / error 的确定性 step 例外，另有一份只含页面地址与控件快照的证据（见 [`running-and-results.md`](./running-and-results.md)「看失败原因」，证据形态见 [`../internals/artifacts-and-evidence.md`](../internals/artifacts-and-evidence.md)）。
- 分工是固定的：feature 作者（QA）只在 `.feature` 里写自然语言；确定性 step 由测试开发写在**你自己项目**的 `steps/` 目录里，不改引擎包的文件。
- 成本与速度也是判据：确定性 step 不调模型、毫秒级完成，出现频次高的检查（`Background` 里的前置检查、`Scenario Outline` 每行都要过的断言、被要求投票的断言）写成确定性 step 收益最大，取舍见 [`writing-features.md`](./writing-features.md)「什么交给 AI，什么必须精确」。

## `steps/` 目录与查找顺序

CLI 按以下顺序确定目录，命中即用：

| 顺序 | 来源 | 说明 |
|---|---|---|
| 1 | `--steps-dir DIR` | `run` / `plan` / `submit` / `doctor` / `list-engines` / `list-deterministic` 六个子命令都有此选项；查云端的 `doctor` 不解析 steps 目录，给了也不检查 |
| 2 | 环境变量 `GHERKAI_STEPS_DIR` | 与上一条同义，适合固定在 shell 或 CI 环境里 |
| 3 | 项目配置文件（默认 `gherkai.toml`）的 `steps-dir` | 相对配置文件所在目录解析，见 [`configuration.md`](./configuration.md) |
| 4 | `./steps` | 相对当前工作目录，存在即用 |

选项、环境变量或配置文件显式指定的目录不存在（或不是目录）时，命令以退出码 2 结束并说明原因：明确指了一个位置而那里没有内容属于配置错误，其中的确定性 step 一条都加载不了。默认的 `./steps` 不存在**不算错**——多数项目没有确定性 step。目录会被解析成绝对路径，并记进这个 run 的元信息：`run` 与 `submit` 起的后台进程、以及后续用 `gherkai status` 把这个 run 推到终态的进程，读到的都是同一个目录，不会因为工作目录不同而换一套 step。

worker 启动时排序递归遍历该目录，两个引擎各取自己的扩展名：

| | Nova Act 引擎 | Midscene 引擎 |
|---|---|---|
| 加载的文件 | `*.py` | `*.mts`、`*.mjs` |
| 跳过 | `test_*.py` | `*.test.*` |
| 都跳过 | 路径中任一段以 `_` 开头的文件或目录（`_helpers.py`、`_pages/`） | 同左 |

符号链接在两个引擎上的处理相同：指向文件的链接按目标文件加载，目标可以在 steps 目录之外；指向目录的链接不进入。上表的筛选看链接自身的名字，名字通过筛选却指向目录的链接（如 `shared.mts`）会让 worker 在加载时报错、拒绝启动。

`_` 开头的文件与目录用来放辅助模块，step 文件按相对路径导入它们：Python 侧写 `from . import _helpers` 或 `from ._pages import selectors`（`steps/` 不在模块搜索路径上，`import _helpers` 会失败）；TypeScript 侧写 `import { SUBMIT } from "./_pages/selectors.mts"`。辅助模块务必带 `_` 前缀，或整个放进 `_` 开头的目录：Midscene 侧被自动加载却一条 step 都没注册的文件会让 worker 拒绝启动。

Midscene 侧只加载 `.mts` / `.mjs`。这两个扩展名恒按 ESM 解析，与你项目里有没有 `package.json`、`type` 写什么无关。**其它扩展名（含 `.ts` / `.js`）会被直接跳过，也不报错**——那个文件里的 step 一条都不会注册，这些 step 会改由 AI 判定。写完用 `gherkai list-deterministic --engine midscene` 确认清单里有你那条。

同一个 `steps/` 目录可以同时放两侧的文件，各引擎只加载属于自己的那些。

## 注册一条 step

Nova Act 引擎用装饰器 `@deterministic(pattern, *, description, example, keywords=None)`：

```python
# steps/login.py
from gherkai_worker_novaact.deterministic import deterministic


@deterministic(r'以 "(?P<user>[^"]+)" 登录',
               description="确定性填表登录（不走 AI）",
               example='Given 以 "alice" 登录')
def login(ctx, user):
    ctx.page.fill("#user", user)
    ctx.page.click("#submit")
```

Midscene 引擎用函数 `deterministic(pattern, handler, { description, example, keywords? })`，在文件顶层调用：

```ts
// steps/login.mts
import { deterministic, DeterministicAssertion } from "@gherkai/worker-midscene";

deterministic(
  '元素 "(?<sel>[^"]+)" 可见',
  async ({ page }, { sel }) => {
    try {
      await page.locator(sel).waitFor({ state: "visible", timeout: 5000 });   // 带等待，不读瞬时值
    } catch (e) {
      throw new DeterministicAssertion(`元素 ${sel} 应可见但没有（页面 ${page.url()}）`);  // 超时转成断言失败，带现场
    }
  },
  { description: "断言选择器命中的元素可见（精确判定，不走 AI）", example: 'Then 元素 "#submit" 可见' },
);
```

`keywords` 可选：声明这条 step 接受哪些 Gherkin 关键字（`Given` / `When` / `Then` 的子集，Nova Act 写 `keywords=("Then",)`，Midscene 写 `keywords: ["Then"]`），不写就三个都接受。step 文本命中了模式而关键字不在声明里时，这一步记 `error`、不交给 AI，`gherkai plan` 会提前用 ⚠ 标出。断言类 step 声明只接受 `Then`，可以挡住 `Given 页面地址匹配 "…"` 这种写法；`And` / `But` 按它承接的那条算。

Midscene 侧的 step 文件只从包名 `@gherkai/worker-midscene` 导入，可用的导出是 `deterministic`、`DeterministicAssertion`，以及类型 `DeterministicCtx` / `DeterministicHandler`（桌面句柄）、`WebdriverEntry` / `WebdriverCtx` / `WebdriverHandler` / `WebdriverDevice` / `WebdriverApp`（设备句柄，见下一节）、`DeterministicHandlers`（按句柄种类分键的第二个参数）与 `DeterministicMeta`（第三个参数 `{ description, example, keywords? }`），以及条目字段取值的类型 `UiKind` / `Device` / `Requirement`（给辅助函数写类型注解时用）。

你的项目不需要 `package.json` 或 `node_modules`，也不必在项目里另装这个包：worker 在加载你的 step 文件之前，把这个包名解析到它自己那一份。反过来，把导入写成指向某个安装位置的文件路径（例如另一处 `node_modules` 里的 `dist/index.mjs`）会加载到第二份副本，注册落进 worker 不读的那张表，worker 会报这个文件一条 step 都没注册并拒绝启动。

## 给设备目标加第二份实现

一条 step 可以按**句柄种类**给多份实现：`playwright` 在桌面浏览器上执行，`webdriver` 在远程访问会话上执行。第二个参数从单个函数换成一个按种类分键的对象（Midscene）或字典（Nova Act）；传单个函数仍然有效，等价于只有 `playwright`，已有的 `steps/` 不需要改。

```ts
// steps/url_matches.mts（Midscene）
deterministic('页面地址匹配 "(?<pattern>[^"]+)"', {
  playwright: ({ page }, { pattern }) => check(pattern, page.url()),
  webdriver: [
    { uiKinds: ["web"], requires: ["web_context"],
      handler: (ctx, { pattern }) => ctx.withWebContext(async () => check(pattern, await ctx.driver.getUrl())) },
  ],
}, { description: "…", example: 'Then 页面地址匹配 "/wiki/OpenAI"', keywords: ["Then"] });
```

```python
# steps/url_matches.py（Nova Act）：多份实现用普通函数调用，字段名用下划线
deterministic(r'页面地址匹配 "(?P<pattern>[^"]+)"',
              {"playwright": on_desktop,
               "webdriver": [{"ui_kinds": ["web"], "requires": ["web_context"], "handler": on_device}]},
              description="…", example='Then 页面地址匹配 "/wiki/OpenAI"', keywords=("Then",))
```

每个 `webdriver` 条目用两个数组声明适用范围：`uiKinds`（`web` 网页、`app` 应用）与 `devices`（`android`、`ios`）。**两个数组各自独立，条目覆盖它们的全部组合**：`uiKinds: ["web", "app"]` 加 `devices: ["android", "ios"]` 表示同一个 handler 在四个目标上都生效；不写就是全部取值。Android 与 iOS 的选择器不同时写两个条目、各给一个 `devices`，不要在一个 handler 里按平台分支：适用范围要在执行前就能从注册表看出来，`gherkai list-deterministic` 的「目标」列与 `gherkai plan` 的标注才能逐目标告诉用例作者这一步走确定性还是走 AI。要排除某个组合，就拆成两个条目。

`requires` 声明这个条目在设备上执行的前提，目前只有一个取值 `web_context`：条目要在网页上下文里读写页面（例如读地址）。带这个前提的条目 `uiKinds` 只能是 `["web"]`。设备不提供网页上下文时，这一步记 `error`、不交给 AI。

以下写法在注册时就被拒绝，worker 不启动并点名文件：模式、`description` 或 `example` 不是字符串（例如模式写成 Python 的 `re.compile(...)` 或 TypeScript 的 `/…/` 正则字面量）；不认识的句柄种类；对象里一个句柄都没有；`webdriver` 给了空列表；条目缺 `handler`；条目含不认识的字段（Midscene 侧只认 `uiKinds` / `devices` / `requires` / `handler`，Nova Act 侧只认 `ui_kinds` / `devices` / `requires` / `handler`）；`uiKinds` / `devices` / `requires` 出现取值范围之外的值或重复，`uiKinds` / `devices` 给了空列表（`requires` 给空列表等于不写），或三者之一显式写成 `null`（缺省就不要给这个字段）；带 `web_context` 的条目 `uiKinds` 不是恰好 `["web"]`；两个条目覆盖了同一个（设备, 界面类型）组合——不论它们的 `requires` 是否相同，一个 step 在一个目标上只能有一份实现，没有「带前提的一份加兜底的一份」。

## handler 拿到什么

两侧的第一个参数都是上下文：`ctx.page` 是 Playwright 的 `Page`，`ctx.navigate(url)` 打开一个地址（内建导航用的就是它）；正则的具名组是第二个入参：

| | Nova Act 引擎 | Midscene 引擎 |
|---|---|---|
| 签名 | `def handler(ctx, **groups)` | `(ctx, groups) => void \| Promise<void>` |
| 具名组写法 | `(?P<name>...)`，按关键字参数传入 | `(?<name>...)`，作为对象的字段传入 |
| 无具名组时 | 只收 `ctx` | `groups` 是空对象 |
| 同步 / 异步 | **必须是同步 `def`**：写成 `async def` 的那一步直接记 `error`，因为函数体里的断言不会被执行 | 可以是 `async`，worker 会 `await` |

handler 只拿到上下文与具名组。多行参数只对 AI step 有效：命中确定性 step、且它在当前目标上有实现时，挂在这一步上的 DataTable / DocString 会让它记 `error`，不会被静默丢掉；在当前目标上没有实现、改由 AI 执行的 step，参数照常交给 AI。

需要异步判定时只能写在 Midscene 侧。

`webdriver` 句柄的 `ctx` 有七个字段：

| 字段 | 含义 |
|---|---|
| `driver` | WebdriverIO 客户端。step 结束后再经它发命令会被拒绝，所以不要把它或它返回的元素存到 step 之外 |
| `device` | `{ platform, osVersion, scale }`：平台（`android` / `ios`）、设备回报的系统版本、坐标比例 |
| `uiKind` | `web` 或 `app` |
| `appId` | 包名或 bundle id，只在应用目标上有值 |
| `app` | 只在应用目标上有值，唯一方法 `restart()`：重启被测应用并等它起来 |
| `log(text)` | 写一行进这一步的诊断 |
| `withWebContext(fn)` | 切进属于被测对象的网页上下文、执行 `fn`，结束（含抛错）后切回原生上下文 |

必须遵守的一条约定：**step 结束时会话要处在原生上下文**。截图与手势都在原生上下文执行，handler 自己切了上下文不切回，下一步的截图坐标就会错位。用 `withWebContext` 切换最稳妥；直接调 `switchContext` 不切回时，worker 会在 step 结束后复原，复原失败这一步记 `error`。

## 判定与报错

正常返回即通过；判定不成立时抛异常：

| handler 的行为 | 这一步的判定 | 说明 |
|---|---|---|
| 正常返回 | `passed` | 不投票 |
| Nova Act：抛 `AssertionError`（`assert` 语句即可） | `failed` | 异常消息进 step 的错误信息 |
| Midscene：抛 `DeterministicAssertion` 或 `node:assert` 的 `AssertionError` | `failed` | 同上 |
| 抛其它任何异常 | `error` | 属执行错误，不是断言未过 |

`failed` 与 `error` 如何汇总成 run 的退出码，见 [`running-and-results.md`](./running-and-results.md)。

## `description` 与 `example` 的作用

两个字段都**必填**，都要写成字符串；模式同样要写成字符串形式的正则表达式，不传编译好的正则对象。缺一个（没有给出或给了空串）或类型不对，注册时即报错、点名文件，worker 无法启动：多数情形同时点名那条模式；Nova Act 上漏写 `description=` 或 `example=` 这个参数时，报错是 Python 的 `TypeError: deterministic() missing 1 required keyword-only argument: 'description'`（或 `'example'`），只点名文件（见下「加载失败的表现」）。它们是 feature 作者唯一能看到的接口：

- `description`：一句话说明这一步做什么。`gherkai list-deterministic` 的「说明」列就是它，`gherkai plan` 的命中标注 `← 确定性: <说明>` 也用它。
- `example`：一条可以直接抄进 `.feature` 的 step 文本，出现在 `gherkai list-deterministic` 的「示例」列。
- `keywords`（可选）：出现在 `gherkai list-deterministic` 的「关键字」列，没有声明时显示「任意」。

写 `example` 时用你希望 feature 作者照抄的完整措辞（含 `Given` / `Then` 关键字），因为它就是对方的复制源。

## 匹配规则

被匹配的是关键字之后的 step 原文，`Given` / `Then` 本身不参与匹配：正则里不要写关键字（`example` 里带关键字是给 feature 作者照抄用的）。step 文本外层的双引号如果有，也算在被匹配的文本里。

模式按**子串**匹配 step 文本（不要求整句吻合），并且一条 step 文本**最多只能命中一条**模式。命中多条时这一步记 `error` 并列出命中的全部模式；`gherkai plan` 会提前把冲突标成 `← ⚠`，此时 plan 自己的退出码仍是 0。

引擎内建的导航与你注册的 step 进同一张表，**没有覆盖优先级**：两条模式同时命中一句 step 文本即为冲突，需收紧其中一条或修改 step 措辞。

匹配只看文本、不看目标。命中之后，worker 再按这个 scope 的目标（桌面网页取 `playwright`，设备目标取覆盖该组合的 `webdriver` 条目）取实现；命中的 step 在当前目标上没有实现时，这一步**改由 AI 执行**，不会去找下一条能匹配的模式、也不记 `error`。`gherkai plan` 对这种 step 不标「确定性」，并在提示里说明它在该目标上没有实现、将由 AI 执行；`--json` 里它的 `deterministic` 为 `null`。

## 内建的导航与 `steps/` 模板

引擎只内建一条确定性 step：导航。`Given` / `When` 之后整句只是一个地址时直接打开它，写法与注意事项见 [`writing-features.md`](./writing-features.md)。它在 `gherkai list-deterministic` 的清单里、`gherkai plan` 也照常标注，「关键字」列是 `Given / When`。

判定类的 step 一条都不内建：措辞属于项目，由项目在 `steps/` 里注册（1.4 及之前版本内建的 `页面地址匹配 "<正则>"` 已退役）。仓库的 [`features/steps/`](../../features/steps/) 目录放着可直接复制的模板：`url_matches.py` 与 `url_matches.mts` 成对实现 `Then 页面地址匹配 "<正则>"`，复制进项目的 `steps/` 后按需改措辞与判定；Midscene 侧的那份还带设备网页上的第二份实现（声明 `requires: ["web_context"]`，在网页上下文里读地址）。

`restart_app.mts` 只有 Midscene 侧一份（Nova Act 没有设备目标），实现 `Given 重新启动应用`：在应用目标上调用 `ctx.app.restart()`，关闭被测应用、再启动它，并确认它启动后没有自行退出（自行退出时这一步记 `error`）。设备 scope 里的 scenario 共用一个远程访问会话，scenario 之间不重启应用；需要从应用刚启动时的界面开始的用例，把这一步写进 `Background`：

```ts
// steps/restart_app.mts（Midscene）：只有一个 webdriver 条目，只覆盖应用目标
deterministic("^重新启动应用$", {
  webdriver: { uiKinds: ["app"], handler: async ({ app }) => { await app!.restart(); } },
}, { description: "重新启动被测应用，后面的步骤从应用刚启动时的界面开始", example: "Given 重新启动应用", keywords: ["Given", "When"] });
```

它在桌面与设备网页上没有实现，写在那些目标上的同一句交给 AI 执行，`gherkai plan` 里可以看到。

当前实际有哪些，以 `gherkai list-deterministic --engine <引擎>` 的输出为准。

## 两侧对称地写

同一份 `.feature` 要能在两个引擎上运行，所以每条确定性 step 都在两侧各注册一份：正则语义相同、`description` 与 `example` 文字相同，只有编程语言的写法不同。

只写一侧时，另一个引擎上这一步会改由 AI 判定，执行前预检不会提示你（它只检查本次用到的引擎）。核对方法是两个引擎各查一遍清单，再用 `gherkai plan` 看标注。

Nova Act 引擎只在桌面网页上运行：Python 侧也接受 `webdriver` 条目（写法与校验同 Midscene 侧，字段名用下划线），但这些条目在该引擎上永远不会被调用，只会出现在 `gherkai list-deterministic` 的「目标」列里、注明该引擎不支持。

## 写得稳：等待与判定

确定性 step 误判失败最常见的原因是**读取了瞬时值**：`is_visible()` / `isVisible()`、直接取 `text_content()` 这类调用只读取调用那一刻的状态，页面还在加载时就判为不成立，而手动打开页面时元素是可见的。四条规则：

1. **用带等待的判定，不用瞬时值，也不用固定等待。** Python 侧用 Playwright 的 `expect(...)` 一族（`expect(page.locator(sel)).to_be_visible(timeout=...)`、`to_have_text(...)`、`to_have_url(...)`），它自动重试到超时，超时抛 `AssertionError`，这一步记 `failed`。Midscene 侧用 `locator.waitFor({ state, timeout })` 与 `page.waitForURL(...)`。固定 `sleep` 会拖慢运行，也不能保证判定稳定。
2. **等待超时不是断言。** `locator.wait_for(...)` / `locator.waitFor(...)` 超时抛的是 Playwright 的 `TimeoutError`，不是断言异常，这一步会记 `error` 而不是 `failed`，退出码与报告都会把它当执行错误。要让它记 `failed`，捕获后转成 `AssertionError`（Python）或 `DeterministicAssertion`（Midscene），转换时把现场补进消息。
3. **给等待一个几秒的上限。** Playwright 默认 30 秒，一条 step 等满 30 秒，这 30 秒都计入这个 scope 的 job 墙钟预算（`@timeout`），也会拖慢整轮反馈。按页面实际响应给 3 到 10 秒。
4. **瞬态窗口内的多个动作合成一次页面内调用。** 页面只停留一两秒的状态（答对后自动切题、会自动消失的提示）在云端容易漏判：step 代码与远程浏览器之间每次 Playwright 调用要往返几百毫秒，「点击、再点击、读数」分三次调用时，读数已落在窗口结束之后；本机单测的浏览器与 step 代码在同一台机器上，往返延迟低得多，同样的写法仍可能通过，因此本机单测不一定能暴露这个问题。把这几步写成一段页面内脚本，一次 `page.evaluate(...)` 完成并把读到的值一并返回，step 代码只做断言。传字符串时注意 Node 版 Playwright 不会自动调用字符串里的函数表达式（Python 版会），要把参数拼成 JSON 字面量、写成立即调用的表达式。

Python 侧 `from playwright.sync_api import expect` 可以直接用：worker 环境自带 Playwright。Midscene 侧**运行期不要 import `playwright`**：worker 只把 `@gherkai/worker-midscene` 这一个包名解析到自己那份，别的包名按 Node 的默认规则从 step 文件所在目录逐级向上查找 `node_modules`。项目按下文装了单测用的开发依赖时，本机能找到你项目里的那份 Playwright（与 worker 用的不是同一份）；云端镜像里只复制了 `steps/`、没有这份 `node_modules`，同一个文件在云端加载失败，worker 拒绝启动。`import type { Page } from "playwright"` 只当类型用、编译期擦除，可以写。

## 写得能诊断：失败消息带现场

确定性 step 不产生截图与模型思考，失败时 `gherkai explain` 里这一步只有一行原因，云端更是只剩这一行（设备目标上判为 failed / error 的确定性 step 另有页面地址、控件摘要与原始控件树，见 [`running-and-results.md`](./running-and-results.md)「看失败原因」）。消息必须自带现场：当前页面地址、用的选择器、期望值与实际值（长文本截断）。「断言未过」「元素不可见」这种消息在云端等于没有信息。消息最长 8192 字节（按 UTF-8 计，约 2700 个汉字），更长的只保留开头部分，完整文字在 worker 日志里（见 [`running-and-results.md`](./running-and-results.md)「看失败原因」），所以把最要紧的现场写在消息前面。下面 Python 与 TypeScript 两侧的判定函数都这么做。

## 组织与单测：判定逻辑与注册分离

推荐的目录形态：

```
steps/
  _checks.py        # 判定逻辑（Python），只依赖 Playwright 的 Page；_ 开头，worker 不当 step 文件加载
  _checks.mts       # 同一组判定的 TypeScript 实现
  cart.py           # 注册（薄壳）：模式 + description / example，调用 _checks
  cart.mts          # 同上，Midscene 侧
  test_checks.py    # Python 单测：worker 跳过 test_ 开头的文件
  cart.test.mts     # TypeScript 单测：worker 跳过 .test. 文件
```

这样分的理由有三条：判定逻辑能在本地用真浏览器单测；两侧能共享同一份选择器表；辅助模块不会被当成 step 文件加载（Midscene 侧一条都不注册的文件会让 worker 拒绝启动）。

判定函数（两侧）：

```python
# steps/_checks.py
from playwright.sync_api import Page, expect


def element_visible(page: Page, selector: str, timeout_ms: int = 5000) -> None:
    """选择器命中的元素在 timeout_ms 内可见；否则抛 AssertionError（step 记 failed），消息带页面地址与选择器。"""
    try:
        expect(page.locator(selector)).to_be_visible(timeout=timeout_ms)
    except AssertionError as e:
        first = str(e).splitlines()[0] if str(e) else ""
        raise AssertionError(f"元素 {selector} 应可见但没有（页面 {page.url}）：{first}") from e
```

```ts
// steps/_checks.mts
import type { Page } from "playwright";
import { DeterministicAssertion } from "@gherkai/worker-midscene";

export async function elementVisible(page: Page, selector: string, timeoutMs = 5000): Promise<void> {
  try {
    await page.locator(selector).waitFor({ state: "visible", timeout: timeoutMs });
  } catch (e) {
    const first = String((e as Error).message ?? e).split("\n")[0];
    throw new DeterministicAssertion(`元素 ${selector} 应可见但没有（页面 ${page.url()}）：${first}`);
  }
}
```

注册文件只剩薄壳：

```python
# steps/cart.py
from gherkai_worker_novaact.deterministic import deterministic

from . import _checks


@deterministic(r'元素 "(?P<sel>[^"]+)" 可见',
               description="断言选择器命中的元素可见（精确判定，不走 AI）",
               example='Then 元素 "#submit" 可见')
def element_visible(ctx, sel):
    _checks.element_visible(ctx.page, sel)
```

```ts
// steps/cart.mts
import { deterministic } from "@gherkai/worker-midscene";
import { elementVisible } from "./_checks.mts";

deterministic(
  '元素 "(?<sel>[^"]+)" 可见',
  async ({ page }, { sel }) => elementVisible(page, sel),
  { description: "断言选择器命中的元素可见（精确判定，不走 AI）", example: 'Then 元素 "#submit" 可见' },
);
```

单测在本地用真浏览器、本地页面进行，不开云端浏览器会话、不调模型、不需要 AWS 凭证。测的是判定函数，不是注册文件：Python 的注册文件用相对导入，只在 worker 的加载环境里成立。

```python
# steps/test_checks.py
import pytest
from playwright.sync_api import sync_playwright

import _checks  # pytest 把测试所在目录放进导入路径，直接导入辅助模块


@pytest.fixture(scope="module")
def page():
    with sync_playwright() as p:
        browser = p.chromium.launch()
        yield browser.new_page()
        browser.close()


def test_visible_passes(page):
    page.set_content('<button id="submit">go</button>')
    _checks.element_visible(page, "#submit")


def test_hidden_fails_with_context(page):
    page.set_content('<button id="submit" hidden>go</button>')
    with pytest.raises(AssertionError, match=r"#submit"):
        _checks.element_visible(page, "#submit", timeout_ms=300)
```

```ts
// steps/cart.test.mts
import { after, before, test } from "node:test";
import assert from "node:assert/strict";
import { chromium, type Browser, type Page } from "playwright";
import { DeterministicAssertion } from "@gherkai/worker-midscene";
import { elementVisible } from "./_checks.mts";

let browser: Browser;
let page: Page;
before(async () => { browser = await chromium.launch(); page = await browser.newPage(); });
after(async () => { await browser.close(); });

test("visible passes", async () => {
  await page.setContent('<button id="submit">go</button>');
  await elementVisible(page, "#submit");
});

test("hidden fails with context", async () => {
  await page.setContent('<button id="submit" hidden>go</button>');
  await assert.rejects(elementVisible(page, "#submit", 300),
    (e: unknown) => e instanceof DeterministicAssertion && /#submit/.test((e as Error).message));
});
```

运行方式与开发依赖（只装在你的项目里，与 gherkai 命令行的安装无关）：

```bash
# Python 侧：pytest 与 playwright 作为项目的开发依赖；浏览器装一次
uv add --dev pytest playwright && uv run playwright install chromium
uv run pytest steps

# TypeScript 侧：playwright 与 @gherkai/worker-midscene（取 DeterministicAssertion 与类型）作为开发依赖
npm i -D playwright @gherkai/worker-midscene && npx playwright install chromium
node --test steps/*.test.mts          # Node 22.18 起原生执行 .mts；更早的 22.x 写 node --experimental-strip-types --test steps/*.test.mts
```

单测与下一节的本地核对都通过之后才值得实际运行：实际运行开云端浏览器会话、调用模型，只在要真实结果时做。

### 改一条已在用的 step

- 改判定逻辑：先单测，再按下一节核对清单与标注；云端还要重新构建镜像并推送，见 [带到云端](#带到云端)。
- 改措辞（`example`）：`example` 就是 feature 作者照抄的接口，改它等于改所有用到它的 feature。宁可加一条新模式、旧模式保留一段过渡期，但两条模式不得同时命中同一句 step 文本。
- 删 step：先在全部 feature 中搜索，确认没有用例用到它；删后那些 step 会静默改由 AI 判定，`plan` 里标注消失是唯一信号。

## 在本机核对

下面这几条命令都要在本机拉起对应引擎的 worker，两个引擎的装法见 [`getting-started.md`](./getting-started.md)。

```bash
gherkai list-deterministic --engine novaact --steps-dir ./steps   # 人读清单
gherkai list-deterministic --engine midscene --json               # 机器可读
gherkai plan features/*.feature --steps-dir ./steps                # 每个 step 走确定性还是 AI
gherkai doctor --backend local --steps-dir ./steps                 # 目录与加载结果
```

- `list-deterministic`：一张五列表格——示例、说明、模式、关键字（没有声明的显示「任意」）、目标（这条 step 在该引擎上实际可用的测试目标；声明了该引擎不支持的目标时单独注明，含义见 [`engines.md`](./engines.md)），每条一行；`--engine` 缺省 `novaact`；清单含内建与你注册的全部条目。该引擎的 worker 没装时命令以退出码 2 结束，并原地给出安装命令。
- `plan`：命中的 step 后面标 `← 确定性: <说明>`，冲突与写法同关键字不符的都标 `← ⚠`（后者写出这条 step 接受的关键字），走 AI 的不标（减少噪声）。某个引擎的 worker 不可用时 `plan` 不会失败，但该引擎的 step 一个标注都没有，stderr 会说明标注已降级——这种情况下不要把「没有标注」读成「都走 AI」。示例 `.feature` 在仓库的 [`features/`](../../features/) 目录。
- `doctor --backend local`：只查本机；项目配置文件把后端设为 `cloud` 时，不加 `--backend local` 就只查云端、不列 `engines.*` 与 `steps.*` 各行。`steps.dir` 显示解析到的目录（没有目录时说明只有内建 step），`steps.load.<引擎>` 显示该引擎加载后共有多少条。有文件加载失败的引擎不可用：这一行不出现，`engines.<引擎>` 行写出 worker 的报错，用到这个引擎的 `run` 与 `submit --backend local` 在执行之前以退出码 2 结束。

这些命令都不建浏览器会话、不调模型，不产生模型费用。

## 加载失败的表现

任何一个 step 文件加载不了，命令就**拒绝运行**，不会跳过它——跳过等于把这些精确判定改成 AI 判定，而 run 仍可能报通过。

| 症状 | 原因 | 怎么办 |
|---|---|---|
| `plan` / `run` / `submit` 在起第一个 job 前以退出码 2 结束，点名某个文件与异常 | 该文件有语法错误或缺依赖 | 先修那个文件 |
| 启动即报错并点名文件与那条模式，消息为 `deterministic(…) 注册缺 description/example：两者必填…` | 注册时 `description` 或 `example` 给了空串；Midscene 上还包括第三个参数里没有写这个字段 | 补齐两个字段 |
| Nova Act 上启动即报错，只点名文件，消息为 `TypeError: deterministic() missing 1 required keyword-only argument: 'description'`（或 `'example'`） | Nova Act 的注册漏写了 `description=` 或 `example=` 这个参数 | 补齐两个字段 |
| 启动即报错并点名文件与那条模式，消息为 `… 的 pattern 不是字符串：模式要写成字符串形式的正则表达式，不传正则对象`，或 `… 的 description 不是字符串：description 与 example 都要写成字符串`（`example` 同理） | 注册时模式、`description` 或 `example` 不是字符串：模式传了编译好的正则（Python 的 `re.compile(...)`、TypeScript 的 `/…/` 字面量），或说明、示例传了数字等别的值 | 模式改成字符串形式的正则表达式（Python 写 `r'…'`，TypeScript 写 `'…'`），说明与示例写成字符串 |
| 启动即报错并点名某条模式，消息提到 `keywords` | `keywords` 声明为空、有重复，或取值不在 `Given` / `When` / `Then` 之内 | 改成这三个关键字的非空子集，或去掉声明 |
| Midscene 报某个文件一条确定性 step 都没注册 | 该文件没在顶层调用 `deterministic(...)`，或按文件路径导入了另一处安装的同名包 | 确认顶层有注册调用，且导入写的是包名 `@gherkai/worker-midscene` |
| 命令以退出码 2 结束，说 `--steps-dir`、`GHERKAI_STEPS_DIR` 或配置文件的 `steps-dir` 指的目录不存在 | 路径写错或目录被移走 | 改成正确路径 |
| `list-deterministic`、`plan` 或执行前预检以退出码 2 结束，只有一句解析错误、没点名文件 | 常见成因有两种：`steps/` 里有文件加载失败，或这个 worker 不认能力自述这个入口 | 先排查 `steps/`：执行 `gherkai list-deterministic --engine <引擎> --steps-dir <一个空目录>`，能列出清单就是 `steps/` 里有文件加载失败，把文件逐个放进那个空目录重试、找出是哪一个；仍报同一句时，换用 worker 协议版本与命令行工具相同的 worker（按 `gherkai --version` 显示的发行版本安装）后重试，见[排错](./troubleshooting.md)「安装与版本」 |
| 写了 `steps/` 却全部走 AI，或少了几条 | 目录没被读到；Midscene 侧文件用了 `.mts` / `.mjs` 以外的扩展名（被跳过，不报错）；或正则与 step 文本不匹配 | 确认 `--steps-dir` 指对，扩展名改成 `.mts` 或 `.mjs`，再用 `list-deterministic` 核对清单条数，对照 `example` 改 step 文本 |

写法问题不会让加载失败，只在判定结果上露出来：

| 症状 | 多半是 | 怎么办 |
|---|---|---|
| 偶发判否，但手动打开页面时元素可见 | 读取了瞬时值（`is_visible()` / `isVisible()`、页面未就绪就取文本） | 换成带等待的判定，见 [写得稳](#写得稳等待与判定) |
| 判定不成立却记 `error` 而不是 `failed` | 抛的是 `TimeoutError` 或别的异常 | 捕获后转成 `AssertionError` / `DeterministicAssertion`，补上现场 |
| Nova Act 上这一步记 `error`，Midscene 上正常 | Python handler 写成了 `async def` | 改成同步函数 |
| Midscene 上 `plan` 没有确定性标注，Nova Act 上有 | Midscene 侧文件扩展名是 `.ts` / `.js`（收集时静默跳过），或只写了 Python 一侧 | 改成 `.mts`，或补另一侧 |
| 云端失败只剩一句「断言未过」 | 失败消息没带现场 | 消息里带页面地址、选择器、期望与实际，见 [写得能诊断](#写得能诊断失败消息带现场) |

更多症状与处置见 [`troubleshooting.md`](./troubleshooting.md)。

## 带到云端

`--backend cloud` 时 worker 运行在云端容器里，读不到本机的 `steps/`：用 `--steps-dir` 或配置文件的 `steps-dir` 指定目录时会打一句提示，用 `GHERKAI_STEPS_DIR` 或默认 `./steps` 时没有提示，本机目录一律不生效。云端要用的确定性 step 需要构建成一个 worker 镜像 variant（在基础镜像上复制 `steps/`），由部署方推送后用 `--worker-variant` 选用。构建、推送与默认指针见 [`cloud-backend.md`](./cloud-backend.md)。

因此改完 `steps/` 之后必须重新构建并推送镜像，云端才会用上新版本：提交时不比对镜像里 step 的新旧，新写的 step 在云端会改由 AI 判定，改过的 step 仍按镜像里的旧版本执行。

## 更多

想了解这套机制内部如何运转（同一张注册表怎么同时喂清单、`plan` 标注与实际运行，本机与云端为什么是两个真值源），见 [`../internals/deterministic-step-lifecycle.md`](../internals/deterministic-step-lifecycle.md)。`--steps-dir` 之外的选项与环境变量见 [`configuration.md`](./configuration.md)。
