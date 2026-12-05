# syntax=docker/dockerfile:1
# Nova Act worker **基础镜像**（ADR 0037 决策 5「发布方 GHCR 基础镜像 + 使用方定制层」；0024 Fargate 执行；0033「2 镜像」）。
# 内容是同版本 worker 包（`gherkai-worker-novaact`）加 SDK 运行时与协议层，**零使用方内容**——使用方的确定性
# step 由定制层（`FROM <基础镜像>` + COPY steps/ + `GHERKAI_STEPS_DIR`）叠上去，模板与推送注册在 ADR 0038。
#
# **两态**（ADR 0037 决策 5）——同一份 Dockerfile，`--build-arg WORKER_SOURCE=` 选：
#   index（默认，推往 GHCR 的构建用此态）：按版本从 PyPI 装已发行的包。`--build-arg WORKER_VERSION=X.Y.Z`
#       （release.yml 传 tag 版本；依赖随包元数据解析，本文件不复写下限——单一真源在 pyproject）。build context 任意（本态不 COPY）。
#   local（CI 与发布链的镜像 gate、contributor 发行前验镜像都用此态）：装 build context 里的 wheel（容器内无 git 元数据、
#       `pip install .` 算不出版本，故先 `uv build` 再喂 wheel）。`--build-arg WORKER_WHEEL=<wheel 的原文件名>`，context 是放 wheel
#       的目录（会被整体 COPY 进 local stage）。在仓库根目录下执行（输出目录先清空：dev 版本号随提交变化，目录里留着别的版本的
#       wheel 时脚本拒绝构建，它要求恰有一个）：
#     rm -rf dist/image && uv build --package gherkai-worker-novaact --out-dir dist/image
#     bash .github/scripts/image_gate.sh novaact dist/image   # 只把匹配的 wheel 拷进临时 context；镜像 tag 为 gherkai-worker-novaact:gate
# 两态都另要两个镜像标注的取值作构建参数（见 final stage），没给即构建失败。CI 与发布链经镜像构建 action
# （.github/actions/build-worker-image），本机经 .github/scripts/image_gate.sh，两边都先只构建安装阶段、在里面执行能力自述算出取值，
# 再构建整份文件。
# **必须 `--platform linux/amd64`**：Fargate task-def 固定 X86_64（ARM64 是被拒方案，ADR 0038）；arm Mac 不加则 build 出
# arm64、Fargate 启动期 exec format error 挂死（ADR 0033）。
#
# Fargate 上运行 `python -m gherkai_worker_novaact`（包入口，ADR 0037 决策 3）：job 走 S3（JOB_S3_URI）、events 走 DDB
# （EVENTS_DDB_TABLE）、产物走 S3（ARTIFACT_S3_*）——全由 FargateEngine RunTask overrides 经 env 注入，worker 的 from_env 据此为各通道选择本机或云端实现。
ARG WORKER_SOURCE=index

FROM python:3.13-slim AS base
ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1
# /app 留给定制层放 steps/（基础镜像不预置 GHERKAI_STEPS_DIR、不猜路径，ADR 0037 决策 4/5）
WORKDIR /app
RUN pip install --upgrade pip
# **不装 chromium 二进制**：worker 连的是 AgentCore 云浏览器（BrowserClient 取 CDP 连接头，NovaAct connectOverCDP，浏览器运行在云端），
# playwright 只作 CDP 客户端库、不 launch 本地 chromium——故只需 playwright 库（nova-act 依赖拉入），
# 不需 `playwright install chromium` 的二进制 + 系统库（省几百 MB）。实际运行验证：connectOverCDP 连云浏览器不依赖本地二进制。

# **两个 stage 都对「自己的参数没给」保持容忍**（`if [ -n … ]`）：经典 builder（无 buildx 的机器，如某些 Linux 上
# 裸 `docker build`）**会把未选中的 stage 也执行一遍**，守卫写成硬失败会让未选中的阶段先失败（实际构建中遇到过）。
# 真正的把关在下面 final stage 的冒烟（不管走哪条 stage 都执行，漏 build-arg / 空产物在那里 fail-loud）。

# ---- index 态：已发行包（推往 GHCR 的构建 / 使用方自建同版本基础镜像）----
FROM base AS worker-index
ARG WORKER_VERSION
RUN if [ -n "${WORKER_VERSION}" ]; then pip install "gherkai-worker-novaact==${WORKER_VERSION}"; fi

# ---- local 态：context 里的 wheel（镜像 gate / 发行前验镜像）----
FROM base AS worker-local
ARG WORKER_WHEEL
# COPY 整个 context 再按名装：**COPY 不能条件化**，而经典 builder 也会执行本 stage——`COPY ${WORKER_WHEEL}` 在
# 参数为空时直接语法错。context 就是放产物的目录，拷进来很便宜。
# 装的是**原文件名**：pip 从 wheel 文件名解析发行名/版本/tag，改名（如 worker.whl）会被拒「Invalid wheel filename」（实际构建中遇到过）。
COPY . /tmp/pkg/
RUN if [ -n "${WORKER_WHEEL}" ]; then pip install "/tmp/pkg/${WORKER_WHEEL}"; fi; rm -rf /tmp/pkg

FROM worker-${WORKER_SOURCE} AS final
# 两个镜像标注的取值（ADR 0037 决策 5「两个镜像标注」条；键、取值与放哪些键见 ADR 0038「概念模型」节下「镜像标注」段）：
# 协议版本取自 core 的常量，能力是能力自述里构建时就确定的键，由 .github/scripts/worker_labels.py 算出、以构建参数传入。
ARG WORKER_PROTOCOL_VERSION
ARG WORKER_CAPABILITIES
# 两态共同的诚实校验 + 冒烟：worker 必须真装上、入口必须真能启动（`--capabilities` 自述不需要 AWS），传入的两个构建参数与自述一致：
# 协议版本参数对自述的 schema_version，能力参数（须是带 engine 与 targets 的 JSON 对象）的每个键对自述里的同名键，JSON 取值逐个
# 相等（对象不计键的次序）；自述里别的键不比。漏 build-arg（选了 index 却没给版本 / 选了 local 却没给 wheel / 没给两个标注的
# 取值，说明只点名没给的那几个）或取值与自述不一致都在此 fail-loud，不拖到推送或 Fargate 启动期。写成一行的 `python -c`：经典
# builder 不认 RUN 的 heredoc；一行里写不了 try 语句，两处解析经 exec 定义的函数执行。能力标注参数不是 JSON 时取 None、落到「应是 JSON
# 对象」那句；能力标注参数按标准 JSON 读：NaN、Infinity、-Infinity 经解析器的钩子同样算不是 JSON，与 midscene 的 JSON.parse 结论相同。
# worker 的能力自述按 UTF-8 严格解码、按标准 JSON 读，读出的值须写得回标准 JSON 的 UTF-8 文本（ADR 0037 决策 7「读的一方」的「标准 JSON」
# 条；与 .github/scripts/worker_labels.py 算标注时读它同一条规则）：NaN 一类字面量、非有限数、不成对的代理项与超出可读范围的整数都算
# 不是，这几种输入两个引擎给同一句说明、构建失败。命令行工具读能力自述照收不成对的代理项（只供显示的内容的读法，ADR 0036「4.」「回答的
# 读法」条），这里不收。超出双精度浮点数范围而不超过解释器整数位数上限的整数这里照原值读出，midscene 的构建核对按双精度读、算不是
# （见那份 Dockerfile）。
# 冒烟读的是构建参数，核不到镜像上实际写成的标注：不推送的构建（两处镜像 gate 与本机构建）在构建之后读回两个标注、与传入的逐字比对
# （.github/scripts/check_image_labels.sh），正式推送的一支不读回。
# 两条 ARG 排在这条 RUN 与 LABEL 之前：stage 里先引用、后声明的构建参数展开成空串。cli/tests/test_image_labels.py 离线执行这一步。
RUN python -c "import json, os, subprocess, sys; \
v = os.environ.get('WORKER_PROTOCOL_VERSION', ''); c = os.environ.get('WORKER_CAPABILITIES', ''); \
miss = [n for n, x in (('WORKER_PROTOCOL_VERSION', v), ('WORKER_CAPABILITIES', c)) if not x]; \
miss and sys.exit('没有给构建参数 ' + ' 与 '.join(miss) + '。两个镜像标注的取值都以构建参数传入：在仓库根目录下用 .github/scripts/image_gate.sh 构建；或先只构建安装阶段，用 .github/scripts/worker_labels.py 从这份镜像算出两个取值再传入，步骤见 .github/workflows/README.md'); \
exec('def nan(n):\n raise ValueError(n)\ndef std(b):\n try:\n  v = json.loads(b.decode(), parse_constant=nan)\n  json.dumps(v, ensure_ascii=False, allow_nan=False).encode()\n  return [v]\n except (ValueError, RecursionError):\n  return []\ntry: caps = json.loads(c, parse_constant=nan)\nexcept ValueError: caps = None'); \
r = std(subprocess.run([sys.executable, '-m', 'gherkai_worker_novaact', '--capabilities'], check=True, stdout=subprocess.PIPE).stdout); \
r or sys.exit('worker 的能力自述不是标准 JSON'); \
s = r[0]; \
isinstance(caps, dict) and 'engine' in caps and 'targets' in caps or sys.exit('构建参数 WORKER_CAPABILITIES 应是带 engine 与 targets 的 JSON 对象，收到的是 ' + c); \
same = lambda a, b: json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True); \
bad = ([] if v == str(s.get('schema_version')) else ['协议版本标注是 ' + v + '，自述的 schema_version 是 ' + json.dumps(s.get('schema_version'))]) \
 + [k + ' 在能力标注里是 ' + json.dumps(caps[k]) + '，' + ('自述里是 ' + json.dumps(s[k]) if k in s else '自述里没有这个键') for k in caps if k not in s or not same(caps[k], s[k])]; \
bad and sys.exit('镜像标注与 worker 的能力自述不一致：' + '；'.join(bad))"
# 镜像标注的键与 gherkai_runtime.names 的 IMAGE_LABEL_* 常量相同（cli/tests/test_image_labels.py 钉住）。定制镜像经 FROM 继承它们。
LABEL gherkai.worker-protocol-version="${WORKER_PROTOCOL_VERSION}" \
      gherkai.worker-capabilities="${WORKER_CAPABILITIES}"
# 三通道分离（ADR 0024）：事件走 DDB（EventSink DDB 态）、诊断走 stderr、SDK 噪声走 stdout——容器日志（awslogs）
# 抓 stdout/stderr 供调试，事件不依赖日志（走 DDB）。
# region 与凭证不写进镜像：AWS_REGION 经 RunTask overrides 注入、凭证走 task role（ADR 0033「task-def 不焊 region/凭证」节；决策 C 见 ADR 0016）。
# 入口是包的 `__main__`（**不加包装进程**：EVENTS_FD 经 pass_fds 继承，包装层会吞 fd3，ADR 0024/0037 决策 3）。
CMD ["python", "-m", "gherkai_worker_novaact"]
