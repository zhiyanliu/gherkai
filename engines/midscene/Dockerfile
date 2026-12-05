# syntax=docker/dockerfile:1
# Midscene worker **基础镜像**（ADR 0037 决策 5「发布方 GHCR 基础镜像 + 使用方定制层」；0024 Fargate 执行；0033「2 镜像」）。
# 内容是同版本 worker 包（`@gherkai/worker-midscene`）加 SDK 运行时与协议层，**零使用方内容**——使用方的确定性
# step 由定制层（`FROM <基础镜像>` + COPY steps/ + `GHERKAI_STEPS_DIR`）叠上去，模板与推送注册在 ADR 0038。
#
# **两态**（ADR 0037 决策 5）——同一份 Dockerfile，`--build-arg WORKER_SOURCE=` 选：
#   index（默认，推往 GHCR 的构建用此态）：按版本从 npm 装已发行的包（`npm install -g`，运行时依赖全在 dependencies——
#       ADR 0037 决策 3）。`--build-arg WORKER_VERSION=X.Y.Z`（release.yml 传 tag 版本）。build context 任意（本态不 COPY）。
#   local（CI 与发布链的镜像 gate、contributor 发行前验镜像都用此态）：装 build context 里 `npm pack` 出的 tarball。
#       `--build-arg WORKER_TARBALL=<tarball 文件名>`，context 是放 tarball 的目录（会被整体 COPY 进 local stage）。在仓库根目录下执行：
#     (cd engines/midscene && npm ci && npm run build && npm pack --pack-destination ../../dist)
#     bash .github/scripts/image_gate.sh midscene dist   # 只把匹配的 tarball 拷进临时 context；镜像 tag 为 gherkai-worker-midscene:gate
# 两态都另要两个镜像标注的取值作构建参数（见 final stage），没给即构建失败。CI 与发布链经镜像构建 action
# （.github/actions/build-worker-image），本机经 .github/scripts/image_gate.sh，两边都先只构建安装阶段、在里面执行能力自述算出取值，
# 再构建整份文件。
# **必须 `--platform linux/amd64`**：Fargate task-def 固定 X86_64（ARM64 是被拒方案，ADR 0038）；arm Mac 不加则 build 出
# arm64、Fargate 启动期 exec format error 挂死（ADR 0033）。
#
# 容器入口与 npm bin 同一个：`gherkai-worker-midscene`（→ `dist/bin.mjs`，ADR 0037 决策 3）——bin 是带 shebang 的
# 符号链接、内核直接 exec node，**本进程即 worker**、不套包装进程（EVENTS_FD 经 fd 继承，中间多一层就把 fd3 吞了，
# ADR 0024 三通道）。job 走 S3、events 走 DDB、产物走 S3——全由 FargateEngine RunTask overrides 经 env 注入，worker 的 fromEnv 据此为各通道选择本机或云端实现。
ARG WORKER_SOURCE=index

FROM node:22-slim AS base
# /app 留给定制层放 steps/（基础镜像不预置 GHERKAI_STEPS_DIR、不猜路径，ADR 0037 决策 4/5）
WORKDIR /app
# **不装 chromium 二进制**：worker 连的是 AgentCore 云浏览器（chromium.connectOverCDP(wsUrl)，浏览器运行在云端），
# playwright 只作 CDP 客户端库、不 launch 本地 chromium——不需 `playwright install chromium` 的二进制 + 系统库。

# **两个 stage 都对「自己的参数没给」保持容忍**（`if [ -n … ]`）：经典 builder（无 buildx 的机器上裸 `docker build`）
# **会把未选中的 stage 也执行一遍**，守卫写成硬失败会让未选中的阶段先失败（实际构建中遇到过）。
# 真正的把关在下面 final stage 的冒烟（不管走哪条 stage 都执行）。

# ---- index 态：已发行包（推往 GHCR 的构建 / 使用方自建同版本基础镜像）----
FROM base AS worker-index
ARG WORKER_VERSION
RUN if [ -n "${WORKER_VERSION}" ]; then npm install -g "@gherkai/worker-midscene@${WORKER_VERSION}" \
 && npm cache clean --force; fi

# ---- local 态：context 里的 tarball（镜像 gate / 发行前验镜像）----
FROM base AS worker-local
ARG WORKER_TARBALL
# COPY 整个 context 再按名装：**COPY 不能条件化**，而经典 builder 也会执行本 stage——参数为空时 `COPY ${…}` 直接语法错。
COPY . /tmp/pkg/
RUN if [ -n "${WORKER_TARBALL}" ]; then npm install -g "/tmp/pkg/${WORKER_TARBALL}" && npm cache clean --force; fi \
 && rm -rf /tmp/pkg

FROM worker-${WORKER_SOURCE} AS final
# 两个镜像标注的取值（ADR 0037 决策 5「两个镜像标注」条；键、取值与放哪些键见 ADR 0038「概念模型」节下「镜像标注」段）：
# 协议版本取自 core 的常量，能力是能力自述里构建时就确定的键，由 .github/scripts/worker_labels.py 算出、以构建参数传入。
ARG WORKER_PROTOCOL_VERSION
ARG WORKER_CAPABILITIES
# 两态共同的诚实校验 + 冒烟：worker 必须真装上、bin 必须真能启动（`--capabilities` 自述不需要 AWS），传入的两个构建参数与自述一致：
# 协议版本参数对自述的 schema_version，能力参数（须是带 engine 与 targets 的 JSON 对象）的每个键对自述里的同名键，JSON 取值逐个
# 相等（对象不计键的次序）；自述里别的键不比。漏 build-arg（选了 index 却没给版本 / 选了 local 却没给 tarball / 没给两个标注的
# 取值，说明只点名没给的那几个）或取值与自述不一致都在此 fail-loud，不拖到推送或 Fargate 启动期。写成一行的 `node -e`：经典
# builder 不认 RUN 的 heredoc；能力标注参数不是 JSON 时取 undefined、落到「应是 JSON 对象」那句。worker 的能力自述按 UTF-8 严格解码（不去掉
# BOM）、按标准 JSON 读，读出的值须写得回标准 JSON 的 UTF-8 文本（ADR 0037 决策 7「读的一方」的「标准 JSON」条；与 novaact 的构建核对、
# .github/scripts/worker_labels.py 算标注时同一条规则）：NaN 一类字面量、非有限数（超出双精度浮点数范围的数字读成无穷）、字符串与键里
# 不成对的代理项都算不是，这几种输入两个引擎给同一句说明、构建失败。命令行工具读能力自述照收不成对的代理项（只供显示的内容的读法，
# ADR 0036「4.」「回答的读法」条），这里不收。只有一处与那两处不同：数字按双精度读，超出双精度浮点数范围的整数在这里同样读成无穷、算不是，
# novaact 的构建核对与 worker_labels.py 对不超过解释器整数位数上限的整数照原值读出。
# 冒烟读的是构建参数，核不到镜像上实际写成的标注：不推送的构建（两处镜像 gate 与本机构建）在构建之后读回两个标注、与传入的逐字比对
# （.github/scripts/check_image_labels.sh），正式推送的一支不读回。
# 两条 ARG 排在这条 RUN 与 LABEL 之前：stage 里先引用、后声明的构建参数展开成空串。cli/tests/test_image_labels.py 离线执行这一步。
RUN node --input-type=module -e "import { execFileSync } from 'node:child_process'; \
const v = process.env.WORKER_PROTOCOL_VERSION ?? '', c = process.env.WORKER_CAPABILITIES ?? ''; \
const fail = (msg) => { console.error(msg); process.exit(1); }; \
const miss = [['WORKER_PROTOCOL_VERSION', v], ['WORKER_CAPABILITIES', c]].filter(([, x]) => !x).map(([n]) => n); \
if (miss.length) fail('没有给构建参数 ' + miss.join(' 与 ') + '。两个镜像标注的取值都以构建参数传入：在仓库根目录下用 .github/scripts/image_gate.sh 构建；或先只构建安装阶段，用 .github/scripts/worker_labels.py 从这份镜像算出两个取值再传入，步骤见 .github/workflows/README.md'); \
const out = execFileSync('gherkai-worker-midscene', ['--capabilities']); \
const ok = (x) => typeof x === 'number' ? Number.isFinite(x) : typeof x === 'string' ? x.isWellFormed() : x === null || typeof x !== 'object' || Object.entries(x).every(([k, y]) => k.isWellFormed() && ok(y)); \
const r = (() => { try { const v = JSON.parse(new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(out)); return ok(v) ? [v] : []; } catch { return []; } })(); \
if (!r.length) fail('worker 的能力自述不是标准 JSON'); \
const s = r[0]; \
const caps = (() => { try { return JSON.parse(c); } catch { return undefined; } })(); \
if (caps === null || typeof caps !== 'object' || Array.isArray(caps) || !('engine' in caps) || !('targets' in caps)) fail('构建参数 WORKER_CAPABILITIES 应是带 engine 与 targets 的 JSON 对象，收到的是 ' + c); \
const canon = (x) => Array.isArray(x) ? '[' + x.map(canon).join(',') + ']' : x !== null && typeof x === 'object' ? '{' + Object.keys(x).sort().map((k) => JSON.stringify(k) + ':' + canon(x[k])).join(',') + '}' : JSON.stringify(x); \
const bad = (v === String(s.schema_version) ? [] : ['协议版本标注是 ' + v + '，自述的 schema_version 是 ' + JSON.stringify(s.schema_version)]) \
 .concat(Object.keys(caps).filter((k) => !(k in s) || canon(caps[k]) !== canon(s[k])).map((k) => k + ' 在能力标注里是 ' + JSON.stringify(caps[k]) + '，' + (k in s ? '自述里是 ' + JSON.stringify(s[k]) : '自述里没有这个键'))); \
if (bad.length) fail('镜像标注与 worker 的能力自述不一致：' + bad.join('；'));"
# 设备依赖的冒烟：`--capabilities` 按设计不加载设备模块（ADR 0052 决策 3「设备模块动态加载」），照不出 WebdriverIO、
# Device Farm SDK 或 `@aws-sdk/s3-request-presigner` 没装进镜像——那要等到云端第一个设备 job 动态 import 时才失败。这里只
# import 设备接缝模块（连带解析它的全部静态依赖），不调用任何导出、不建会话，零 AWS 调用。接缝模块静态 import 设备部件的
# 缺省装配，三项设备依赖都在这条静态闭包里（presigner 经 src/device/app.mts 进入；src/device/surface.test.mts 守这一点），
# 闭包断了这条冒烟就会在缺依赖时照样通过。
RUN node --input-type=module -e "await import('$(npm root -g)/@gherkai/worker-midscene/dist/device/surface.mjs')"
# 镜像标注的键与 gherkai_runtime.names 的 IMAGE_LABEL_* 常量相同（cli/tests/test_image_labels.py 钉住）。定制镜像经 FROM 继承它们。
LABEL gherkai.worker-protocol-version="${WORKER_PROTOCOL_VERSION}" \
      gherkai.worker-capabilities="${WORKER_CAPABILITIES}"
# region 不写进镜像：AWS_REGION 经 RunTask overrides 注入（agentcore-sigv4 的 getRegion 读它、全可配，ADR 0033/0016 决策 C）；
# 凭证走 task role（fromNodeProviderChain 解析 AWS_CONTAINER_CREDENTIALS_RELATIVE_URI）。
CMD ["gherkai-worker-midscene"]
