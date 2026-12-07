"""Nova Act worker 测试的公共夹具。

**每条用例都生效的环境布置**（凭证与 AWS 配置文件、实例元数据、发往真实端点的请求、生产代码读的别的环境变量、终端尺寸、颜色与宽度、
解释器的输出设置、SIGINT 的处置，用例留下的日志状态、模块级的缓存与 worker 的停止状态）在各包共用的 cli/tests/_test_environment.py，
这里导入它的夹具：有真实凭证的机器上，在测试进程里执行、没有另摆凭证而漏摆替身的用例取不到凭证；摆了假凭证的，请求到达 botocore
真实的 HTTP 会话时不发出、用例失败。worker 自己读的环境变量（`EVENTS_FD`、`EVENTS_DDB_TABLE`、`GHERKAI_NO_ARTIFACTS`、`NOVA_LOGS_DIR`、
`RUN_ID` 等）同在每条用例开始之前去掉的清单里。

worker 的几个模块在导入时读环境变量、定成模块常量（`run_scope.REGION`、`run_scope.ACT_TIMEOUT_S`、`constants.MODEL_ID`、
`constants.NOVA_GRACE_MARGIN_S`、`constants.SESSION_STOP_BUDGET_S`），早于每条用例的布置：这里在收集测试文件之前、于去掉宿主设置的
环境里先导入它们（`host_settings_removed`，导入之后复原），收集到的常量是缺省值、不随执行测试的机器而变。起 worker 子进程的用例另经
`_exits.worker_env` 只给出列出的环境变量。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "cli" / "tests"))
from _test_environment import (_empty_aws_file, _interrupt_is_the_interpreter_default, _logging_state_is_restored,  # noqa: E402,F401
                               _module_caches_are_cleared, _no_real_aws_credentials, _no_requests_to_real_endpoints,
                               _no_settings_from_the_environment, _presentation_is_environment_independent, host_settings_removed,
                               pytest_assertrepr_compare)

with host_settings_removed():
    import gherkai_worker_novaact.run_scope  # noqa: E402,F401 —— 导入时读环境变量的几个模块都经它导入
