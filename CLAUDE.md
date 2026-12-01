# 项目约定

## 沟通

- 沟通、讨论一律用中文；思考过程也用中文。
- 在使用 `graphify` 工具时只用英文。

## 文档纪律

- **`docs/adr/` 是 ADR 的存放处**：ADR 记稳定决策（what/why/trade-off；理由须给出设计依据，不以省工少改代替）、按主题归位；比开工前的设计粒度更细的（代码纪律首条）以 code 与测试为准，ADR 只在未来的读者需要时记它的不变量与理由、与 code 同一笔提交，复述 code 的不写；施工进度（步骤/commit 节奏）属实现计划，放对话或 PR；任务跨会话时放 `docs/journey/`（见下 journey 条）。
- **改完 code 回头校准文档**：受影响的 ADR/CONTEXT/README 一并改，**别只落新决策、留旧描述漂移**（文档陈旧多半源于此）。
- **校准枚举型内容靠差集、不靠读**：目录树 / flag 表 / 模块清单 / 字段·事件类型列表 / 交叉引用 / 编号范围——每一项**必须**拿文档清单逐条对照真值集（`ls` / grep / argparse）；「读着没问题」是「绿≠对」的文档版：只覆盖已写出的、照不出遗漏项（遗漏项在读已列内容时是隐形的）。
- **读者比例决定优化方向**：ADR/CONTEXT 主要给 contributor 侧 AI agent 读（约 80%）→ 优化向信息密度、单一事实源、精确指针，冗余=噪声、敢压；README / user-guide / internals 主要给人读 → 保叙事、不激进压缩。据此定"压缩 vs 保留"——但**压缩不删决策理由、权衡、反模式**；**移除某功能/方案时同理——删其施工生平（曾如何实现/分几步），但留一条「被拒方案+为什么」护栏，防未来重复进坑。**
- **ADR Status 头：新增必带、取代旧 ADR 时双向改**——每个 ADR 开头带一行 `> **Status:** Accepted / Superseded-by NNNN / Partially-superseded-by NNNN / Draft / Historical`。头里只写状态值与取代范围，不写实装进度与实测结论。新增 ADR 必带；当某 ADR 取代/反转旧 ADR 时，**同步更新旧 ADR 的 Status 头**（反向链），别只在新 ADR 里单向记。Status 头形态与双向链由 `cli/tests/test_adr_hygiene.py` 机械差集（ADR 0046）。
- **未发行版本内部的重新设计，写回 ADR 时当作对原设计的修正**：原位改写进主题所属的各篇、不另立新篇，读来像一开始就这样设计；旧设计按上「读者比例」条留被拒方案；不写版本内部前后两版设计之间的升级与迁移。已部署后端的形态变更按 ADR 0037 决策 7「后端形态变更的迁移口径」。
- **`docs/journey/` 是任务推进的 staging 区，不是永久文档**：存当前工作的**过程**产物（进度/调查/探索/复盘）。**建不建，判据 = 过程信息有没有对话之外的读者**（对话上下文跨会话不可靠——截断/压缩/换 agent）：①下个会话/接手的 AI 要**恢复现场** → 进度总纲（做到哪、关键中间结论、下一步）、后续批次还要引用的调查记录；②人要**异步 review** → 待批报告（批毕即删）；没有这样的读者（单次会话内闭环）→ **不建**，过程留对话、别为小任务造文件。生命周期 = staging → 吸收进 ADR（决策）/ code（实现）/ commit（过程记录）→ 可删或归档；**任务收尾即审计点**（该吸收的吸收、吸收完即删；个人记忆新增的、与机器无关的教训同步入库：判据进本文、方法进 `docs/ai-eng/`、Claude Code 工具行为进 `.claude/README.md`、操作步骤进 CONTRIBUTING）。**不苛求永久文档的严谨，只求「准确反映当前状态 + 导航有用」**：状态变了就改、别留旧态漂移。文档内首行 `> 类型:` 头声明子类型（进度总纲/调查记录/…），**不设类型缩写**——精确类型学只有 ADR（结论、长期、要精确引用）才需要；类型头由 `test_adr_hygiene.py` 守。
- **悬空指针红线：指针只指稳定物；引用方向单向 Journey→ADR，绝不反向**（稳定物不依赖易变物）。长期文档（ADR/CONTEXT/README 等）与 repo 内 code 注释（注释随 code 长期存在，同属稳定物；一次性脚本不进 repo，见工作方式「`tools/` 是复用工具库」条）里的指针，只指文档自身的节/条、code 里稳定存在的符号、ADR（如「见上『会话血缘回传』条」）；**不指**只在当前对话/任务里成立的指代（「#1 修复」「本轮那个 bug」）、会被吸收后删除的 journey、裸 WP 编号（`WP-S`/`WP3-B`… 是指向 journey 时间线的坐标）、本机坐标（个人目录下的绝对路径、本地 clone 目录名，只在产出机器上成立；文件写 repo 相对路径，journey 也不例外）——对未来读者全是悬空引用，且伪装成精确、比模糊表述更坑；带任务上下文写文档时最易犯。**判据 = 文档寿命**：长期文档守此规，`docs/journey/`（暂时 staging 区，见上 journey 条）里**可用**任务/WP 编号——它是过程坐标、吸收进 ADR 时翻译成稳定表述；反向（journey 引 ADR）自然正确。能正则化的三种形态（链具体 journey 文件、裸 WP 编号、本机坐标）由护栏与 hook 拦（ADR 0046），会话内指代靠人判。
  - **「Journey 吸收进 ADR」= 证据内联进 ADR，不是留指针指回**：把结论**连同支撑证据/数据内联**进 ADR 使其自包含（证据是「为何这样设计」的上下文，既帮读 ADR 的 AI 也帮 review 的人，**值得让 ADR 长一点**）。需留血缘时用**自包含的事件描述**（如「据中断丢失实测预演」）替代 journey 链接，**血缘描述不能用 WP 编号**、要翻成对未来读者自明的表述。
  - **内联粒度判据 = 到「能支撑结论且可复核」为止**：留判据型数字（对比 / 阈值 / 比例 / 边界实测——删了结论就悬空），不留坐标型现场（run_id / revision 号 / 时刻 / 单次耗时 / 逐条命令——只在那一次执行里有意义），复现路径指 DEVELOPMENT / `tools/`。
  - **唯一例外、绑死 Status 头**：Draft ADR 施工中、证据尚未吸收完，可暂留 journey 引用作过程标记——但这是 **Draft→Accepted 前必清的债**（翻 Status 时即审计点：内联证据、去引用）；**Accepted/冻结的 ADR 必自包含**。
- **`docs/internals/` 是给想懂机理的人的横切解读层（派生视图）**：凡帮人理解系统如何工作的**解释性文档**都归此——机制横切解读、数据流叙事、阅读路径等；README 停在门面与上手、user guide 讲怎么用、ADR 按决策切片为 AI 检索优化，人要的成体系理解三者都给不出，此层补位。判据三条：**只讲 how、不复述 why**（决策理由/权衡/被拒方案留 ADR，internals 只给指针）；**权威在 ADR+code，新决策绝不先落 internals**（冲突以权威为准；每篇头部声明此定位、正文带权威指针）；**立文门槛 = user guide 给不到的深度 + 单个 ADR 直读给不出的理解视角**（典型 = 跨多个 ADR 才拼得出全貌的横切合成），不做逐 ADR 人话翻译。
- **文档文件名 = 英文小写连字符标题（kebab-case），全 `docs/` 通用；`docs/` 外的 markdown 随所在工具或包的惯例命名**：`docs/adr/` 与 `docs/journey/` 带四位编号前缀 `NNNN-`（两个目录各自独立编号、只增不复用），`docs/internals/`、`docs/user-guide/`、`docs/ai-eng/` 及其它文档不编号；文件名不用中文、不用空格/下划线/大写。**唯一例外 = 约定俗成的全大写索引/入口文件**（`README.md`、`CONTRIBUTING.md`、`CHANGELOG.md`、`CONTEXT.md`、`CLAUDE.md`（根目录的 `AGENTS.md` 是它的符号链接）、`docs/ai-eng/REFERENCES.md`、各包 `DEVELOPMENT.md`、`SKILL.md`（agent skill 规范规定名）），它们靠通行惯例被人一眼认出，保持原名。文件名是引用锚点、要在 URL/终端/grep 里稳定可打，中文标题放文档首行 `#` 即可。`docs/` 下的命名与编号不复用由 `test_adr_hygiene.py` 守。
- **文档按读者三分类归位，口吻随类别变（清单、判据、被拒方案见 ADR 0045）**：①contributor 侧 AI agent（ADR / `CONTEXT.md` / `CLAUDE.md` / `.claude/commands/` / `.claude/README.md` / `.claude/skills/` / `docs/ai-eng/` / `docs/journey/` / `skills/gherkai-evals/`）——高密度、精确指针；②技术文档（根 `CONTRIBUTING.md` + 各包 `DEVELOPMENT.md` + `.github/workflows/README.md` + 工具手册 `tools/<name>.md` 与 `tools/<name>/` 下的说明 + `docs/internals/`）——允许术语、不允许俏皮；③用户文档（`docs/user-guide/` 一个主题一篇 owner、根 `README.md` 门面、各包 `README.md` 入口页、根 `CHANGELOG.md`、Release 正文、agent skill、演示材料 `docs/presentations/`）——产品说明口吻、零内部指代（ADR 0039），除仓库首页与 user guide 外只用绝对 URL。**写或改任何人读文本（注释、docstring、技术文档、用户文档、用户可见字符串）前按 ADR 0045 决策六的形态清单自查**——口语动词、量词「档」、符号当谓语、自造二字复合词、「退 N」式缩写都不进人读层。护栏三层（测试兜底、hook 写完即查与提交闸门、CLAUDE.md 只留判据）见 ADR 0046，名单与操作在 CONTRIBUTING.md「护栏三层」段。
- **`CONTEXT.md` 是严格词表、改术语先改它（ADR 0045 决策八）**：词条 = 规范术语 + 一两句「是什么」+ `_Avoid_` 只列词，零实现细节、句末至多一个 ADR 指针；机制、理由、反模式留 ADR。改名顺序 = 词表（新名立条、旧名进 Avoid）→ 全仓传播（人读层全改，AI 侧只换作为术语名的短语）→ 退役词进 `cli/tests/_doc_rules.py` 的 RETIRED_TERMS（测试断言它与 Avoid 同源）。术语本身按三分类的书面标准，因为它会被引用进人读文档。词条形态由 `test_context_glossary.py` 守。
- **文档里的图统一 archify（ADR 0045 决策七）**：改图 = 改 `docs/diagrams/<name>.json` 图源，跑 `tools/build_diagrams.mjs` 重出 SVG，两者同 commit；怎么一次画对按 `docs/ai-eng/diagram-authoring.md`（skill `doc-diagram` 自动带入）。

## 代码纪律

- **写/改 code 前对照相关 ADR 的已定决策、契约、不变量，要新决策的先落进 ADR**——逐步叠加式开发最易偏离设计；先确认没违背相关 ADR 的红线（散见各 ADR，勿在此复述以免漂移）、该有的设计决策先进 ADR（"不实现"≠"不设计"），再动。**开工前设计定到什么粒度**：设计含做什么，也含怎样做。下限：改起来要出一个模块的（组件的分工与接口、对外契约、存下的数据与状态、新增的资源、要人拍板的取舍），开工前都定下。上限：一句话的对错要等自己的 code 写出来、执行之后才核得了的（模块内部的时序、分支条件、清单列得全不全、文案怎样拼），不在开工前写成条文，写它要守住的性质；细节在写 code 时定、由测试守。设计所依赖的外部行为不属后一类，开工前实测。ADR 与任务冲突或疑似过时：交人拍板，不默默顺从、也不默默改写。设计点随实装批次定：一批要用到的在这一批开工前落进 ADR，不为定完全部设计点推迟开工；写 code 时发现这个粒度之内有空缺或要改的，先补进 ADR（该交人的先交人）再继续。
- **绿 ≠ 对：识别结论的证据边界** 单测 /「跑绿」只覆盖 mock 之内的世界；凡结论依赖 mock 之外的**真实行为**——进程/信号、并发时序（greenlet/事件循环）、真实 IO 与网络超时、第三方 SDK 的落盘/退出时机——绿测试**不构成证据**，须真跑或对抗核查才算数。**判据**：问「这结论要成立，靠的是我写的逻辑，还是被 mock 掉的那部分真实行为？」——后者→升级验证（真跑 / 独立追问 / 对抗审查），别拿绿当已证。**别过度**：纯逻辑、mock 内的结论，绿即够，无差别真跑/开对抗只是浪费——这条的价值在**分流**，不在"一律怀疑"。（本项目亲历：假阳性测试、SIGKILL 挂死、安全点提前上传实际没生效、退出被慢上传拖住——全部单测绿、全部真跑/追问才暴露。）
- **产品面文案不带内部指代**：凡能到用户终端/日志的文字——`--help`、提示、警告、错误、worker/Lambda 日志——以及随发行包发到使用方项目的 markdown（agent skill，ADR 0043）——**不写** ADR 编号、决策号、内部机制名（不变量/定位链/被拒方案/重议闸门/实测项…）、内部函数名或「见模块头/接缝契约」；只说**发生了什么、为什么（产品语言一句）、怎么办**，contributor 要的设计指针留在紧邻注释/docstring。护栏 = `cli/tests/test_user_facing_messages.py`（code 字面量）与 `cli/tests/test_skill.py`（skill markdown）。决策与理由（含契约型异常的例外）见 ADR 0039；文档面同一原则，见文档纪律「文档按读者三分类归位」条。
- **接口诚实优先于改动规模：别为省测试改动扭曲生产接口** 「更干净的接口」与「最小改动规模（少动现有测试/调用点）」冲突时，选诚实的接口——测试为设计服务，不是设计迁就测试（与「绿≠对」同源工程观：绿/省事都不等于对）。
- **执行方式不改变判定**：同一种情形在前台与后台、本机与云端的状态、错误类型、说明相同（方式固有的差别不算）。出现差别按缺陷统一——记录多带一项事实、判断挪到共用层；统一不了交人拍板，此前不记为已知局限。

## 工作方式

- **`tools/` 是复用工具库，真跑/验证/诊断前先翻一眼、别重造**：做端到端真跑、跨真实边界验证、时序/数据诊断这类活前，先看 `tools/` 有没有现成的（AI 的默认倾向是从头搭脚本、易重复造轮子且可能搭错）——如真跑验证 worker，`tools/e2e_harness.py` 是打通真实边界的现成工具。**`tools/` 里的都是长期资产**——真正一次性的脚本/脚手架放系统临时目录（`/tmp`）、不入库（入了 `tools/` 即视为长期，注释守文档纪律「悬空指针红线」条）。
- **commit 按逻辑批次、push 由人做**：一个成块的功能 / 一轮修正收口、测试绿后再 commit（`git commit -F <文件>`，zsh 会展开 `-m` 里的反引号），不为每次小改动 commit；本仓库 public、push 对外可见，由操作者决定何时 push。提交前先 `PYTHONHASHSEED=0 graphify update .`（与 hook 同 seed，聚类才一致），`graphify-out/` 随同一提交入库，提交命令带 `GRAPHIFY_SKIP_HOOK=1`（post-commit hook 是忘记时的兜底，它后台重建的产物在下次提交并入）。检查须覆盖待提交版本，并保留检查命令的退出码。提交前的措辞与悬空指针闸门（`.claude/hooks/commit-gate.sh`）命中即阻断，先改再提（ADR 0046）。
- **并行子代理每个给窄而完整的范围**：点名要读的文件 + 一个具体问题，这样的子代理稳定在几分钟内收口；「审计整片区域再交叉核对全部 code」这类大范围提示会在无进展超时上反复卡死、拖垮整个并行阶段——大范围就切成单 ADR / 三四个文件的粒度。子代理与 Workflow 代理的推理强度继承会话级别，不显式调低；会话级别对任务偏低时，调用时显式指定合适强度。
- **设计定稿、ADR 新增或反转、待批项交人前、成批 code 落地后须完成独立复核、分歧裁决与闭合确认**：一个实装批有两道关口，设计敲定之后才实施，落地经另一家模型核过才算闭合，关口之内先本家打磨、再送另一家模型。另一家模型的只读同僚可用即默认启用；不可用或显式关闭时，用本家模型独立上下文复核加对抗驳回。报告或提交说明注明所用方式及关闭原因。以基准判闭合；触发熔断即停止逐条修补与送审、重看结构并通知 owner，要 owner 定的等答复。复核核的是设计与落地的 code，规格随后果定；设计关口核到开工前的设计粒度为止（代码纪律首条），以「照它实施不会被迫大返工」为过，默认一轮，比它更细的意见记成实施清单与测试用例、不挡开工，对抗式的深挖留给落地的 code；措辞、指针、Status 头一类交护栏与文档健康复盘，不为它们开复核轮，也不排在实装之前。细则见 `docs/ai-eng/peer-review.md`：写每一轮简报之前，本会话里还没有读过它的（上下文压缩之后算没读过）先读第三、四节；经 Codex 的复核轮用 `tools/codex_review.py` 送出，它在执行时检查简报里的固定标记（ADR 0046 决策 6）。
- **实现层面的取舍由 agent 定，这几类先交 owner 讨论确认**：棘手的、重要的、几条原则或目标相互拉扯的、有架构臭味或别的不良信号的、看着不合理的（例如并发与一致性的取法、改协议、改写 ADR 已定决策、接受已知风险、使用者或部署者看得见的变化、越修越大的设计）。先讲清情形、事实、选项与倾向，倾向注明经过了哪一档复核，留出讨论的机会再定；等答复期间做不依赖它的工作。拿不准算不算时按算处理。产品取舍照旧交人。
- **AWS 资源视为免费（限开发期）**：设计、调研、验证、测试等开发环节按「资源免费」处理——用对任务最有帮助的方式做，节省 AWS 费用不是决策变量、更不是不真跑的理由（与「绿≠对·别过度」不冲突：那条省的是 effort，费用不进「浪费」衡量）。免费≠空转：用完随手停 task/清资源。**交付物的运行成本不免费**：部署到目标环境后持续产生的 AWS 费用是设计约束，做架构/方案时须纳入权衡。判据=谁持续买单：开发期我们自己为把事做对付费，放开；运行期目标环境为交付物长期付，应省则省。
- **Claude Code 的工具行为要点随本文加载**（别的 agent 工具不适用）：见 @.claude/README.md

## graphify

This project has a knowledge graph at graphify-out/ with god nodes, community structure, and cross-file relationships.

Rules:

- For codebase questions, first run `graphify query "<question>"` when graphify-out/graph.json exists. Use `graphify path "<A>" "<B>"` for relationships and `graphify explain "<concept>"` for focused concepts. These return a scoped subgraph, usually much smaller than GRAPH_REPORT.md or raw grep output.
- If graphify-out/wiki/index.md exists, use it for broad navigation instead of raw source browsing.
- Read graphify-out/GRAPH_REPORT.md only for broad architecture review or when query/path/explain do not surface enough context.
- After modifying code, run `graphify update .` to keep the graph current (AST-only, no API cost).
