# 0036. 确定性能力暴露：worker 自述注册表，CLI 按引擎查询

> **Status:** Partially-superseded-by 0050 —— 决策 1 的注册面签名由 [0050](./0050-deterministic-step-handles-and-testing.md) 扩成按句柄种类分键的多实现形态（单函数写法原样兼容），元数据加可选 `keywords`；其余结论不变，以下是追加而非取代：`plan` 标注降级的例外与 `--steps-dir` 查询面由 [0037](./0037-distribution-and-packaging.md) 决策 4 追加；能力自述对象的顶层 `targets`、会话预热支持键与条目级 `targets`，以及 `list-deterministic` 的目标列、plan 的按目标核对、Midscene `min_grace_s` 取桌面与设备两条收尾路径各自之和的较大者由 [0049](./0049-worker-capabilities-targets-keys.md) 追加；`--steps-dir` 取值链里的项目配置文件一层由 [0053](./0053-project-config-file.md) 决策 2 追加。

## 背景与问题

确定性 step 由测试开发在 **worker 侧注册表**维护（[0022](./0022-bdd-runner-retired-core-parses-thin-worker.md)：`(模式 → handler)`，TS/Python 两份、模式对称），feature 作者写自然语言、默认走 AI（[0020](./0020-step-phrasing-default-ai-deterministic-scaffold.md)）。信息不对称由此而生：**写 feature 的人无从得知当前引擎支持哪些确定性能力**——哪些措辞会命中精确 handler（确定性、免投票、省钱），哪些落到 AI。此前唯一的"可发现性"是脚手架文件里的代码注释，消费者只能是读代码的人。

**与 [0020](./0020-step-phrasing-default-ai-deterministic-scaffold.md)「QA 零预设」的关系（澄清而非反转）**：零预设说的是「QA **不必学**任何措辞也能写 feature」（AI 兜底），本 ADR 加的是「QA **可以查**当前有什么确定性能力可复用」——可选的查询面不构成预设，默认 AI 的哲学不变。

## 决策

### 1. 注册面扩元数据（暴露的前提）

注册一条确定性 step 时**必须**带人话元数据（裸正则对 feature 作者不可读）：

- `description`：这步做什么（一句话）；
- `example`：feature 里怎么写（可直接抄的 step 文本示例）。

TS `deterministic(pattern, handler, { description, example })` / Python `@deterministic(pattern, description=…, example=…)`——两侧 API 形态各随语言习惯、字段对称（[0022](./0022-bdd-runner-retired-core-parses-thin-worker.md) 对称要求延伸到元数据）。（多句柄形态与 `keywords` 见 [0050](./0050-deterministic-step-handles-and-testing.md) 决策 1）

### 2. worker 自述：注册表清单是能力自述对象的一个键

worker 的能力自述入口（`--capabilities`，契约见「5.」）**不建会话、不读 stdin、零费用**，返回对象里的 `deterministic_steps` 键就是注册表清单：JSON 数组，每项 `pattern`（原始串）+ `description` + `example` + `keywords`（接受的关键字，[0050](./0050-deterministic-step-handles-and-testing.md) 决策 1；缺省三个全部）+ `targets`（该条目有实现的测试目标，由句柄推出，0050 决策 1；缺键语义与交集规则见 [0049](./0049-worker-capabilities-targets-keys.md) 决策 2、3）。

- **真值单一**：清单直接从注册表代码生成，engine 侧加/改确定性 step，查询结果即时跟随——零第二事实源。
- **跨语言被既有架构吸收**：TS/Python 注册表无法被 CLI（Python）直接 import，「spawn 子进程 + 结构化输出」正是本项目 worker 交互的既有形态（[0024](./0024-worker-core-protocol.md)）；自述是 worker 的第二个入口形态（第一个是跑 job），不触碰 job 协议本身。
- 与 [0022](./0022-bdd-runner-retired-core-parses-thin-worker.md)「设计要点」节「匹配放 worker，不放核心」条（核心对 step 语义无知）的红线相容：core/CLI 仍不持有、不解释 pattern——只是转述 worker 的自述。

### 3. CLI 子命令 `list-deterministic --engine <name>`

- **按引擎查询**（与 `run` 同一引擎集合）：`--engine` 默认 `novaact`（即 `--default-engine` 的内建缺省；不跟随项目配置文件的 `default-engine`——`--engine` 属按次选择型、不进配置文件，[0053](./0053-project-config-file.md) 决策 3）、choices 来自引擎注册表——只返回指定引擎的清单，不做全量聚合。
- `--json` 输出机器可读（stdout 只放核心产出，对齐既有输出契约）；文本模式以表格呈现示例、说明、模式、关键字、目标五列（示例列在前，是 feature 作者的复制来源，ADR 0047；关键字列取条目的 `keywords`（[0050](./0050-deterministic-step-handles-and-testing.md) 决策 1），未声明子集时显示「任意」；目标列见 [0049](./0049-worker-capabilities-targets-keys.md) 决策 6）。
- `--steps-dir DIR`（flag > env `GHERKAI_STEPS_DIR` > 项目配置文件的 `steps-dir`（[0053](./0053-project-config-file.md) 决策 2，相对配置文件所在目录）> 默认 `./steps` 存在即用）：查询入口同样加载使用方的确定性 step 目录，故清单 = 内建导航条目 + 使用方定制；解析与加载机制见 [0037](./0037-distribution-and-packaging.md) 决策 4。
- 纯本地 spawn（秒级）、零 AWS；清单取能力自述对象的 `deterministic_steps`（`compose.query_capabilities`）；worker 起不来、超时或输出读不成 → 退 2 带诊断。

### 4. plan 命中标注：「我写的这句会不会命中」

**用例预检的派发标注那半归本 ADR**——[0025](./0025-plan-module-feature-to-jobs.md) 把它交割到这里（解析与校验那半留在 plan 模块，匹配语义不进 core）。清单查询解决「有什么可用」；feature 作者还需要「**我写的这句会不会命中**」——`plan` 预检对每个 step 标注路由预期。**不做 CLI 侧复刻匹配**（TS/Python 正则方言不同：`(?<n>)` vs `(?P<n>)`；复刻匹配语义 = 对 [0022](./0022-bdd-runner-retired-core-parses-thin-worker.md)「设计要点」节「匹配放 worker，不放核心」条的漂移面），机制 = **worker 批量 match 查询**：

- worker 第三入口 `--match-steps`：stdin 收 `{keyword, text}` JSON 数组，对每条用**同一注册表、同一 search 实现**回答 `null`（走 AI）/ `{pattern, description}`（命中）/ `{conflict:[patterns]}`（命中多条）/ `{keyword_mismatch: pattern, keywords:[…]}`（命中但该条目不接受这个关键字，实际执行记 error；[0050](./0050-deterministic-step-handles-and-testing.md) 决策 1），stdout 一行 JSON 即退——匹配语义 100% 留在 worker。match 用**裸 step 文本**，与真跑派发的匹配面完全一致（不 unquote、不拼 argument，[0024](./0024-worker-core-protocol.md)）；关键字只用于核对条目的 `keywords` 声明，不进模式匹配。
- **条目只接受 `{keyword, text}` 对象**：两个键都在，`text` 是 step 原文（字符串），`keyword` 是该 step 的关键字或 null——null 表示不核对关键字、只回答命中与否，与 job 行「无值写 null」同一规则（[0024](./0024-worker-core-protocol.md)「worker 协议版本与 job 行的键」条）。stdin 的读法与 job 行共用解码、文本预检与解析的那一段（[0024](./0024-worker-core-protocol.md) 同条）：先严格按 UTF-8 解码，再过与 job 行相同的文本预检（嵌套至多 32 层、数字字面量至多 64 个字符），再按标准 JSON 解析，`NaN`、`Infinity`、`-Infinity` 不收；读不成或超出预检的上限即整批拒绝，两个 worker 对同一份输入给同一结论。预检排在解析之前的理由与 job 行相同：两侧解析器自身的上限不同，嵌套或数字长度超出其中一侧上限的输入不先拦下，两侧的结论就不同，其中一侧以解释器的报错结束；预检的两个上限远在两侧解析器的上限之内，命令行工具写出的输入是扁平的对象数组、不含数字字面量（step 原文里的数字与括号都在字符串里，预检不计），不会被它拒绝。stdin 不是 JSON 数组、或任一条目不是这一形态（如裸字符串、缺键、`text` 不是字符串）时 worker 整批拒绝、不逐条跳过：stderr 写一句只陈述事实的说明——匹配查询的输入不合这个 worker 的 worker 协议版本 N 的形态，没有回答（输入不带协议版本，只能陈述 worker 这一边）——并以退出码 2 结束，不带堆栈、stdout 不出结果；worker 核 job 行的协议版本不合时同样只陈述事实（[0024](./0024-worker-core-protocol.md) 同条）。理由：match 查询的输入不带协议版本号，条目形状就是这个入口上的版本信号——1.4 的命令行工具发裸字符串数组，1.5 起只发对象，1.5 的 worker 协议版本因此与 1.4 的值不同（理由与被拒的兼容分支见 0024 同条）；逐条跳过等于把那几条静默标成走 AI。CLI 侧不为此另设分支：worker 的非零退出与使用方 steps 目录加载失败同属 `WorkerSelfDescribeError`（「5.」末段），`plan` 按下文「例外」以退出码 2 结束并转述 worker 的这一句，不降级为无标注；1.4 的命令行工具对 match 查询的非零退出同样以退出码 2 结束，故旧命令行工具配新 worker 时使用方看到的错误信息转述的是这一句，而不是 worker 的回溯。
- **回答的读法**：命令行工具按标准 JSON 解析 worker 的 stdout，`NaN`、`Infinity`、`-Infinity` 不属标准 JSON，读到它们按输出不是合法 JSON 处理（取不到，见下「标注默认开」条与「5.」）；按双精度读成无穷的数字与位数超出可读范围的整数字面量同样读不成，按取不到处理、说明照实写；stdout 不是 UTF-8 编码的文本时同样按取不到处理，说明写的是这一种、不说成不是合法 JSON。字符串里不成对的代理项不在此列，照常读出：使用方 step 的模式可以带代理项（不带 `u` 标志的正则用代理项区间匹配基本平面之外的字符），在这里拒绝会让能执行的 step 不能用，`run` 与 `submit` 被拒、`plan` 失去标注；带着代理项的字符串怎样写出见 [0041](./0041-agent-facing-cli-affordances.md) 决策三「写不出的字符」条。数字没有这样的出路：读成无穷的数字照收之后，原样带出条目的 `list-deterministic --json` 会写出 `Infinity`，文档不再是标准 JSON；两个引擎的 worker 的序列化都写不出这样的数字，拒绝不影响它们。能力自述同此。解析得出之后按上一条的形态核：是与发出的 step 逐条对应的数组，每条是 `null` 或三种命中结果之一，各键的类型如上（`pattern`、`description`、`keyword_mismatch` 是字符串，`conflict`、`keywords` 是字符串数组）；出现了的已知键都核类型，不看这条回答属哪一种结果。不认识的键忽略：读出的结果只带它那一种结果的键（三种结果按命中多条、关键字不符、命中的次序分辨），别的键不带进 plan 的输出——`requires` 由命令行工具按 scope 的目标补上（[0049](./0049-worker-capabilities-targets-keys.md) 决策 6），不取自回答。不合即回答取到了而不合约定，与能力自述取到了而不合约定同一类（「5.」）：plan 以退出码 2 结束、不降级，说明写明是第几条回答的哪一处。归入取不到被拒：取不到是环境问题，协议版本相同的 worker 给出不合约定的回答不是，降级成无标注会把它藏起来；逐键的类型不核也被拒：读的一方拿这些键作映射的键、拼进说明，类型不对时以解释器的报错结束。
- **匹配查询的前置：先核协议版本**。plan 对本次用到的每个引擎先取能力自述（「5.」），由 `compose.query_capabilities` 当场核契约，与 `run` / `submit` 的执行前预检及 `list-deterministic` 核的是同一道检查（[0024](./0024-worker-core-protocol.md)「worker 协议版本与 job 行的键」条；plan 在标注前对每个引擎恒探一次自述，见 [0037](./0037-distribution-and-packaging.md) 决策 4「提交侧同样前置」）。`schema_version` 与命令行工具的 worker 协议版本不同时，plan 以退出码 2 结束、转述协议版本不同的诊断：这句诊断由 `query_capabilities` 一处给出，陈述两边的 worker 协议版本（说明的形态归 [0037](./0037-distribution-and-packaging.md) 决策 7），plan 与这三个命令转述的是同一句；worker 拒绝 job 行与拒绝匹配查询各有自己陈述事实的一句（[0024](./0024-worker-core-protocol.md) 同条与上条）；自述的其余部分不合契约（`schema_version` 缺键或不是整数、`engine` 身份位不符、载荷键形态不对）同样以退出码 2 结束、转述该项诊断；其中 `schema_version` 缺键或不是整数与自述不是 JSON 对象同一种处置，说明同样是读不出它的 worker 协议版本，不读作 0、不按协议版本不同陈述（0 在协议版本上没有定义，读作 0 会把不合约定的自述说成版本不同，处理办法随之指错；说明的形态归 [0037](./0037-distribution-and-packaging.md) 决策 7）。两种情形都不发匹配查询；核对通过之后才按引擎发匹配查询，自述取不到时的处置见下两条。理由：协议版本是两个方向共用的判据，plan 不应比 `run` 更宽；匹配查询的输入不带版本号，新命令行工具配已经发布的旧 worker 时，只有先核自述才看得出不兼容——1.4 的 Midscene worker 把对象条目当作文本去匹配、逐条答作走 AI 并以 0 退出（[0024](./0024-worker-core-protocol.md) 同条），回答的形状完全合法，在匹配查询这一侧无从识别（先匹配、后核版本的顺序被拒，见「被拒方案」节）。
- plan 按引擎分组 step、每引擎一次 match 查询；命中之后按 scope 目标核对（[0049](./0049-worker-capabilities-targets-keys.md) 决策 3、6），用的是上一条先取到的同一份能力自述，目标拒绝（[0048](./0048-test-targets-device-and-ui-kind.md) 决策 4）也用它，故自述取到时每引擎至多 spawn 两次（自述一次、match 一次）；自述取不到（下条 best-effort 所指的情形）时只警告，取不到这一结果在本次 plan 内复用、不再重问：目标不核对，匹配查询照发、命中照标确定性；定位不到 worker 时匹配查询同样无从发出，该引擎无标注；文本视图行尾标 `← 确定性: <description>`（AI 不标——噪声控制）、`--json` 给每 step 注 `deterministic` 键（plan 视图字段、非 definition）。
- **标注默认开 + best-effort 按引擎降级**：引擎环境未装、查询取不到结果只让该引擎的 job 无标注（stderr 警告），plan 核心功能保持零依赖不受影响。**例外 = 使用方 `steps/` 目录加载失败**（使用方代码错误，不是「环境没装」）→ `plan` 不降级、直接退 2 并转述 worker 诊断：降级成「无标注」等于把使用方定制 step 静默换成 AI 兜底，属最忌的静默降级（目录约定、两个非 job 入口与 fail-loud 机制见 [0037](./0037-distribution-and-packaging.md) 决策 4）。**worker 协议版本不同同样不在降级之内**：自述取到了、只是与命令行工具不兼容，不是「环境没装」，按上文「匹配查询的前置」条以退出码 2 结束；降级只留给取不到结果的情形（定位不到 worker、worker 起不来、超时、输出读不成），分类见「5.」末段。plan 的承诺从「不起 worker」校准为「零 AWS、零花费、零副作用」——本地瞬时 worker 子进程（自述模式）不违本质。
- **冲突预检是附加价值**：命中多条模式在真跑时该 step 会 error（[0022](./0022-bdd-runner-retired-core-parses-thin-worker.md)），plan 提前以 ⚠ 标注 + stderr 警告暴露；**退出码仍 0**——注册表冲突是工程侧资产问题（feature 作者改措辞可避开、但无权修注册表），不该挡 feature 作者的 plan（与 FeatureContractError=definition 层矛盾退 2 分层）。

### 5. worker 自述：`--capabilities`（唯一的自述入口）

worker argv 带 `--capabilities` 时：**不建会话、不读 stdin、零费用**，把自己的能力声明作一个 JSON 对象打到 stdout、退出 0：

```json
{"schema_version": 2, "engine": "<name>", "min_grace_s": <number>, "deterministic_steps": [{"pattern": "...", "description": "...", "example": "...", "keywords": ["Given", "When"]}], "model_id": "<该 worker 实际会用的模型 id>"}
```

- 顶层 `targets`（必有）、条目级 `targets` 与会话预热支持键由 [0049](./0049-worker-capabilities-targets-keys.md) 决策 1、2 在本对象上增设，键形态、缺键语义归该篇，不另加号的依据见该篇决策 1「为什么不加号」条；1.5 的 worker 协议版本与 1.4 的值不同，原因是 match 查询条目形状的变化（见「4.」与 [0024](./0024-worker-core-protocol.md)「worker 协议版本与 job 行的键」条）。
- `min_grace_s` 是 [0024](./0024-worker-core-protocol.md) grace 硬约束的下限——Nova = `NOVA_ACT_TIMEOUT_S`（组合根注入的 env，缺省 120）+ margin（worker 常量，可 env 覆盖）；Midscene = 桌面与设备两条 SIGTERM 收尾路径各自的超时预算之和 + 余量、取较大者（一个 worker 进程只走其中一条，推导见 [0049](./0049-worker-capabilities-targets-keys.md) 决策 5），由 worker 里那些预算常量算出、不另写字面量。
- `deterministic_steps` 是注册表清单（「2.」）。该入口与 job 模式、match 查询一样**先加载 steps 目录**（[0037](./0037-distribution-and-packaging.md) 决策 4），故清单 = 内建导航条目 + 使用方定制，加载失败在这里就 fail-loud——`run` 的执行前预检因此只需 spawn 一次：同一份自述同时给出「steps 加载成功、清单、grace 下限、目标、模型」。条目的 `pattern` 必有、是字符串，`description` 与 `example` 出现时是字符串：读的一方拿 `pattern` 作映射的键、把这几项拼进输出，缺键或类型不对时不合约定，不留到用它的地方以解释器的报错结束。
- `model_id` 是该 worker 起 job 时会用的模型 id——两引擎规则一致：「默认锁定一个具体 id + worker 一侧 env 覆盖」，各自的默认值与覆盖 env 见 [0044](./0044-engine-model-selection-and-override.md) 决策 1/2；`doctor` 据此显示当前模型——覆盖过 env 的机器一眼可见。
- **worker 只有两个非 job 入口**：本入口（自述、无输入）与 `--match-steps`（查询、stdin 收 `{keyword, text}` JSON 数组，「4.」）。**加键不加入口**：将来的能力（如 browser 后端，[0037](./0037-distribution-and-packaging.md)「重议闸门」节）都是本对象的新键；`schema_version` 的值是 worker 协议版本（与 job 行的 `schemaVersion` 同一个数，[0024](./0024-worker-core-protocol.md)）；它在自述里的位置与含义是跨版本不变的约定（[0037](./0037-distribution-and-packaging.md) 决策 7），何时加号按同篇的七问。
- **镜像的能力标注取自本对象里构建时就确定的键**（`engine`、`targets`、会话预热支持键；协议版本另成一个标注）：推送时按下段同一份契约校验，两个身份位由能力标注里的 `engine`（须等于推送给的引擎）与协议版本标注承担，必有键缺席即不合约定，只有可省的键缺席读作不支持；键与校验写全在 [0038](./0038-worker-image-delivery.md)「概念模型」节下「镜像标注」段。推送时的校验只为提前拒绝：同一协议版本下各发行版本认识的可省键可以不同，解读对应关系记录里能力对象的一方（云端提交、`deploy list-workers`、`doctor --backend cloud` 的逐引擎一行）在解读之前按自己的契约，经下段这同一处再校验一次，两个身份位是能力对象里的 `engine`（须是记录所在的引擎）与记录里的协议版本（理由与各处不合约定时的处置在 0038 同段）。云端提交据此与本机执行之前做同一种判断。

组合根侧（`compose.query_capabilities(engine, steps_dir)`，进程内按「引擎 + steps 目录」缓存整份对象；`engine_min_grace` 从该引擎任一份缓存取 `min_grace_s`——下限与 step 无关——没有才无 steps 地问一次）**当场核契约**：两个身份位（`engine` 须等于所问引擎——定位链第一级是 env 覆写，指错 worker 路径时不核就静默拿另一引擎的下限；`schema_version` 须等于命令行工具的 worker 协议版本）+ 上列那几个载荷键与 [0049](./0049-worker-capabilities-targets-keys.md) 决策 1 所增各键的形态，**校验集中在这一处、不散到各消费者**，任一不合即 fail-loud 且**不写缓存**；spawn 时 `stdin=DEVNULL`（不认该 flag 的 worker 会掉进 job 模式读 stdin，继承 TTY 就挂到超时、诊断指错方向）。query 本身对失败一律 fail-loud、不回落常量（降级与否由消费者决定），失败按成因分三类、各由异常类表达，消费者据类区分、不解析消息文本：worker 起来了但非零退出抛 `WorkerSelfDescribeError`；stdout 解析成 JSON 之后契约不合（身份位或载荷键，含 `schema_version` 缺键、不是整数或与命令行工具的 worker 协议版本不同）是「取到了、不兼容」；定位不到 worker（`WorkerNotFoundError`）、worker 起不来（命令不可执行、工作目录不可用）、自述超时、stdout 读不成（读法见「4.」「回答的读法」条）是「取不到」。`run`/`submit`/`list-deterministic` 三类都退 2；plan 只对「取不到」降级（目标不核对，匹配查询照发、命中照标确定性；match 查询自身取不到结果时该引擎无标注；见「4.」），前两类同样以退出码 2 结束：取不到是环境问题，不兼容与使用方 steps 加载失败不是，降级成无标注会把它们藏起来。grace 下限**只在本机后端查**——云端后端的 worker 跑在 Fargate、运行期 grace 到不了它（真实宽限 = task-def 的 `stopTimeout`），且提交机器不必装 worker，见 [0024](./0024-worker-core-protocol.md)「引擎自报下限」条。

## 被拒方案（护栏）

- **外置清单文件**（engine 侧维护 YAML/JSON、CLI 直接读）——双事实源：代码里的 pattern 与清单必然漂移（本项目文档纪律反复打击的形态）；且违 [0022](./0022-bdd-runner-retired-core-parses-thin-worker.md)「设计要点」节「匹配放 worker，不放核心」条（清单文件若被 CLI 用于匹配即"核心懂 step 语义"）。
- **run 时在协议事件上标记确定性命中**——[0024](./0024-worker-core-protocol.md) 已主动删除 step 的 `kind` 字段（派发细节 core 不消费），为查询反转该收窄不值；且"跑后知道"不解决"写前不知道"。
- **plan 先发匹配查询、再取能力自述**——版本核对排在匹配查询之后，不兼容要到自述这一步才看得见，而那时它被当作「自述取不到」处理：1.5 的命令行工具配 1.4 的 Midscene worker 时，worker 把对象条目当作文本匹配、逐条答作走 AI 并以 0 退出，随后自述的 `schema_version` 为 1、不等于 1.5 的值，被归入取不到而降级，plan 以退出码 0 结束、全部 step 无标注，还附一条以「能力自述取不到」开头的降级警告，把版本问题当作环境问题处置；配 1.4 的 Nova worker 时，worker 收到对象条目即带回溯退出，plan 只能转述这段回溯、把版本不一致列为可能的成因之一。版本核对改为匹配查询的前置，见「4.」「匹配查询的前置」条。
- **全量（多引擎聚合）清单**——查询语义按引擎（QA 的 scope 用哪个引擎查哪个）；两引擎对称性审计不为此保留全量模式（查两次 diff 即可）。
- **每个自述项一个独立 flag**（曾有 `--list-deterministic` 与 `--capabilities` 并存）——`run` 前置的 spawn 次数随自述项数增长（Nova 每次 spawn 都要 import SDK），两引擎还要维持成对的分派分支与测试；自述项一律进同一个对象，见「5.」加键不加入口。

## 边界与互链

- **与 [0027](./0027-runreport-aggregation-index.md)「确定性 step 产物可观测性」口子的区分**：那是「跑完之后看见做了什么」（run 产物层），本 ADR 是「跑之前知道有什么/会命中什么」（definition 前的查询层）——同源（确定性对外不透明）不同事，各自演进。
- 元数据是注册契约的一部分：缺 description/example 的注册应 fail-loud（防"能力存在但不可发现"回潮）。「缺」指没有给出或是空串，两个引擎同一条规则，不按各自语言的真假值判。注册入口同时核 `pattern`、`description`、`example` 的类型（都是字符串，别的值都按类型不对报）：使用方写错时在加载 steps 目录那一步报出、点名这条模式，不留到命令行工具读能力自述时才按不合约定拒掉整个引擎（「5.」里条目的形态是对别的 worker 的兜底）。
- **目标维度**：每条确定性 step 可用的目标（设备与界面类型）如何自述与标注，见 [0049](./0049-worker-capabilities-targets-keys.md) 与 [0050](./0050-deterministic-step-handles-and-testing.md)。
