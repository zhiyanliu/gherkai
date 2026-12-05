"""`gherkai deploy` / `gherkai destroy` 的命令行前端：provider 发现 + 命令面 flag，**不含任何 IaC 知识**（ADR 0037 决策 6）。

本模块是「命令 provider 中立」那条决策在 code 里的落点：**前端只做三件事**——按 entry point group 发现已装的
provider 包、把 provider 的 flag 接到自己的 subparser 上、把动作分派给 provider。
**前端绝不 import `aws_cdk` / 不碰 CDK 的 boto3 用法**：那些只住在 provider 包（`gherkai-deploy-aws`，经 CLI 的
`[deploy-aws]` extra 隔离——只有部署方装它，只提交 run 的人不必背 CDK + Node）。前端对 provider 的全部认识就是
下面 `Provider` 契约那几个方法名。

**为何有 provider 这层间接**：非 AWS 后端出现时新增一个 `gherkai-deploy-<provider>` 包即可，命令面不动
（ADR 0037「重议闸门」）；当下只有 aws 一个 provider，故单 provider 时**无需** `--provider`。
"""
from __future__ import annotations

import argparse
from importlib.metadata import EntryPoint, entry_points

# provider 发现面（ADR 0037 决策 6）：provider 包在自己的 `[project.entry-points."gherkai.deploy"]` 下登记
# `<名> = "<模块>:<Provider 类>"`；名（如 `aws`）即 `--provider` 的取值，**列名不需要加载 provider**
# （entry point 名住在包元数据里）——零个/多个的诊断因此不会被 provider 自身的 import 代价或故障牵连。
PROVIDER_GROUP = "gherkai.deploy"

# ============================================================================
# Provider 契约（前端对 provider 的全部要求；provider 侧的实现与 IaC 细节见 gherkai-deploy-aws）
# ----------------------------------------------------------------------------
#   name                        provider 自述名（诊断/日志用）。**前端的选择键是 entry point 名、不是它**——
#                               选择要在「未加载」时就能做（见上 PROVIDER_GROUP）。
#   add_arguments(parser)       往 deploy/destroy 两个 subparser 各贴一次自己的 flag。AWS provider 贴的是
#                               stack+app 那四个 context 配置项映射成的三 flag（`--prefix` / `--vpc` /
#                               `--stop-timeout`），外加它自己的 AWS 概念 flag（`--region` / `--profile` 等）。
#   deploy(args) -> int         默认动作：真部署/更新。
#   destroy(args) -> int        拆栈（RETAIN 语义见 ADR 0033）。
#   diff(args) -> int           `--diff`：只呈变更集、不改账户。
#   synth_only(args) -> int     `--synth-only DIR`：只导模板到 `args.synth_only`、不连账户改动。
#   bootstrap(args) -> int      `--bootstrap`：透传 provider 的账户初始化（cdk bootstrap）。
#   doctor(args) -> list[dict]  **可选**：`gherkai doctor` 的 provider 段，每项 {name, ok, detail} + 可选 required（缺省 False）
#                               与可选 skipped（缺省 False，这一项没有执行检查时给 True；同时报 ok=False 的按失败输出）；
#                               只读、不返退出码（ADR 0041 决策四）。缺席则入口在 doctor 结果中给出一项「provider 未提供自检」，记未查。
# 全部收**已解析的 argparse.Namespace**、返回**进程退出码**：provider 自己声明的 flag 自己读，前端声明的命令面
# flag（`--require-approval` / `--allow-vpc-change` / `--allow-data-version-change`）也在同一个 Namespace 上，provider 按需取。
# 前端交给 provider 的每个 Namespace（含 `gherkai doctor` 调自检时交出的那一份）都带 `args.provider`：选中这个 provider 的 entry
# point 名，即 `--provider` 接受的取值；只装了一个、命令里没有给 `--provider` 时由前端填上（`doctor` 没有这个选项，同样由前端填上）。
# provider 在说明里给出的 `gherkai deploy` 命令带 `--provider <这个名字>`，不取自述的 `name`：`name` 不保证与登记的 entry point
# 名相同（ADR 0037 决策 6 的 provider 契约，ADR 0041 决策六「照抄的部署命令」一条）。
# 前端**不代 provider 做**：VPC 取值的 SSM 三态比对、数据版本检查、版本戳写入、Node 前置检查、cdk 调用——全在 provider 内
# （它们要连 AWS / 起 node，是被 `[deploy-aws]` extra 隔离的那半边）。
#
# **子动词接缝**（`gherkai deploy push-worker` / `list-workers` 那族 worker 镜像命令，ADR 0038）：provider 在
# `add_arguments(deploy_parser)` 里自己 `add_subparsers()`，并给每个子动词 `set_defaults(_deploy_verb=<可调用>)`；
# 前端的分派**先看 `_deploy_verb`**，有就交给它、没有才走 `--diff/--synth-only/--bootstrap/deploy` 那四路。
# **组合规则**：子动词与三个「不真部署」flag 同给 → 前端以退出码 2 结束（`readonly_flag_conflict`）——子动词会真写账户（推镜像/
# 注册 task-def），若让它静默盖过部署方点名要的只读预览，正是那三个 flag 要防的事（ADR 0037 决策 6 的 reviewer 靶点）。
# 因此那族命令的实现全在 provider 那半边、前端没有对应代码（它们要读 SSM/ECR/task-def、碰容器引擎）。
# 子动词 subparser 不可设 `required=True`——否则裸 `gherkai deploy`（默认动作是真部署）会被 argparse 拒。
# ============================================================================


def provider_entry_points() -> list[EntryPoint]:
    """已装的 provider entry point（按名排序、**不加载**）——零个/一个/多个的分叉全据此判。"""
    return sorted(entry_points(group=PROVIDER_GROUP), key=lambda ep: ep.name)


def resolve_provider(name: str | None, *, accepts_provider_option: bool) -> tuple[object | None, str | None, str | None]:
    """按 `--provider` 值（或唯一性）选出 provider 并加载 → `(provider, 选中的 entry point 名, None)`；失败 → `(None, None, 人读的一句)`。

    三分叉（ADR 0037 决策 6）：**零个** → 提示装 `gherkai[deploy-aws]`；**一个** → 直接用、无需 `--provider`；
    **多个** → 必须 `--provider <名>`，否则列出名字让人选（前端不替部署方猜「哪个云」）。部署命令上的失败情形由调用点以退出码 2 结束。
    选中的名字是这个 provider 的 entry point 名（只装了一个、没有给 `--provider` 时即那一个的名字），调用点把它放进交给 provider 的
    Namespace（`args.provider`，见上 Provider 契约）。

    加载即 `ep.load()`：拿到**类**则实例化（entry point 惯例指向 `Provider` 类），拿到现成对象/单例则原样用。
    加载失败（provider 包半装 / 版本不匹配 / 它自己的 import 链抛异常）不直接输出 traceback——翻成点名 entry point
    的一句诊断（部署方视角这是「装了但不可用」，与「没装」是两回事，措辞必须分开）。
    `accepts_provider_option` 是发出这一句的命令接不接受 `--provider`（`deploy` / `destroy` 接受，`doctor` 不接受），决定两句各给什么出路
    （ADR 0039：只给这条命令上做得了的），两种写法的其余部分是同一句：加载失败那一句，接受时给重装与用 `--provider` 换一个两条，不接受时
    只给重装；装了多个而未指名那一句，接受时请人用 `--provider` 指名，不接受时只说部署时怎样指名。
    """
    eps = provider_entry_points()
    if not eps:
        return None, None, (
            "没有可用的部署 provider：装 `gherkai[deploy-aws]`（AWS 后端；带 Python CDK，另需 Node ≥22 在 PATH）。"
            "只有部署方需要装它——只提交 run 的人不必。"
        )
    names = ", ".join(ep.name for ep in eps)
    if name is None:
        if len(eps) > 1:
            how = "：用 --provider <名> 指定其一。" if accepts_provider_option else "；部署时用部署命令的 --provider <名> 指定其一。"
            return None, None, f"装了多个部署 provider（{names}）{how}"
        ep = eps[0]
    else:
        match = [ep for ep in eps if ep.name == name]
        if not match:
            return None, None, f"未知 provider {name!r}（已装：{names}）。"
        ep = match[0]
    try:
        loaded = ep.load()
        obj = loaded() if isinstance(loaded, type) else loaded  # 实例化也算「加载」：__init__ 抛异常同属装了但不可用
    except Exception as e:  # 半装 / 版本不匹配 / provider 自己的 import 链或 __init__ 抛异常
        fixes = "重装 `gherkai[deploy-aws]`" + (" 或 --provider 换一个" if accepts_provider_option else "")
        return None, None, (
            f"部署 provider {ep.name!r} 加载失败（entry point {ep.value}）：{type(e).__name__}: {e}"
            f"——装了但不可用（版本不匹配？半装？），{fixes}。"
        )
    return obj, ep.name, None


def readonly_flag_conflict(args) -> str | None:
    """provider 子动词（`_deploy_verb`，worker 镜像族、会真写账户）与 `--diff/--synth-only/--bootstrap` 同给 →
    一句产品语言的诊断（调用点以退出码 2 结束）；否则 None。三 flag 是「先看清再改账户」的只读/准备靶点（ADR 0037 决策 6），
    子动词的分派优先级若把它们静默吞掉，部署方要的预览会变成真推镜像——见模块头「组合规则」。"""
    if getattr(args, "_deploy_verb", None) is None:
        return None
    given = [flag for flag, on in (("--diff", getattr(args, "diff", False)),
                                   ("--synth-only", getattr(args, "synth_only", None) is not None),
                                   ("--bootstrap", getattr(args, "bootstrap", False))) if on]
    if not given:
        return None
    # 只指代、不拼命令：三个 flag 的单独用法各不相同（`--synth-only` 还要带输出目录、`--bootstrap` 不产出变更集），
    # 把其中一个套进 `gherkai deploy <flag>` 模板会给出照抄即失败或答非所问的指令。
    return (f"{' / '.join(given)} 是只读/准备动作，不能与 worker 镜像子命令同用（子命令会真推镜像、改账户）："
            "去掉它再运行子命令；要先做这个只读/准备动作，就不带子命令单独执行它。")


def add_parsers(sub, *, provider: object | None = None, provider_name: str | None = None, provider_error: str | None = None,
                cli_version: str | None = None) -> None:
    """把 `deploy` / `destroy` 两个子命令贴到主 parser 上；`provider` 已解析则让它贴自己的 flag。

    解析结果经 `set_defaults` 落到两个 subparser 上（`_provider_obj` / `_provider_name`，`_provider_name` 是
    选中它的 entry point 名），分派侧直接取——provider 只加载一次，不在「贴 flag」与「执行动作」之间解析两遍。

    `provider=None`（未解析或解析失败）时只有前端自己的命令面 flag——保住 `gherkai --help` / `gherkai deploy --help`
    **恒可用**（帮助不该因为没装 provider 而失败），真动作时再由调用点报 `provider_error` 并以退出码 2 结束。

    **`conflict_handler="resolve"`**：命令面 flag 由前端声明、provider 的选项由 provider 声明，两侧同名时以
    provider 为准而非抛 `ArgumentError`——同名即同义（选项的真源在 provider 那半边），让 `--help` 因重名崩掉
    是最没价值的失败方式。**这不是假想情形**：AWS provider 就重声明了 `--allow-vpc-change` /
    `--allow-data-version-change` / `--require-approval`（带上自己的 choices 与措辞），resolve 让它的声明生效、前端的那份自然让位。
    不同义的重名属集成 bug，会在分派读不到自己的 dest 时暴露（前端只读自己那三个动作 flag）。
    """
    # provider 缺席时把原因写进 epilog：不然「帮助里没有 --prefix/--vpc」看着像 flag 面残缺，
    # 而真相是 provider 没解析出来（没装 / 装坏了）——降级的帮助必须自解释。
    epilog = (f"注意：provider 的选项（如 --prefix / --vpc / --stop-timeout）未列在上面——{provider_error}"
              if provider is None and provider_error else None)
    dp = sub.add_parser(
        "deploy", conflict_handler="resolve", epilog=epilog,
        help="[部署方] 部署/更新云端后端",
        description="部署/更新云端后端（表/桶/cluster/task-def/Lambda 链/VPC 等）。"
                    "IaC 由 provider 包供给（装 `gherkai[deploy-aws]`；需 Node ≥22 在 PATH）。"
                    "默认动作是真部署；下面三个 flag 各自换成一个只读/准备动作。",
    )
    _add_provider_flag(dp)
    # 三个互斥的「不真部署」动作（ADR 0037 决策 6 的命令面）：给 reviewer/谨慎的人留靶点——
    # 部署方审阅变更集之前，工具不改其生产账号。
    act = dp.add_mutually_exclusive_group()
    act.add_argument(
        "--diff", action="store_true",
        help="只呈变更集、不部署（先看清这次会改什么，尤其网络/IAM；数据版本与后端记下的不同时，一并列出两边的值）",
    )
    act.add_argument(
        "--synth-only", default=None, metavar="DIR",
        help="只把 IaC 合成的模板导出到 DIR、不连账户改动（交给自己的审批 / 发布流水线去 apply）",
    )
    act.add_argument(
        "--bootstrap", action="store_true",
        help="只做 provider 的账户初始化（在 AWS 上即 cdk bootstrap，每账户 + region 一次）；未初始化就 deploy 会报错指回本 flag",
    )
    dp.add_argument(
        "--require-approval", default=None, metavar="MODE",
        help="权限/IAM 变更的审批级别，原样透传给 provider（AWS provider 上的取值是 cdk 的 never / any-change / broadening）；"
             "不给则用 provider 自己的默认",
    )
    dp.add_argument(
        "--allow-vpc-change", action="store_true",
        help="放行 VPC 取值变更：本次的取值与后端记录的上次生效取值不一致、或 stack 已存在但后端还没有取值记录时，"
             "deploy 以退出码 2 结束，提示先用 `--diff` 核对变更集；核对变更集后可带本选项放行一次。"
             "更改 VPC 取值可能触发网络与安全组的替换",
    )
    dp.add_argument(
        "--allow-data-version-change", action="store_true",
        help="放行数据版本变更：本次部署的数据版本与后端记下的不同，而后端里读到未结束的 run、或无法确认有几个时，"
             "deploy 以退出码 2 结束、不改动账户；带本选项放行这一种情形。另有本选项不起作用的情形，见装上部署 provider 之后这一项的帮助",
    )

    # 说明按原样分行输出（RawDescriptionHelpFormatter）：默认的自动折行会在连字符处断开，把里面的删除命令拆成
    # `us-` 与 `west-2` 两行，照抄即失败。手工分行按 80 列终端排。
    dsp = sub.add_parser(
        "destroy", conflict_handler="resolve", epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        help="[部署方] 拆掉云端后端（数据类资源保留、不随之删）",
        description="拆掉云端后端 stack。数据类资源（runs 表 / 事件表 / 产物桶 / ECR 仓库）\n"
                    "按 IaC 的 RETAIN 标记保留、不随 stack 删除；版本戳等 stack 自己的参数随删。\n"
                    "部署时建立的 Device Farm 项目不归 stack 管理，连同其中的远程访问会话记录\n"
                    "与录像一起保留，不再需要时手动删除。项目 ARN 记在 stack 的 SSM 参数里、\n"
                    "随 stack 删除，拆除后先列出项目查到 ARN（项目名为部署前缀加 devices）：\n"
                    "  aws devicefarm list-projects --region us-west-2 \\\n"
                    "    --query 'projects[].[name,arn]' --output text\n"
                    "  aws devicefarm delete-project --region us-west-2 --arn <项目 ARN>",
    )
    _add_provider_flag(dsp)

    # provider 的选项两个子命令都要（destroy 也得知道拆哪个 prefix、且 provider 合成时要同一套 context）。
    # **贴两次是有意的**：argparse 的父子 parser 不共享 action 实例，且 provider 才知道自己有哪些选项。
    if provider is not None:
        provider.add_arguments(dp)
        provider.add_arguments(dsp)
    for p in (dp, dsp):
        # `version` 是 **CLI 自己的**发行版本，交给 provider 写进后端的版本戳（ADR 0037 决策 6「版本戳」），只作事实；
        # 未装成包时为 None（不给 `--version` 显示用的占位串），provider 按取不到写 unknown。发行态下五个包经 `==` pin
        # 恒同版本，但 editable 的开发树里各包版本会各自漂（各自按 git 状态算），故显式传、不让 provider 自报。
        p.set_defaults(_provider_obj=provider, _provider_name=provider_name, version=cli_version)


def _add_provider_flag(p: argparse.ArgumentParser) -> None:
    """`--provider`：只在装了多个 provider 时必给（装一个时省略即用它，ADR 0037 决策 6）。"""
    p.add_argument(
        "--provider", default=None, metavar="NAME",
        help="用哪个部署 provider（entry point 名，如 aws）；装了一个时不必给、装了多个时必给",
    )
