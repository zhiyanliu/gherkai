# gherkai-runtime

gherkai 的运行时装配层：拉起两个 AI 引擎的 worker、解析云端资源名、组装并推进一次 run，执行调度交给核心库 https://pypi.org/project/gherkai-core/ 。它是 gherkai 命令行与 AWS 部署包依赖的库，**一般不直接安装**——要运行测试请装命令行包 `gherkai`。要做另一个前端（Web 界面、自建调度服务、把执行嵌进现有平台）时才直接用它。

## 安装

```bash
uv add gherkai-runtime            # 或 pip install gherkai-runtime；需 Python ≥ 3.13
uv add 'gherkai-runtime[aws]'     # 用到云端后端（DynamoDB / S3 / Fargate）时需要
uv add 'gherkai-runtime[tunnel]'  # 用到 tunnel 模块的隧道（ngrok 的 Python SDK）时需要
```

## 最小用法

```python
from pathlib import Path
from gherkai_runtime import compose

features = [compose.load_feature(Path("features/checkout.feature"))]
run_id = compose.new_run_id()                                       # 这次 run 的 id
engines = compose.build_engines(run_id=run_id, region="us-east-1")  # 本机 worker 子进程
resolver = compose.make_resolver(engines)
# 接着把 features 分组成 job，用同一个 run_id 构造 RunMeta，连同 resolver 交给 gherkai_core.schedule.schedule(...) 执行
```

`build_engines` 必须给 `run_id`，并且要与交给 `schedule` 的 `RunMeta.run_id` 是同一个值：worker 用它给云端浏览器会话与远程访问会话命名，没有它，worker 在建立会话之前就会退出。

分组到执行的完整用法见核心库的页面：https://pypi.org/project/gherkai-core/ 。

主要模块：

| 模块 | 提供什么 |
|---|---|
| `gherkai_runtime.compose` | 读 `.feature`、生成 run 身份、拉起本机或 Fargate 引擎 worker、选结果落点、解析云端资源名、查引擎能力 |
| `gherkai_runtime.names` | 云端资源名、SSM 参数路径、worker 镜像 tag 的唯一命名实现 |
| `gherkai_runtime.detached` / `tunnel` | 提交后在本机后台把一个 run 推到完成；把本机可达的被测应用暴露给云端浏览器 |
| `gherkai_runtime.settle` | 判断一个停住的本机 run 能不能记为已结束（执行它的进程已不在，或已过允许运行的时间之后再过 5 分钟），能则把它记为已结束并生成报告 |
| `gherkai_runtime.textui` | 人读输出的表格、树与状态颜色：表格按终端宽度排版，输出到非终端或设置了 `NO_COLOR` 时不带颜色 |

引擎名是 `novaact` 与 `midscene`。运行时会启动 worker 子进程、读取环境变量、访问 AWS 服务，请在配好 AWS 凭证与 region 的环境里使用。云端资源需先由部署方执行 `gherkai deploy` 建好；调用方的数据版本须与已部署的后端记下的相同，规则见：https://github.com/zhiyanliu/gherkai/blob/HEAD/docs/user-guide/cloud-backend.md#版本与升级 。

## 文档

- 三种组合（执行方式 × 执行后端，云端后端只有后台运行）、结果与退出码：https://github.com/zhiyanliu/gherkai/blob/HEAD/docs/user-guide/running-and-results.md
- 环境变量与选项总表：https://github.com/zhiyanliu/gherkai/blob/HEAD/docs/user-guide/configuration.md
- 云端后端怎么部署：https://github.com/zhiyanliu/gherkai/blob/HEAD/docs/user-guide/cloud-backend.md
- 每版变更：https://github.com/zhiyanliu/gherkai/blob/HEAD/CHANGELOG.md

项目主页与问题反馈：https://github.com/zhiyanliu/gherkai#readme
