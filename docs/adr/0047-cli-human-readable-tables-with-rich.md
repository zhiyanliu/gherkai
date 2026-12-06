# 0047. CLI 人读输出：清单用表格、层级用树、状态上语义颜色，统一由 rich 渲染

> **Status:** Accepted（2026-09-30）

## 背景与问题

CLI 的人读输出里有一类内容是「多行同结构」的清单：`deploy list-workers` 的 variant 表、`list-engines` 的引擎探测结果、`list-deterministic` 的确定性 step 清单、`status` 的 job 清单。此前各自用缩进文本或手工补空格的方式排列，三处问题：手工列宽把中文表头按字符数补空格会歪，按显示宽度补又要各渲染点各写一份；内容变长（如带微秒与时区的时间戳、开发版的长 tag）撑破列宽；没有框线，在演示与截图里辨识度低。演示项目彩排时 `list-workers` 的时间列把 revision 列挤歪，是直接触发。

## 决策

- **凡是「多行同结构」的清单，人读输出用表格渲染；库选 `rich`。** 归入的输出：`deploy list-workers` 的 variant 表、`list-engines`、`list-deterministic`、`status` 的 job 清单、`list-runs` 的 run 清单（[0041](./0041-agent-facing-cli-affordances.md) 决策七）、`doctor` 的检查项（结果 / 检查项 / 说明三列；说明列长文本由表格折行，此前以「长文本不适合表格」排除它是判断失误）。判据：一行一个同类对象、各行字段相同，才是表。
- **表格里的标识列不折断、也不截断。** 一列要么是标识（run 标识、scope 标识、digest、revision、时刻、状态一类，读者要整条读、整条复制），要么是说明类的长文本；后者在格内折行，前者整条在一行里。标识列连同折行列的最小宽度（每列至少 16 格，放得下几个汉字）超过终端宽度时，表按放得下的宽度输出，超出的部分由终端折到下一行：框线在折行处断开，标识仍是完整的。被拒：按终端宽度硬收窄。底层库这时把折行列压到零宽、再把标识列裁短，80 列的终端里 `list-workers` 的 revision `…-worker:13` 显示成 `…-worker:1`、默认 variant 的 `*` 不见（实测），读者照着去核对或清理会指到别的 revision；显示完整而换行的表比显示整齐而有错的表可取。
- **层级结构用树渲染。** `run` 的判定汇总（job → scenario → step，下挂原因与产物地址）、`plan`（job → scenario → step 与派发标注）、`explain`（scope → scenario → step → AI 调用 → 推理与截图）三处此前靠两格缩进承载层级，改为 `rich` 的 `Tree`：引导线代替缩进，每一行属于哪个上级一眼可见。节点文字与此前相同，只有一处例外：`plan` 的标题行与统计行合并为根节点一行，`run` 汇总的标题行与总状态合并为根节点一行、总墙钟时长与成本合计作为根节点的子节点（不再有 `=====` 装饰）；其余节点的文字与字段名（`votes N/M`、`message:`、`thought:`、`screenshot:`、`error:`、`act N vote=`、`← 确定性:`）逐字不变，多行推理的续行仍对齐到 `thought: ` 之后，skill 与文档据此读取。**树不折行**：长的地址、原因、推理文本保持一行、由终端自行软换行，与此前纯文本一致，agent 复制产物地址不会被截断；实现上给树一个远超终端的名义宽度，表格才按终端宽度在单元格内折行。
- **不改形态的**：进度事件流（逐行追加、边执行边打印，没有整体结构可排）。
- **worker 日志前缀的颜色只标来源 scope，按 job 启动顺序分配，调色板不含红绿。** 本机 `run` 把 worker 的 stdout / stderr 逐行透传到 stderr，前缀 `[worker <scope_id>:out|err]` 上色是为了在并发交错的日志里分辨来源，与 out / err、与严重程度无关。此前按 scope_id 的 Python 哈希对 12 色取模：4 个 scope 约四成的运行会撞色，且字符串哈希按进程随机化，同一 feature 每次运行颜色不同；调色板含红绿，与本 ADR 的判定色冲突（红色前缀会被读成该 scope 出错）。改为按 job 启动顺序依次取色（同一次运行内前 8 个 scope 互不撞色、同一 plan 下颜色稳定），调色板为黄、紫红、蓝、青及其亮色共 8 种，红绿留给判定语义、白与默认色留给 core 自身的行。颜色开关与其它人读输出共用一份策略（`gherkai_core.termcolor`：`NO_COLOR` / `FORCE_COLOR` / `TERM=dumb` / 目标流是否终端），此前 worker 前缀只看 stderr 是否终端、不理会 `NO_COLOR`。
- **颜色只作语义标记，映射沿用 ADR 0031 决定二的视觉映射并翻译到终端基础 16 色**：通过绿、失败红、出错紫红（报告页的琥珀在基础色里无对应）、中止亮红（severity 最高、比出错更显眼）、跳过淡显（对应报告页的弱化灰）、运行中青、待执行蓝；次要信息（会话 id、产物地址、成本）淡显；`plan` 的派发标注绿、冲突黄，设备选择行已指定绿、未指定黄；`explain` 里没有判定记录的 scenario（「无记录」或「未完成」）与 step（「无记录」）黄；`doctor` 的结果列 ✓ 绿、✗ 红、- 黄、· 淡显（未查，[0041](./0041-agent-facing-cli-affordances.md) 决策四）。两条纪律：符号与文字仍是信息的主载体，去掉颜色不丢任何信息；只用基础 16 色，跟随终端主题，不用背景色与加粗。开关：`NO_COLOR` 为非空值或 `TERM=dumb` 不上色，`FORCE_COLOR` 为非空值上色（如 `| less -R`），否则看标准输出是否为终端（管道、重定向、CI 日志、测试捕获下不发任何 ANSI 序列）；非空语义同 no-color.org 与 rich。用户文本（step 原文、失败消息、推理）不解析标记语法，方括号不会被当成样式。
- **选 `rich` 的理由**：自带东亚宽字符的宽度表，中文表头与 ASCII 数据对齐正确；表格、树、样式都是现成组件；非终端输出自动无色。被拒：`tabulate`——全角宽度要另装 `wcwidth` 才对，只有表格、没有树，不随终端宽度调整；继续手写对齐与缩进——每个渲染点各一份宽度逻辑，已经出过撑歪的事故；只给 `list-workers` 加框线——同一个 CLI 一处带框线、其它清单缩进文本，观感割裂；颜色一律不用——观感是这一层的目的，`rich` 的自适应把副作用压到了可接受。
- **渲染面单点**：`gherkai_runtime.textui`（`render_table` / `render_tree` / `TreeNode` / `status_text` / `styled` / `plain` / `Text` / `DIM`，颜色与宽度判定 `use_color` / `output_width`）。`cli` 与 `deploy` provider 两个前端包都依赖 `gherkai-runtime`，把呈现件放在两者共同的依赖层，避免 provider 反向依赖 `cli`（包级循环）或各复制一份；`rich` 因此成为 runtime 的依赖，`cli` 与 provider 不直接 import rich、只经 textui（包括 `Text`）。core 不涉及表格与树、不依赖 rich；颜色开关的判定放在 core 的 `gherkai_core.termcolor`（零依赖），worker 日志前缀在 core 内直接写 ANSI 序列、不经 textui：core 的 worker 日志前缀与 runtime 的 textui 要用同一份判定，而 core 不能依赖 runtime。样式与宽度规则固定在 textui：圆角框线（`box.ROUNDED`）；标准输出的编码写不出框线或树的引导线时，表格与树各自改用 ASCII 字符的框线与引导线（这类编码上框线字符本身会被写成转义，不换就对不齐；写得出的编码不变）；颜色、宽度与编码都按标准输出判断，写到标准错误的表同此；表格宽度在终端以实际列数为上限（内容比它宽时用满，放得下时按内容的宽度输出、不撑宽），非终端时不折行（管道、日志、CI 里每行保持一行，便于 grep）；**表格里标识列永不折断、也不截断**（run_id、scope_id、session、示例、模式、digest、revision、地址是逐字复制的对象），只有各渲染点显式声明的说明类列（`doctor` 的说明、`list-deterministic` 的说明与目标、`list-engines` 的拉起命令与安装指引、`list-runs` 的提示、`list-workers` 的支持的测试目标）在终端宽度不够时在格内折行；标识列在终端宽度里放不下时怎样输出，见上「表格里的标识列不折断、也不截断」一条。**人读输出里的时刻**（表格的格、说明的句子、本机守护进程日志里的句子）一律换算到本机时区、写成 `YYYY-MM-DD HH:MM:SS`，由 runtime 里的一个函数给出（`textui.local_time_text`），`cli` 与 `deploy` provider 共用；放时刻的表头标「（本地）」。记录里的值怎样读成带时区的时刻由读这种记录的一方定（运行态里不带时区的时刻按 UTC 读；推送时刻、退休标记不带时区的不算时刻），读不成时原样给出、不换算（换算到本机时区之后越出可表示的年份范围的同此）；没有记下时表格写 `-`。照记录回显的键值行（`status` 文本形态的 `ended_at=`）与 `--json` 的时刻字段保留 ISO 原值；`--json` 里的说明字段（如 `doctor` 各项的 `detail`）与文本形态是同一句，其中的时刻同样换算。代价：本机时间不带偏移，有夏令时的时区在回拨的那一小时里两个时刻的先后看不出，要分先后时看 `--json` 的 ISO 时刻。被拒：按 UTC 显示——跨机器逐字可比，但同一个产品里有的表用本机时间、有的用 UTC，每个读者都要自己换算；要跨时区核对用 `--json` 的 ISO 时刻或 digest。
- **`--json` 不变**：机读形态仍是原来的 JSON 文档（ADR 0041 决策三），表格与树只是文本视图。
- **测试只断言内容与归属，不断言排版，且与运行测试的终端无关**：树的构造与渲染分开（`run_tree` / `plan_tree` / `explain_tree` 返回 `TreeNode`），归属测试按节点断言「原因挂在所属 step 下」；文本测试只断言节点或单元格文本出现、不出现（表格里同一行的多个单元格可按同行匹配），不断言空格数、框线或引导线字符，要守住「没有多出别的内容」时比从实际输出解析出的整份单元格序列或节点序列，同样不比空格数、框线与引导线字符；涉及渲染的测试包用 autouse fixture 固定关色、表格不按终端取宽，`pytest -s` 在真实终端里也不假红；排版与颜色开关在 runtime 有独立单测（宽度对齐、标识列不折断也不截断、无 ANSI 序列、上色时去色后文字完整、标记不解析、树不折行、`NO_COLOR` 非空才生效、`FORCE_COLOR`）。

## 影响面

- `runtime/gherkai_runtime/textui.py` 新增；`runtime/pyproject.toml` 依赖加 `rich`。
- `cli/gherkai_cli/__main__.py` 的 `list-engines`、`list-deterministic`、`doctor`，`cli/gherkai_cli/render.py` 的 `render_text`（run 汇总）、`render_plan_text`、`render_explain_text`、`render_run_state`，`deploy_aws/gherkai_deploy_aws/workers.py` 的 `list_workers` 改用 textui；各自的首行说明与空清单提示保留。后加的 `list-runs`（[0041](./0041-agent-facing-cli-affordances.md) 决策七）的 run 清单同样经 textui 渲染。
- `core/gherkai_core/termcolor.py` 新增（颜色开关的统一判定，textui 与 worker 日志前缀共用）；`core/gherkai_core/adapters/subprocess_engine.py` 的 worker 日志前缀改为按 job 启动顺序取色、经 termcolor 判定是否上色。
- 用户指南：`doctor` 示例改为表格形态，配置页加 `NO_COLOR`；skill 的排障参考同步 `doctor` 读法；CHANGELOG 记为变化。

## 不做 / 延后

- 不给进度事件流改形态。
- 不引入基础 16 色之外的颜色、不引入背景色与加粗强调：跨终端主题的可读性只在基础色上有保证。
- 已知限制，接受：框线与引导线是东亚宽度歧义字符，把歧义字符设为双宽的终端（iTerm2 的对应选项、传统 conhost 配 CJK 代码页）会错位，所有带框线的终端界面同此；老式 Windows 控制台未开启虚拟终端序列时会显示原始转义码（本项目未针对 Windows 验证）。都只影响观感，`--json` 与 `NO_COLOR` 是退路。
