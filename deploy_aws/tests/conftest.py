"""deploy_aws 测试的公共夹具。

**每条用例都生效的环境布置**（凭证与 AWS 配置文件、实例元数据、发往真实端点的请求、生产代码读的别的环境变量、终端尺寸、颜色与宽度、解释器的输出设置、SIGINT 的处置，用例留下的日志状态、模块级的缓存与状态、boto3 的缺省会话）在各包共用的
cli/tests/_test_environment.py，这里导入它的夹具：经 `DeployRig.run` 或 `deploy_main` 进入命令行的部署用例，与 cli 的测试拿到的环境
相同；有真实凭证的机器上，没有另摆凭证而漏摆 moto 的用例取不到凭证。各测试文件自己摆的假凭证（moto 用的 `_aws_env` 一类夹具）
晚于它执行、覆盖它；摆了假凭证而漏摆 moto 的请求到达 botocore 真实的 HTTP 会话时不发出、用例失败。在真实账户上执行
test_workers.py 的装置（tools/workers_real_aws/）不经这个文件，另按它的载入方式取这几个夹具。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _test_environment import (_empty_aws_file, _interrupt_is_the_interpreter_default, _logging_state_is_restored,  # noqa: E402,F401
                               _module_caches_are_cleared, _no_real_aws_credentials, _no_requests_to_real_endpoints,
                               _no_settings_from_the_environment, _presentation_is_environment_independent,
                               pytest_assertrepr_compare)
