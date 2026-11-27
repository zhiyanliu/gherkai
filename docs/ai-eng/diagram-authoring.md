# 文档图作者化方法（archify）— 任务说明

> 给要在本仓库新增或修改 `docs/diagrams/` 下的图的 AI agent：本文是**可复用的任务指令**。形态与门槛的决策在 [ADR 0045](../adr/0045-documentation-layering-and-placement.md) 决策七，这里只记「怎么一次画对」：本项目的图长什么样、布局清单、archify 里达成它们的技法、交付前的自检。规则提炼自人工评审意见，每条技法都在仓库现有图源上验证过。入口 skill：`.claude/skills/doc-diagram/SKILL.md`。

## 一、流程（每张图）

1. **先定要不要画**：结构 / 顺序 / 状态 / 分支用文字确实费劲，且能指出它替代或压缩了哪段文字；一张表能说清的不画。
2. **选类型**（archify 五类）：组件与边界 → `architecture`；步骤 / 分支 / 循环 / 闸门 → `workflow`（schema_version 2）；数据从哪流到哪、谁消费 → `dataflow`；调用链与时序 → `sequence`；状态与终态 → `lifecycle`。拿不准跑 `node ~/.agents/skills/archify/bin/archify.mjs guide "<一句话场景>" --lang zh --json`。
3. **作者化 JSON**：读 archify `SKILL.md` 的 Native diagram authoring 节与 Type router 表，只读匹配类型的 `schemas/<type>.schema.json`、`schemas/common.schema.json` 与一个 `examples/*.<type>.json`；写 `docs/diagrams/<页面短名>-<主题>.json`；`meta.locale: "zh-CN"`、`meta.quality_profile: "showcase"`、`meta.output: "<name>.html"`（archify 3.x 起必填，取值须是可移植的相对 `.html` 路径，本仓库统一写图名本身；缺它 `deliver` 在校验阶段即停、不产 HTML）。本仓库图源按 archify 3.2.0 作者化与校验，升级 archify 后先对全部图源执行一遍第 4 步的校验再改图——校验规则随版本变严（3.x 新增 `meta.output` 必填，布局校验也更严：图例换行、sequence 的 note 折行压到下一条消息、歧义走廊、标签间距都会报 error），以免改图时才发现整条链路不可用。
4. **校验**：`node ~/.agents/skills/archify/bin/archify.mjs validate <type> docs/diagrams/<name>.json --quality showcase --json`，循环到 0 error 0 warning（9 项 artifact 检查全过）。
5. **构建与目视**：`node tools/build_diagrams.mjs --png docs/diagrams/<name>.json`（deliver 出 HTML → 导出 SVG 与 PNG，SVG 末尾带图源指纹）。用 Read 打开 PNG，按第三节清单逐项过。**迭代时不要用 `--no-deliver`**：它复用旧 HTML，看不到 JSON 改动。看完**删掉 PNG**。
6. **嵌入**：markdown 图片语法引用 `../diagrams/<name>.svg`，alt 写一句话说明（根 README 用 `./docs/diagrams/` 路径），图下一行图注交代图外事实与和别图的分工；只有发布到 Pages 的图在图注末尾加交互版链接。被图替代的散文删掉或压成一句，结论句与指针保留（user-guide / README 的读者含 AI agent，它读不了图）。
7. **交付**：JSON 与 SVG 同 commit；已发布的图连 HTML 一起 `git add`；跑 `cli/tests/test_user_docs.py`（成对、指纹、禁词、无 mermaid、已发布 HTML 与 index 一致）。

## 二、本项目的图长什么样（内容规则）

- 主节点 ≤ 12，一条主路径，短标签（≤ 14 字），边标签只写语义（动作 / 方向 / 同步异步 / 跨界机制），细节进 cards / notes、不加节点。
- 图上**只画结构与指向**：默认值、键名、个数、函数名、模型名、region、ADR 编号、内部机制名（宿主 / 推进器 / 组合根 / 不变量…）一律不入图——会漂的字面量留正文或表；图源受 `test_user_docs.py` 的禁词扫描。
- 标识符保留英文（run / submit / local / cloud / Lambda / Fargate / S3 / DynamoDB / SSM / ECR），说明性文字中文。
- 一张图一个主命题；与别的图的分工写进图注，不重画别图已画的链。
- cards 不进导出的 SVG（只在交互 HTML 与 JSON 里可见）：靠 SVG 传达的事实不能只写在 card 里。

## 三、布局清单（PNG 自检项，也是评审验收项）

逐项过，任一项不满足就回去改 JSON：

1. **链式关系排一行**：A → B → C → D 这类归约 / 流水线放同一 row，不折行。
2. **能直的边不折**：相邻且对齐的两个节点之间用两点直线；同一节点出多条边用同一出口侧、同一折法（或都不折）；进入节点的最后一段与该侧垂直。
3. **判定 / 分支图**：分支线竖直向下直指目标，不向左右折；全图分支线起点统一（都从判定框底边中点出，不从主路线上分叉）。
4. **不重叠、不交叉、不拧劲**：两条边不得共线重叠（尤其同一节点的多条出线共用一段干线）；同源同目标的两条边各自平直、不互绕不交叉；不同边的走廊分开。
5. **标签不压东西**：边标签不压节点、不压另一条边、不压时序图的生命线与激活条、不跨容器 / lane 的虚线边框；时序图消息文字过长时把括号部分放进该消息的 `note`（archify 不支持标签折行）。
6. **实体位置服从走线**：右侧 / 边缘的实体框位置以「虚线不无谓折弯」为先，其次才是对齐美观。
7. **画布贴内容**：viewBox 收到内容边界，右侧 / 下方不留没有线框的空白；单行图用 `yOffset` 把节点行在容器里居中。
8. **对齐**：同类节点同 row / 同 col；跨栏节点不做零散 `yOffset` 造成错位（只为躲开校验的最小段长时才用，并记在返回值里）。

## 四、技法（archify 里怎么达成）

顺序：**先动节点，再动路由，最后动标签**。每次只改一处、重渲染看效果。

- **让边变直**：把两端节点放到同一 row / col（`col` / `row` / `yOffset`），自动路由就是两点直线。相邻已对齐仍绕行时，显式 `route: "straight"`；若校验报 label-route-clearance，是因为两点路由的标签默认落在起点上方、掉进源节点框内——配 `labelDx` / `labelDy` 把标签挪到线旁即可。斜线（两端不对齐的 `straight`）在 showcase 下是硬失败（orthogonal-arrows）。
- **钉一段竖直下落 / 单拐 L 形**：`via: [[x, y]]` 单点钉在目标列中心线上；配 `fromSide` / `toSide` 指定出入侧（`toSide: "left"` 要求最后一段自左向右水平入）。几何上不共线的两点至少一个拐点，做不到零拐。
- **同一节点多条出线 / 同一侧两个端口**：显式 `via` / `channelX` / `channelY` / `labelAt` 或非 auto 的 `route` 会**关掉自动端口分散**（带 via 的边退回侧中点），两条边会从同一端口出发、首段共线重叠；`fromSide` / `toSide` 不会关。解法：给两条边不同的出口侧（如一条 `fromSide: "top"`、一条 `"bottom"`，上下镜像单折）；两条边共用节点的同一侧时（一进一出也算），两条都写成「只钉侧」的自动边，路由器会把端口错开 14 单位、各走各的竖线；或把其中一条留给自动路由。标签用 `labelSegment` / `labelDx` 收拾，不要为摆标签加 via。
- **走廊选 channel 不选绝对 via**：`channelY` / `channelX` 只钉一维，布局重解时会响亮报 explicit-pin-conflict；绝对 `[x, y]` via 会随节点坐标漂而悄悄失效。lane 里可用的走廊通常只有标题带（框顶 30 单位）。
- **标签位置**：`labelDy` 沿垂直方向、`labelDx` 沿水平方向偏移，`labelSegment` 选落在哪一段，`labelAt` 绝对钉（最后手段）。短线上的 `labelDy` 可行区间很窄（实测 72 单位的线约 46～62），逐个值渲染比对。
- **时序图（sequence）**：标签是单个矩形、不折行；牌子中心恒在两端参与者列心的中点，跨偶数列距的消息牌子必压中间那一列——文字控制在约 23 个字宽以内，括号说明放 `note`；参与者顺序决定穿越次数，按叙事从左到右排；加宽画布会撞 desktop-readability 门（宽度上限约 930）。
- **数据流（dataflow）**：相邻 stage 容器间隙只有约 47 单位，横向流标签超过约 40 单位必压两侧虚线——标签要短；`meta.viewBox` 高度下限 360；单行时用统一 `yOffset` 居中。
- **校验器的盲区**：dataflow、sequence 与 workflow v1 里，共享端点的两条边之间的交叉与共线重叠**不报**（`properCrossings` 照样 0；workflow v2 在 3.2 已检查共享端点，含显式控制的路由），标签压容器边框只要过了 clearance 也不报——所以「跑绿」不等于形态达标，布局意见只能靠折点数值 + PNG 局部放大判定。取精确折点不必起 Chrome：workflow 与 architecture 用 `validate … --layout-json`（3.2 的 `--layout-json` 只支持这两种）；dataflow 用 `node ~/.agents/skills/archify/bin/archify.mjs render dataflow <json> /tmp/x.html --quality standard` 后 grep `data-composition-points`。局部放大用 `sips -c <h> <w> --cropOffset <y> <x> <png> --out <crop.png>` 再 Read。
- **端口模型（dataflow / architecture）**：同一侧的自动边按固定 14 单位分散，带 via / channel 的显式边一律锚在该侧中点——一侧同时有两条自动边和一条显式边，显式那条必夹在正中（±7 单位），箭头三角互压。因此每个节点每一侧最多放两条边，第三条换侧（顶 / 底）；同源同目标的两条边要各走不同入口侧（一条左侧、一条顶边），做成嵌套直角，而不是并排且形状一致——同一对节点的两条自动边会共用同一条走廊、竖段完全共线。
- **改一条边的副作用**：把某条边改成 `straight` 或改侧后，自动路由会重算其它边，可能把别的边绕进已放置的标签而使 `straight` 被否（route-preset-conflict）——用 `toSide` / `fromSide` 把受影响的边钉回原侧。
- **画布贴内容**：dataflow 横向几何固定（列距 215、容器宽 168），右侧留白由 `meta.viewBox[0]` 决定，最小宽度 = 图例单行宽度 + 80（图例换行会撞 legend/vertical-overflow）；收窄会改变长宽比，只对发布到 Pages 的交互版有 viewport-overflow 影响，静态 SVG 无碍。workflow v2 通常省略 `meta.viewBox`，由编译器按内容量出，需要时可显式给。
- **图上文字同守口吻**：节点与图例里的字读者直接看到，隐喻（「烙进」）、口头语一律不用，护栏 `test_user_docs.py` 对图源扫禁词、口头语表、退役旧名、符号当谓语与「退 N」式缩写，写入时的措辞 hook 与它同源（`cli/tests/_doc_rules.py`）。
- **相对的两个节点之间走直线（workflow v2）**：`straight` 要求两节点之间的净空 ≥ max(28, 标签遮罩宽 + 8)——标签是横在两点之间的，`labelDx` / `labelDy` 挪不掉这条判定；净空不够时缩短标签文字（如「派发一个 job」→「派发 job」）或拉开两节点（`yOffset` 会与别的边的显式 via 起 explicit-pin-conflict，先看哪条边钉了绝对坐标）。`validate --layout-json` 在早期或不完整的失败时只给 diagnostics；完整布局在后期的布局、画布或文字检查被拒时也带几何（`ok: false`）。
- **回传边（workflow v2）**：优先用预设 `route: "return-left"`；把目标节点对齐到同一列后预设会因端口被占而失效，此时改为 `fromSide` / `toSide` + `channelX` 钉一条走廊（走廊离任何节点边缘 ≥ 28 单位，否则报 route-preset-conflict）并用 `labelSegment` / `labelDx` 把标签放到竖段旁；`layout/constraint` 的 message 里带具体的 labelDy / labelAt 建议值，直接照抄。**别把回传边留给全自动路由**：它会为躲开走廊绕整张画布的外沿。
- **改标签文字也会动布局（workflow v2）**：列间距是全图统一值、取自最宽的跨列边标签——缩短那条标签会让列距变窄，连带把别的直线边压到 28 单位下限而报错；改字时保持跨列边标签的宽度不变（等宽替换），或改后重新校验全图。lane 标题带是障碍：从最左列节点底边竖直下落会撞下一 lane 的标题文字（explicit-pin-conflict：lane/phase/group label clearance），自动路由的「先右再下」正是为此绕行。
- **增减 lane 或节点之后，带显式偏移的边标签要重新调**：`labelDy` / `labelDx` 的可行取值由标签周围的节点框、lane 的边框与标题带的位置决定，结构一改这些位置都变，原先调好的偏移不再成立：标签压住节点时校验会报，贴上或跨过 lane 的边框时校验不报（上「校验器的盲区」）。所以结构改动之后把每个带显式偏移的标签当作没有调过，重新校验并导出 PNG 逐个看；取值时标签框的两侧都要看，离上方 lane 的边框与下方 lane 的虚线框各留间距。实测两例：去掉一条 lane 之后，两条边原来的 `labelDy: 100` 把标签压在节点上，改为 28 才落在空白处；从判定框底边竖直下落的分支线上，28 压上方 lane 的边框、56 贴下方 lane 的虚线框、62 两侧都空。
- **校验常见告警与含义**：`short-interior-segment`（< 16 单位的中间段，多由端口错位造成，调 row / yOffset 对齐）；`label-route-clearance`（标签离线 < 4 单位）；`composition/ambiguous-corridor`（无关边共线重叠 ≥ 8 单位，showcase 下报 error）；`routesOverSuggestedBends`（拐点 > 2）；`desktop-readability`（画布太宽导致最小文字投影 < 6px）。

## 五、返回与记录

- 返回值写清：改了哪些几何键、达成 / 部分 / 未达成、校验摘要、做不到的项「试了什么、校验报什么」——**不用违反校验或改语义的产物交付**。
- 把新学到的、可复用的约束补回本文第四节（连同验证它的图名），别留在对话里。
