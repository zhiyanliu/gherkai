"""`gherkai_deploy_aws.names` 的 Device Farm、安装包、定义前缀、一次性定时触发与数据版本的命名：re-export 与产品本体是同一个对象，SSM 便捷路径与提交侧、doctor 及各云端命令读的是同一个键。

stack 与 provider 取命名时经本模块（`cli.py` 不能 import `stack.py`，两侧唯一的共同 import 是它），re-export 漏一项就会逼调用点写裸
字面量或绕道另一个模块。Device Farm 项目名是例外：provider 经 `gherkai_runtime.devicefarm.project_name` 获取，不经本模块。
便捷路径若自己拼一遍，stack 写的参数与提交侧读的参数就可能对不上（ADR 0038「SSM 参数与命名真源」、ADR 0051 决策 9 与决策 10）。
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from gherkai_runtime import names as runtime_names

from gherkai_deploy_aws import names


@pytest.mark.parametrize("attr", [
    "DEVICE_FARM_PROJECT_KEY",
    "DEVICE_FARM_REGION",
    "DEVICE_FARM_PROJECT_PENDING",
    "validate_device_farm_project_arn",
    "device_farm_session_arn_prefix",
    "device_farm_interactive_endpoint_resource",
    "APP_OBJECT_PREFIX",
    "APP_OBJECT_TAG",
    "APP_OBJECT_EXPIRE_DAYS",
    "DEFINITIONS_PREFIX",
    # 一次性定时触发的配套（ADR 0033 资源清单 15.）：stack 建 group 与执行角色、拼 IAM 资源域与推进器建触发用的是同一批
    "BASE_SCHEDULE_GROUP",
    "BASE_RUN_TIMER_SCHEDULE",
    "BASE_TIMEOUT_SCHEDULER_ROLE",
    "RUN_TIMER_KINDS",
    "SCHEDULE_NAME_DIGEST_LEN",
    "IAM_ROLE_NAME_MAX_LEN",
    "schedule_group_name",
    "job_timeout_schedule_name",
    "run_timer_schedule_name",
    "timeout_scheduler_role_name",
    "prefix_max_len",
    # 前缀的取值规则（ADR 0033「命名」节）：部署命令的入口与 stack 的合成期调的是同一个判定
    "validate_prefix",
    # kicker 的流过滤按 runs 表的条目与状态分组匹配（ADR 0033 资源清单 13.）：stack 写过滤用的是同一批
    "RUNS_ITEM_TYPE_ATTR",
    "RUNS_STATE_ITEM",
    "STATE_STATUS_GROUP_ATTR",
    "STATUS_GROUP_LIVE",
])
def test_device_farm_and_app_names_are_reexported_from_runtime(attr):
    assert getattr(names, attr) is getattr(runtime_names, attr)


def test_ssm_device_farm_project_path_is_the_shared_key():
    for prefix in ("gherkai-", "prod-"):
        assert names.ssm_device_farm_project_path(prefix) == runtime_names.ssm_path(
            prefix, runtime_names.DEVICE_FARM_PROJECT_KEY)
    assert names.ssm_device_farm_project_path("gherkai-") == "/gherkai-backend/device-farm-project"


@pytest.mark.parametrize("attr", [
    # 数据版本参数（ADR 0037 决策 6）：stack 按这些名字写参数，部署命令按同样的名字读，与命令行工具读的是同一组
    "BACKEND_INTERFACE_VERSION",
    "DATA_VERSIONS_KEY",
    "DATA_VERSIONS_FIELDS",
    "RUN_RECORD_FORMAT_FIELD",
    "WORKER_PROTOCOL_FIELD",
    "BACKEND_INTERFACE_FIELD",
    # 版本戳取不到发行版本时写下的字面量：stack 校验传入值与读方显示「未知」认的是同一个
    "UNKNOWN_RELEASE_VERSION",
])
def test_data_version_names_are_reexported_from_runtime(attr):
    assert getattr(names, attr) is getattr(runtime_names, attr)
    # 这几项多是标识符形态的字符串，CPython 编译时驻留它们：本模块另写一份同值的字面量，`is` 也成立。再按源码核只定义一处：
    # 名字经 `from gherkai_runtime.names import` 导入，模块顶层不另行赋值
    imported, bound = _module_bindings()
    assert attr in imported and attr not in bound


def _module_bindings() -> tuple[set[str], set[str]]:
    """本模块顶层的两类名字：从 `gherkai_runtime.names` 导入的，与经赋值、定义绑定的。"""
    tree = ast.parse(Path(names.__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    bound: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "gherkai_runtime.names":
            imported.update(alias.asname or alias.name for alias in node.names)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            bound.update(n.id for t in targets for n in ast.walk(t) if isinstance(n, ast.Name))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
    return imported, bound


def test_ssm_data_versions_path_is_the_shared_key():
    """stack 写数据版本参数的路径与命令行工具读的是同一个键；名字属跨版本不变的约定，期望值另写字面量。"""
    for prefix in ("gherkai-", "prod-"):
        assert names.ssm_data_versions_path(prefix) == runtime_names.ssm_path(prefix, runtime_names.DATA_VERSIONS_KEY)
    assert names.ssm_data_versions_path("gherkai-") == "/gherkai-backend/data-versions"


def test_the_runtime_deploy_provider_name_is_the_entry_point_this_package_registers():
    """运行侧给出的部署命令里 `--provider` 的名字取 runtime 的常量（runtime 不依赖本包，ADR 0037 决策 6 的 provider 契约）：它与本包在
    entry point group `gherkai.deploy` 下登记的名字相同，照抄的命令才选得中本包。按发行包的元数据源读，不经已安装的元数据。"""
    import tomllib

    pyproject = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    assert list(pyproject["project"]["entry-points"]["gherkai.deploy"]) == [runtime_names.CLOUD_DEPLOY_PROVIDER] == ["aws"]
