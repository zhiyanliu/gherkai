# CI 与发布链（`.github/`）

> **定位**：本文件讲**怎么用、怎么一次性配好、怎么本地校验**。决策与理由的权威在
> [ADR 0037 决策 8「CI 发布链与占名」](../../docs/adr/0037-distribution-and-packaging.md)
> （版本真源见其决策 2b/7，worker 镜像两层分工见 [ADR 0038](../../docs/adr/0038-worker-image-delivery.md)）；
> 冲突时以 ADR + workflow 文件本身为准，别在这里新立决策。

## 三条工作流

| 文件 | 触发 | 作用 |
|---|---|---|
| `ci.yml` | push 任意分支 / 所有 PR / 手动 | ① `uv sync --locked` + 根 `pytest`（全 workspace 成员，含 deploy_aws 的 CDK synth 测试）；② midscene `npm ci && npm run build && npm test`，再 `npm pack` 出 tarball；③ `uv build --all-packages` smoke + 产物校验 + 发布 gate 演练（打本地临时 tag `v99.0.0`、不 push：先执行版本号与已发行数据版本文件的检查，再构建，版本必须逐字等于 tag）；④ 镜像 gate：用 ② 的 tarball 与 ③ 的 wheel 按 local 态构建两个基础镜像（不推送），每次都运行、不按路径过滤 |
| `release.yml` | push tag `v*` | gate（tag 形态 + 版本号大于已有的正式发行 tag、已发行的数据版本文件没有改动 + CHANGELOG.md 有本版节 + 根 README 的 skill 安装命令钉本版 tag + 产物校验：算出的版本与 tag 一致等，断言清单见 `.github/scripts/check_dist_metadata.py` 的文件头）→ 镜像 gate（用将要发布的 wheel 与 tarball 按 local 态构建两个基础镜像，不推送）→ ① PyPI → ② npm → ③ GHCR 基础镜像 → ④ GitHub Release（正文由 `.github/scripts/release_notes.py` 从 CHANGELOG.md 渲染） |
| `pages.yml` | push 改动 `docs/diagrams/**` 或 `pages.yml` 自身（只在默认分支部署）/ 手动 | 只把 `docs/diagrams/` 原样上传 GitHub Pages（`index.html` + 已入库的可交互 HTML + SVG，不做任何构建）；Pages 的 build type 已切为 workflow，不再从分支根目录做 Jekyll 构建（ADR 0045 决策七） |

发布是**一个动作**：`git tag vX.Y.Z && git push origin vX.Y.Z`。版本真源只有 git tag
（五个 pyproject 走动态版本、无手写版本号；`engines/midscene/package.json` 只留 `0.0.0-dev` 占位——npm 的必填字段，发布时由 `npm version <tag>` 覆写，别手改），CI 从 tag 派生五个 wheel 的版本、npm 包版本、
镜像 tag、Release 名。

### `release.yml` 的 job 图与重新运行语义

```
build（gate：tag 形态 → 版本号递增与已发行数据版本文件 → CHANGELOG 与 README；uv build --all-packages + 产物校验 + npm version <tag> → npm ci → build → npm pack；Python 产物与 tarball 各上传一个 artifact）
 └─▶ image-gate（matrix novaact/midscene：local 态构建 + 冒烟（含两个镜像标注与能力自述的核对），不推送）
      ├─▶ pypi   （needs: build + image-gate；download artifact → attest-action 生成 PEP 740 → uv publish，OIDC 免密）
      ├─▶ npm    （needs: build + image-gate；npm publish <build 定稿的 tarball>，trusted publishing、provenance 自动）
      │
      └─▶ images （needs: build + pypi + npm；matrix novaact/midscene，index 态：先构建安装阶段算出两个镜像标注的取值，再构建并推送 → GHCR）
           └─▶ release（GitHub Release：正文 = CHANGELOG.md 本版节 + 装法块，文档链接固定到 tag）
```

- **版本号递增与已发行数据版本文件的检查排在构建之前**（`.github/scripts/check_released_data_versions.py`；规则见 ADR 0037 决策 7
  「加号的纪律」护栏的「簿记」一项）：本 tag 的版本号必须大于仓库里其它每一个 `vX.Y.Z` tag；版本号排在本 tag 之前的最近一个
  `vX.Y.Z` tag 里 `core/tests/data_versions/` 下的文件，本 tag 所在的提交里必须都在、逐字节相同（新增文件不受限）。任一步不满足，
  build job 在构建之前失败，下游各 job 都不运行。它要看到全部 tag，依赖 build job 的 `fetch-depth: 0`；浅克隆时脚本以退出码 2 拒绝检查。
  `ci.yml` 的发布 gate 演练在打下本地 tag `v99.0.0` 之后执行同一项检查，第二步拿本提交对照版本号最大的已发行 tag。
  分支还没有合入最新一次发行时（起点早于那次发行），那次发行新增的文件本提交里没有，演练同样失败，说明里列出的是这些文件：
  先合入那次发行，不要把文件逐个 checkout 进来。
- **发版次序**：按版本号递增、一次只发一个版本，上一个 tag 的发布链结束之后再打下一个。打了而没有发出任何产物的 tag
  （gate 失败，要改提交或换版本号重发）先从远端与本地删去（`git push --delete origin vX.Y.Z && git tag -d vX.Y.Z`）再重发：
  留着它，同号打不上 tag，换版本号时它又成了下一次检查对照的「上一个发行」。
- **`image-gate` 排在不可逆发布之前**（ADR 0037 决策 8「发布前镜像 gate」）：PyPI 与 npm 的同一版本号都不能重发，
  而 `images` 排在两者之后，Dockerfile、冒烟或 worker 包内容的回归若到 `images` 才暴露，重新运行用的仍是同一份
  Dockerfile 与同一份已发行包，只能另发新版本。gate 装的是将要发布的同一份产物：novaact 用 build job 产出、`pypi` 将上传的 wheel，
  midscene 用 build job 打出、`npm` 将发布的 tarball（`npm` job 不重新构建）。任一引擎失败，`pypi` / `npm` 都不运行，
  PyPI、npm、GHCR 上都还没有这个版本。
- **`image-gate` 覆盖不到的**：Dockerfile 的 index 态安装分支、「等索引可见」、GHCR 推送，以及 `images` 里经
  build-push-action 把两个镜像标注的取值交给 buildx 的那一环（两边都把取值设成环境变量、`--build-arg` 只给名字；gate 由 docker
  直接从环境变量取值，不经过 build-push-action）；第三方传递依赖在
  gate 与 `images` 各解析一次，不保证结果相同。这几类失败仍在 `images` 才暴露。GHCR 包可见性不由任何 job 检查，
  见下文「一次性人工前置」第 4 步。
- **build job 里 npm 的版本改写与打包（`npm version` 到 `npm pack`）排在 `uv build` 与产物校验之后**：`npm version`
  改写 `package.json` 会让工作树变脏，排在前面则算出的 Python 版本带本地段，版本 gate 必然失败。
- **`images` 依赖 `pypi`/`npm` 且带「等索引可见」一步**：`images` 以 index 态按版本装已发行的 worker 包
  （ADR 0037 决策 5「两态」），而上传成功不等于立刻可装（索引过 CDN）。等待逻辑与完整理由在
  `.github/scripts/wait_for_index.sh` 的头注释里。
- **单独重新运行 `images` 是「PyPI 已发、镜像缺失」半发布态的修复动作**（ADR 0037 决策 8）：适用于索引传播、推送这类失败
  （Dockerfile、冒烟与包内容的回归已由 `image-gate` 挡在发布之前）；对同一 tag 幂等，
  且**重新运行旧版本不会动 `latest`**——`latest` 只在「本 tag 是全仓库版本序最大的**正式发行** tag」时才推。
  已有更新 tag 的旧版本只能这样单独重新运行：选 Re-run all jobs 会重新执行 build job，在版本号递增那一步被拒。
- **`pypi` 可重新运行**：`uv publish --check-url` 跳过已存在且逐字节相同的文件（内容不同则报错，不静默覆盖）。
- **`npm` 可重新运行**：publish 前先用 `npm view` 查询一次，已发行就跳过（npm 不允许重发同版本）；发布的始终是 build job 定稿的那个 tarball。
- **fork 不会误发**：`pypi` / `npm` 两个 job 带 `if: github.repository == 'zhiyanliu/gherkai'`。
- **只认正式发行 tag `vX.Y.Z`**：`v1.4.0rc1` 这类预发行在 gate 第一步就被拦——它是合法 PEP 440
  但不是合法 semver（npm 要 `1.4.0-rc.1`），而 ADR 0037 决策 2b 明确不做 PEP 440 到 semver 的转换件；
  放行就会出现「PyPI 发布成功、npm 在 `npm version` 一步失败」的半发布状态。演练 tag 因此**别 push 到本仓库**（见下「TestPyPI 演练」节）。

## 一次性人工前置（可一遍做完）

### 1. PyPI 占名（先于一切）

七个名字各实际上传一版 `0.0.0` 占位 sdist——**pending publisher 不占名**（他人先注册即失效，ADR 0037 决策 8）。

现状（2026-09-08 核对 `https://pypi.org/pypi/<name>/json`）：**七名全部已占**（owner `Zhi Yan Liu`）——
`gherkai` / `gherkai-runtime` / `gherkai-core` / `gherkai-worker-novaact` / `gherkai-deploy-aws`（实际发行的包：占名时各上传一版 `0.0.0`，此后按 tag 发正式版本）、`gherkai-cli` / `gherkai-worker-midscene`（防混淆占位，索引上只有那一版 `0.0.0`、永不发真内容）。

npm 侧已占（maintainer `liuzhiyan`）：`@gherkai/worker-midscene`（占名的 `0.0.0` 之后按 tag 发正式版本）与非 scoped 的 `gherkai@0.0.0`（防混淆占位）。

### 2. PyPI trusted publisher × 5（只有实际发行的五个包需要）

对 `gherkai` / `gherkai-runtime` / `gherkai-core` / `gherkai-worker-novaact` / `gherkai-deploy-aws`
逐个进 *Manage project → Publishing*（项目还不存在时用 *Your account → Publishing* 建 pending publisher，
但见上：pending 不占名，占名必须实际上传），填：

- Owner：`zhiyanliu`
- Repository name：`gherkai`
- Workflow name：`release.yml`
- Environment name：**留空**——`release.yml` 的 `pypi` job 没声明 `environment:`，这栏填了值就与 job 的声明不一致、
  publish 被拒。（想加人工审批门就先给 job 加 `environment: pypi`、再在这里填同名，两边必须一致。）

两个防混淆占位名（`gherkai-cli` / `gherkai-worker-midscene`）**不配** publisher：它们永不由 CI 发布。

### 3. npm trusted publisher（免 token，无 secret）

在 npmjs.com 进 **`@gherkai/worker-midscene`**（release.yml 发的就是它；非 scoped 的 `gherkai` 是防混淆占位、CI 永不发）
的 *Settings → Trusted Publisher* 添加 GitHub Actions publisher：

- Organization or user：`zhiyanliu`；Repository：`gherkai`；Workflow filename：`release.yml`（只填文件名）；
  Environment name：**留空**（job 没声明 environment）。
- Permissions：勾 **npm publish**（`npm stage publish` 恒允许；release.yml 是直接 `npm publish`，不走 staging）。
- Publishing access：「Require two-factor authentication or a granular access token with bypass 2fa enabled」与
  「Require two-factor authentication and disallow tokens」都**不影响** trusted publishing（OIDC 不是 token）；
  npm 建议后者更严——只有你本人还需要用 token 发这个包时才保留前者。
- 运行时要求（release.yml 已满足）：`id-token: write`、GitHub 托管 runner、npm CLI ≥ 11.5.1（Node 22 自带 10.x，
  job 里多一步 `npm i -g npm@^11.5.1`）、Node ≥ 22.14。provenance 自动生成，不必 `--provenance`。
- 仍需：仓库**公开**、`package.json` 的 `repository.url` 与实际仓库一致（已满足）。

### 4. GHCR：首次推送后核对两个 package 是否为 public

推 GHCR 用 `GITHUB_TOKEN`，**不需要任何 secret**。GitHub 文档说首次发布的 package 默认 private，**实测（v1.4.0 首发）
两个 package 随公开仓库直接就是 public、可匿名 `docker manifest inspect`**——首个 release 完成后核对一次
（`docker manifest inspect ghcr.io/zhiyanliu/gherkai-worker-novaact:<版本>` 匿名能读即可）；若为 private 才需进
*Packages → 该 package → Package settings → Change visibility → Public*。基础镜像必须可匿名 pull——`gherkai deploy`
的「同步基础镜像」一步拉取的正是这些基础镜像（ADR 0038）。

### 5. 仓库本身必须是 public

npm provenance 的验证要求源仓库公开（ADR 0037 背景里的托管决定已是 public）。

## TestPyPI 演练（推正式 tag 之前排一次）

`uv publish` 认 `[[tool.uv.index]]` 里的 `publish-url`。**临时**加到根 `pyproject.toml`（演练完删掉，
别长期留在库里——它不是产品配置）：

```toml
[[tool.uv.index]]
name = "testpypi"
url = "https://test.pypi.org/simple/"
publish-url = "https://test.pypi.org/legacy/"
explicit = true
```

然后：

```bash
uv build --all-packages --out-dir dist
uv run --no-project python .github/scripts/check_dist_metadata.py --dist dist --expect-version 1.4.0
uv publish --index testpypi          # 本地执行要 TestPyPI token（UV_PUBLISH_TOKEN）；CI 里配 TestPyPI 的 trusted publisher
```

注意三条：

- **`uv publish --index <name>` 要求 checkout 里有 `pyproject.toml`**（它得读 `[[tool.uv.index]]`）——
  这就是 `release.yml` 的 `pypi` job 明明只上传产物、却仍带一步 checkout 的原因。
- **TestPyPI 是独立账号体系**，占名与 trusted publisher 都要在 test.pypi.org 上另配一遍。
- **本地构建出的版本是非纯净的**（形如 `1.3.0.post16.dev0+<sha>`：ADR 0037 决策 2b 显式打开 `dirty`、`metadata` 留默认，
  非 tag commit 与脏树的构建都带 `+` 本地段），**PyPI 与 TestPyPI 都拒收带 `+` 本地段的版本**——确需演练上传时，
  须在一个干净的 tag commit 上构建。演练用的 tag **只打本地、不 push**（推送 `v*` tag 会触发
  `release.yml`，通过 gate 后即向正式 PyPI 发布；即便被 gate 的形态检查拦下，也是一次没必要的失败构建）。
  不打 tag 时用 `uv publish --dry-run` 走完除上传外的全部流程。

## 本地静态校验（不推 tag 也能查大部分）

```bash
# 1) YAML 能解析 + GitHub Actions 语义（表达式/上下文/needs 图/matrix 引用/常见 action 输入名）
#    actionlint 是一次性外部工具，别入库（见 CLAUDE.md「工作方式」：一次性脚本不进 tools/）
actionlint .github/workflows/*.yml

# 2) 产物校验脚本本身（发布链的 gate 与 CI smoke 共用同一份）
uv build --all-packages --out-dir dist
uv run --no-project python .github/scripts/check_dist_metadata.py --dist dist

# 3) 等索引脚本（用任意已发行的包版本验证；退出码为 0 表示索引上已可见）
WAIT_ATTEMPTS=1 bash .github/scripts/wait_for_index.sh pypi packaging 24.2
WAIT_ATTEMPTS=1 bash .github/scripts/wait_for_index.sh npm @midscene/web 1.9.8

# 4) 版本号与已发行数据版本文件的检查（与 ci.yml 的演练相同：先取回远端的全部 tag，在 HEAD 上打本地 tag，查完删掉；
#    查的是已提交的内容，不含工作区里未提交的改动；整条命令的退出码就是检查的退出码：0 可以发行、1 不能发行、2 无法检查）
git fetch --tags origin
git tag v99.0.0 && (uv run --no-project python .github/scripts/check_released_data_versions.py --tag v99.0.0; rc=$?; git tag -d v99.0.0; exit $rc)
```

**只有向本仓库推送正式 tag 才能验证的**：trusted publishing 的 OIDC 交换、attestation 真的落到 PyPI 上、
npm provenance（以 tarball 发布时是否照常附带）、GHCR 推送与包可见性、以及「等索引可见」在真实传播窗口下的表现。

## 两态基础镜像 Dockerfile 的本地态 build（不发行也能验镜像）

`release.yml` 的 `images` job 用 index 态（按 tag 版本装已发行包）；两个工作流的 `image-gate` 用 local 态，装的是同一次构建出的 wheel 与 tarball，
构建逻辑共用 `.github/scripts/image_gate.sh <novaact|midscene> <产物目录>`（只把目录里匹配的那一个产物拷进临时 build context），本地复现 gate 用同一条命令。在发行前验证镜像内容，同样用这条命令以 local 态装入本地构建的产物（要 docker 与 uv）——产物的构建命令
见各 `engines/*/Dockerfile` 头注释（`uv build --package gherkai-worker-novaact` 出 wheel、`npm pack` 出 tarball）。

基础镜像带两个镜像标注（worker 协议版本与能力；键与取值见 [ADR 0038](../../docs/adr/0038-worker-image-delivery.md)「概念模型」节下「镜像标注」段），取值以构建参数
`WORKER_PROTOCOL_VERSION` 与 `WORKER_CAPABILITIES` 传入；没给、与镜像里 worker 的能力自述不一致、或能力自述不是标准 JSON 时，final stage 的
冒烟让构建失败，所以只给 `WORKER_SOURCE` 等参数直接 `docker build` 整份 Dockerfile 会失败。`image_gate.sh` 与 `images` job 都分两遍构建：先只构建安装阶段
（`--target worker-local` / `worker-index`），由 `.github/scripts/worker_labels.py` 在这份镜像里执行能力自述、算出两个取值（协议版本取自
检出的 core 的常量），再带着它们构建整份 Dockerfile，第二遍复用第一遍的层缓存。两个取值都设成环境变量、`--build-arg` 只给名字：能力标注的
取值是 JSON，含逗号与引号，不内联进 build-push-action 要逐条解析的 build-args 输入。`image_gate.sh` 在第二遍之后读回镜像上的两个标注，
与传入的取值逐字比对，不同即以非零退出：冒烟比的是构建参数，标注实际写成什么只有读镜像才知道。

`image_gate.sh` 构建出的镜像打本地 tag `gherkai-worker-<引擎>:gate`。读两个标注：
`docker image inspect --format '{{json .Config.Labels}}' gherkai-worker-novaact:gate`（containerd 镜像存储下本机平台不是 amd64 时，
如 arm Mac，顶层视图是空的，加 `--platform linux/amd64`）。冒烟（不需要 AWS）：`docker run --rm --platform linux/amd64 <镜像> python -m gherkai_worker_novaact --capabilities` /
`… <镜像> gherkai-worker-midscene --capabilities`（要给完整命令：上游 `node:22-slim` 镜像的 entrypoint 会把以 `-` 开头的首参当 node 选项）。
index 态在已发行版本的 tag 上验证（协议版本标注取自检出的 core，与装进去的 worker 的不同时冒烟失败；占位版本 `0.0.0` 是空包，不含 worker），
在仓库根目录下按 `images` job 的两遍构建执行：

```bash
v=<已发行的 X.Y.Z>; e=novaact   # 或 midscene
docker build --platform linux/amd64 -f engines/$e/Dockerfile --target worker-index \
  --build-arg WORKER_VERSION=$v -t gherkai-worker-$e:install engines/$e
while IFS= read -r kv; do export "$kv"; done \
  < <(uv run --no-project python .github/scripts/worker_labels.py $e gherkai-worker-$e:install)
docker build --platform linux/amd64 -f engines/$e/Dockerfile --build-arg WORKER_VERSION=$v \
  --build-arg WORKER_PROTOCOL_VERSION --build-arg WORKER_CAPABILITIES -t gherkai-worker-$e:index engines/$e
```

## 维护

- **工具链版本**在 `ci.yml` 与 `release.yml` 的 `env:` 里（`UV_VERSION` / `PYTHON_VERSION` / `NODE_VERSION`），
  两边保持同值——发布路径与 CI 路径分叉了，CI 绿就不再代表发布链能运行。
  `UV_VERSION` 还有个下限：`uv publish` 上传 PEP 740 attestation 需 ≥ 0.9.12。
- **action 一律锁定到精确 tag**（`astral-sh/setup-uv@v10.0.1` 这种），不用浮动大版本：
  `setup-uv` 从 v8 起就没再发浮动 `v8`/`v9`/`v10` tag，浮动写法在它身上直接解析失败；
  其余 action 有浮动 tag 也照样锁定，升级是有意动作。
- **`.github/scripts/` 是长期资产**（与 `tools/` 同性质）：改它守 CLAUDE.md 的代码/文档纪律，
  注释引 ADR 与稳定符号。
