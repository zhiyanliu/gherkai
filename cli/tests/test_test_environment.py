"""各包共用的测试环境（`_test_environment.py`）与 `_exits.py` 里调用边界的记录（`aws_requests`、`file_ops`、`spawns`）自身的用例。

记录与拦下真实端点请求的上下文管理器在这个测试进程里进入，整份比对记下的序列、抛出的异常与块结束时让用例失败的整句。拦下的请求在
HTTP 会话那一层就停下：每条这样的用例另在它底下（urllib3 的连接池）垫一层记下调用并抛出的替身，记下的为空即请求没有到那里，用例从不
联网。清空模块状态的辅助与第一处不同的走法同样在这个测试进程里核：前者整份比对进入与块结束时的状态，后者在一张写出的值对表上比对
整份比较的判定与有没有说明。

宿主的环境变量、测试进程启动时的信号处置与失败时 pytest 给出的说明，要在共用夹具执行之前就在或在用例之外才看得到，这个测试进程里
摆不出：这几条用例在一个新的 pytest 会话里执行探针（`_probed`），给它一份宿主的环境（要时以忽略 SIGINT 与 SIGTERM 的处置启动它），
探针记下用例开始时看到的东西与各阶段抛出的异常，整份比对记下的内容与会话的退出码。探针所在的目录只有一个照各包 conftest 的写法导入
共用夹具（`FIXTURES`）与钩子（`HOOKS`）的 conftest；核各包都装上了某一项的用例、核 Nova Act worker 在导入时读的常量与它的停止状态的
用例另把五个包的 conftest 复制过去，在那个包的测试目录下执行。
"""
from __future__ import annotations

import collections
import os
import shutil
import subprocess
import sys
import threading
from decimal import Decimal
from pathlib import Path

import boto3
import pytest
from gherkai_runtime.textui import render_table
from moto import mock_aws

from _exits import (AwsRequest, DescriptorRelativeOperation, Dir, Exit, File, FileOp, Raised, Spawn, aws_requests, file_ops,
                    json_doc, json_lines, matching_text, outcome, parse_table, process_exit, spawns, tree, typed)
from _test_environment import (FIXTURES, HOOKS, RealEndpointRequest, first_difference_explained, module_caches_cleared,
                               real_endpoints_refused)

_TESTS = Path(__file__).resolve().parent
_REPO = _TESTS.parents[1]


def _failure(call, *args) -> str:
    """调用一次，它须以 `pytest.fail` 结束；返回那一句说明。"""
    with pytest.raises(pytest.fail.Exception) as failed:
        call(*args)
    return failed.value.msg


@pytest.fixture
def below(monkeypatch) -> list:
    """HTTP 会话底下（urllib3 的连接池）垫一层：记下到达这里的请求（协议、主机、方法、地址）并抛出，请求不会发出。返回记下的列表。"""
    import urllib3.connectionpool

    reached: list = []

    def urlopen(pool, method, url, *args, **kwargs):
        reached.append((pool.scheme, pool.host, method, url))
        raise RuntimeError("请求到了 urllib3 这一层")

    monkeypatch.setattr(urllib3.connectionpool.HTTPConnectionPool, "urlopen", urlopen)
    return reached


def _fake_credentials(monkeypatch) -> None:
    """用例自己摆的假凭证（core 的自动夹具摆的同一种）：请求取得到凭证、签得了名。"""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")


def _refused(service: str, operation: str, sent: str) -> str:
    return (f"{service} 的 {operation} 请求到达了 botocore 真实的 HTTP 会话（{sent}），没有发出：moto 没有接走它（没有摆 mock_aws()，或者"
            "地址不是 AWS 的端点）。请在 mock_aws() 之内发出它")


_STS = _refused("sts", "GetCallerIdentity", "POST https://sts.us-east-1.amazonaws.com/")


# ── 调用边界的记录 ────────────────────────────────────────────────────────────

def test_aws_requests_records_what_a_paginator_sends():
    """moto 里的桶上经分页器列举（只有一页）：记下的是分页器发出的那一次请求，参数是调用时给出的。"""
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="bkt-1")
        s3.put_object(Bucket="bkt-1", Key="k", Body=b"x")
        with pytest.MonkeyPatch.context() as mp:
            requests = aws_requests(mp)
            pages = len(list(s3.get_paginator("list_objects_v2").paginate(Bucket="bkt-1")))
            recorded = list(requests)
    assert (pages, recorded) == (1, [AwsRequest("s3", "ListObjectsV2", {"Bucket": "bkt-1"})])


def test_aws_requests_records_what_the_resource_layer_sends():
    """moto 里建好表 t，经资源层的 Table 写一项再读回：记下的是资源层交给 client 的两次请求，参数是资源层给出的 Python 值。"""
    with mock_aws():
        table = boto3.resource("dynamodb", region_name="us-east-1").create_table(
            TableName="t", KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}], BillingMode="PAY_PER_REQUEST")
        with pytest.MonkeyPatch.context() as mp:
            requests = aws_requests(mp)
            table.put_item(Item={"id": "r1", "n": 3})
            item = table.get_item(Key={"id": "r1"})["Item"]
            recorded = list(requests)
    assert (item, recorded) == ({"id": "r1", "n": 3}, [
        AwsRequest("dynamodb", "PutItem", {"TableName": "t", "Item": {"id": "r1", "n": 3}}),
        AwsRequest("dynamodb", "GetItem", {"TableName": "t", "Key": {"id": "r1"}})])


def test_file_ops_fails_the_case_when_rmtree_removes_a_directory_under_root(tmp_path):
    """`shutil.rmtree` 删观察的目录之下的目录 d：它先按名字打开 d（记下），再按描述符列举，这一步被拒绝、rmtree 抛出，d 仍在；块结束时
    用例失败。"""
    root = tmp_path / "root"
    (root / "d").mkdir(parents=True)
    box: dict = {}

    def observed():
        with file_ops(root) as ops:
            box["rmtree"] = outcome(shutil.rmtree, root / "d")
            box["ops"] = list(ops)

    message = _failure(observed)
    refused = (f"os.scandir 列举的目录：按描述符给出，描述符指向 {os.path.realpath(root)}/d。记录取不到这次操作的名字。被观察的代码里有按"
               "描述符的文件操作时，这一段不能用 file_ops 观察")
    assert (box, message, tree(root)) == (
        {"rmtree": Raised(DescriptorRelativeOperation, refused), "ops": [FileOp("open", "d", "O_RDONLY|O_NONBLOCK")]},
        f"file_ops 观察期间出现按描述符给出的文件操作：\n- {refused}", {".": Dir(), "d": Dir()})


def test_spawns_records_a_process_started_in_another_thread():
    """另起一个线程经 subprocess.run 起一个进程并等它结束：记下的是那一次。"""
    argv = [sys.executable, "-c", "pass"]
    with spawns() as spawned:
        thread = threading.Thread(target=lambda: subprocess.run(argv, env={}, check=True))
        thread.start()
        thread.join()
        recorded = list(spawned)
    assert recorded == [Spawn("popen", sys.executable, argv, None, {})]


# ── 没有摆 moto 的请求发不到真实的端点 ────────────────────────────────────────

def test_a_request_without_moto_is_refused_before_it_is_sent(monkeypatch, below):
    """摆了假凭证、没有摆 moto 的 GetCallerIdentity：在 HTTP 会话那一层抛出 RealEndpointRequest，说明点名服务、操作与地址；底下没有收到
    请求。"""
    _fake_credentials(monkeypatch)

    def call():
        with real_endpoints_refused():
            boto3.client("sts", region_name="us-east-1").get_caller_identity()

    assert (outcome(call), below) == (Raised(RealEndpointRequest, _STS), [])


def test_requests_refused_and_swallowed_still_fail_the_case(monkeypatch, below):
    """被观察的代码把拒绝吞掉：直接用 client、经分页器、经资源层各发一次，块结束时用例失败，整句逐条列出三次；底下没有收到请求。"""
    _fake_credentials(monkeypatch)

    def call():
        with real_endpoints_refused():
            outcome(boto3.client("sts", region_name="us-east-1").get_caller_identity)
            outcome(lambda: list(boto3.client("s3", region_name="us-east-1").get_paginator("list_objects_v2").paginate(Bucket="b")))
            outcome(boto3.resource("dynamodb", region_name="us-east-1").Table("t").get_item, Key={"id": "r1"})

    assert (_failure(call), below) == ("有请求到达了 botocore 真实的 HTTP 会话：\n"
                                       f"- {_STS}\n"
                                       f"- {_refused('s3', 'ListObjectsV2', 'GET https://s3.amazonaws.com/b?list-type=2&encoding-type=url')}\n"
                                       f"- {_refused('dynamodb', 'GetItem', 'POST https://dynamodb.us-east-1.amazonaws.com/')}", [])


def test_requests_under_moto_are_answered_by_moto(below):
    """摆了 moto：直接用 client、经分页器、经资源层发的请求都由 moto 作答，块结束时用例不失败；底下没有收到请求。"""
    def call():
        with real_endpoints_refused(), mock_aws():
            s3 = boto3.client("s3", region_name="us-east-1")
            s3.create_bucket(Bucket="bkt-1")
            s3.put_object(Bucket="bkt-1", Key="k", Body=b"x")
            keys = [obj["Key"] for page in s3.get_paginator("list_objects_v2").paginate(Bucket="bkt-1") for obj in page["Contents"]]
            table = boto3.resource("dynamodb", region_name="us-east-1").create_table(
                TableName="t", KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}], BillingMode="PAY_PER_REQUEST")
            table.put_item(Item={"id": "r1"})
            return keys, table.get_item(Key={"id": "r1"})["Item"], boto3.client("sts", region_name="us-east-1").get_caller_identity()["Account"]

    assert (outcome(call), below) == ((["k"], {"id": "r1"}, "123456789012"), [])


def test_a_request_under_moto_to_an_address_moto_does_not_know_is_refused(below):
    """摆了 moto，用例自己把 s3 的端点指向本机的一个地址：moto 不认这个地址、不作答，请求到达 HTTP 会话，同样不发出；底下没有收到请求。"""
    def call():
        with real_endpoints_refused(), mock_aws():
            boto3.client("s3", region_name="us-east-1", endpoint_url="http://127.0.0.1:9").list_buckets()

    assert (outcome(call), below) == (Raised(RealEndpointRequest, _refused("s3", "ListBuckets", "GET http://127.0.0.1:9/")), [])


def test_a_request_that_is_not_an_api_call_is_refused_with_its_address(below):
    """不经 botocore 客户端、直接交给 HTTP 会话的请求（取凭证的几种请求是这样发的）：同样不发出，说明点名方法与地址。"""
    from botocore.awsrequest import AWSRequest
    from botocore.httpsession import URLLib3Session

    def call():
        with real_endpoints_refused():
            URLLib3Session().send(AWSRequest("GET", "http://169.254.169.254/latest/meta-data/").prepare())

    assert (outcome(call), below) == (
        Raised(RealEndpointRequest, "一个不是 API 调用的请求到达了 botocore 真实的 HTTP 会话（GET http://169.254.169.254/latest/meta-data/），"
                                    "没有发出：测试不向真实的端点发请求"), [])


# ── 新的 pytest 会话里的探针 ──────────────────────────────────────────────────

_PROBE_INI = "[pytest]\nmarkers =\n    integration: 连真实 AWS 的用例\n"
# 探针记下一条（写进 PROBE_OUT 的一行 JSON）：探针的 conftest 与探针文件各带一份
_NOTE = '''import json, os
import pytest


def note(record):
    with open(os.environ["PROBE_OUT"], "a", encoding="utf-8") as out:
        out.write(json.dumps(record, ensure_ascii=False) + "\\n")
'''
# 探针会话根目录的 conftest：用例各阶段抛出的异常逐条记下
_PROBE_CONFTEST = _NOTE + '''

@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    if call.excinfo is not None:
        note({"when": call.when, "raised": [call.excinfo.type.__name__, str(call.excinfo.value)]})
    return report
'''
# 只有共用夹具时，根目录的 conftest 另照各包 conftest 的写法导入它们与钩子
_SHARED_FIXTURES = '''
import sys
sys.path.insert(0, {tests!r})
from _test_environment import ({fixtures})  # noqa: E402,F401
'''
# 以忽略 SIGINT 与 SIGTERM 的处置启动 pytest：非交互的 shell 里放到后台执行的进程就是这样启动的
_IGNORING_INTERRUPTS = ("import os, signal, sys; signal.signal(signal.SIGINT, signal.SIG_IGN); "
                        "signal.signal(signal.SIGTERM, signal.SIG_IGN); os.execv(sys.executable, [sys.executable, '-m', 'pytest', *sys.argv[1:]])")
# 每个探针文件开头的一段：HTTP 会话底下垫一层记下请求并抛出的替身
_PROBE_PRELUDE = _NOTE + '''

@pytest.fixture(autouse=True)
def _below_the_http_session(monkeypatch):
    import urllib3.connectionpool

    def urlopen(pool, method, url, *args, **kwargs):
        note({"urlopen": [pool.scheme, pool.host, method, url]})
        raise RuntimeError("请求到了 urllib3 这一层")

    monkeypatch.setattr(urllib3.connectionpool.HTTPConnectionPool, "urlopen", urlopen)


'''


def _host(**settings: str) -> dict[str, str]:
    """宿主的环境：这个测试进程里的环境去掉 `AWS_` 开头的、BOTO_CONFIG、HOME、`GHERKAI_` 开头的、pytest 的设置与持续集成环境的标记
    （CI、BUILD_NUMBER），再加上 settings。HOME 由 `_probed` 另给（settings 里给出的优先）：执行测试那台机器 HOME 下的 AWS 配置文件
    不读进探针，带 `integration` 标记、不替换配置文件的探针的结论因此不随机器而变。持续集成环境的标记不带进探针的会话：pytest 读到
    它们时给出不截断的断言差异，探针里比对 pytest 自己那段说明的一格就随「是不是在持续集成环境里执行」而变。"""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("AWS_", "GHERKAI_", "PYTEST_")) and k not in ("BOTO_CONFIG", "HOME", "CI", "BUILD_NUMBER")}
    return {**env, **settings}


def _probed(tmp_path: Path, cases: str, env: dict[str, str], *, conftests: str | None = None,
            interrupts_ignored: bool = False) -> tuple[int, list]:
    """在一个新的 pytest 会话里执行探针 cases（探针文件里 `_PROBE_PRELUDE` 之后的部分），会话的环境是 env，临时目录的根是
    tmp_path/basetemp，根目录的 conftest 记下用例各阶段抛出的异常（`_PROBE_CONFTEST`）。不给 conftests 时探针就在根目录里，那个
    conftest 另导入共用的夹具与钩子；给出时是五个包之一的测试目录（如 "core/tests"），探针放进仓库的测试装置的副本里那个目录下（各包的
    conftest、共用的 `_test_environment.py`、`_exits.py` 与 cli 的 conftest 导入的 `_fake_worker.py`）。interrupts_ignored 为真时会话以
    忽略 SIGINT 与 SIGTERM 的处置启动。env 里没有 HOME 时，会话的 HOME 是 tmp_path/home 这个空目录。返回会话的退出码与探针记下的各条
    （按先后）；会话的输出带耗时，不比，只在比对不上时显示。"""
    root = tmp_path / "probe"
    root.mkdir()
    home = tmp_path / "home"
    if "HOME" not in env:
        home.mkdir()
        env = {**env, "HOME": str(home)}
    conftest = _PROBE_CONFTEST
    if conftests is None:
        where = root
        conftest += _SHARED_FIXTURES.format(tests=str(_TESTS), fixtures=", ".join((*FIXTURES, *HOOKS)))
    else:
        for rel in [f"{d}/conftest.py" for d in ("cli/tests", "core/tests", "runtime/tests", "deploy_aws/tests", "engines/novaact/tests")] + [
                "cli/tests/_test_environment.py", "cli/tests/_exits.py", "cli/tests/_fake_worker.py"]:
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_bytes((_REPO / rel).read_bytes())
        where = root / conftests
    (root / "pytest.ini").write_text(_PROBE_INI, encoding="utf-8")
    (root / "conftest.py").write_text(conftest, encoding="utf-8")
    probe = where / "test_probe.py"
    probe.write_text(_PROBE_PRELUDE + cases, encoding="utf-8")
    out = tmp_path / "probe.jsonl"
    launch = [sys.executable, "-c", _IGNORING_INTERRUPTS] if interrupts_ignored else [sys.executable, "-m", "pytest"]
    got = process_exit([*launch, "-q", "-p", "no:cacheprovider", f"--basetemp={tmp_path / 'basetemp'}", str(probe)],
                       env={**env, "PROBE_OUT": str(out)}, cwd=root)
    records = json_lines(out.read_bytes().decode("utf-8")) if out.exists() else []
    print(got.out + got.err)   # 比对不上时测试框架显示它
    return got.code, records


def _empty(tmp_path: Path) -> str:
    """探针会话里 `_empty_aws_file` 的位置。"""
    return str(tmp_path / "basetemp" / "aws0" / "empty")


def test_every_aws_variable_of_the_host_is_gone_when_a_case_starts(tmp_path):
    """宿主设了凭证、region、端点与按服务的端点覆盖、忽略端点设置的开关、重试设置与一个别的 `AWS_` 变量：用例开始时 `AWS_` 开头的
    变量只剩测试环境设下的四项，BOTO_CONFIG 指向空文件，s3 的端点是缺省的那一个。"""
    host = _host(AWS_ACCESS_KEY_ID="AKIAHOSTENV", AWS_SECRET_ACCESS_KEY="s", AWS_PROFILE="host", AWS_REGION="eu-west-2",
                 AWS_DEFAULT_REGION="eu-west-1", AWS_ENDPOINT_URL="http://host.invalid", AWS_ENDPOINT_URL_S3="http://127.0.0.1:9",
                 AWS_IGNORE_CONFIGURED_ENDPOINT_URLS="false", AWS_MAX_ATTEMPTS="7", AWS_RETRY_MODE="standard",
                 AWS_EC2_METADATA_DISABLED="false", AWS_HOST_ONLY_SETTING="x", BOTO_CONFIG="/host/boto")
    cases = '''def test_probe():
    import boto3
    note({"aws": {k: v for k, v in sorted(os.environ.items()) if k.startswith("AWS_")}, "BOTO_CONFIG": os.environ.get("BOTO_CONFIG"),
          "s3": boto3.client("s3", region_name="us-east-1").meta.endpoint_url})
'''
    empty = _empty(tmp_path)
    assert _probed(tmp_path, cases, host) == (0, [
        {"aws": {"AWS_CONFIG_FILE": empty, "AWS_EC2_METADATA_DISABLED": "true", "AWS_REGION": "us-east-1",
                 "AWS_SHARED_CREDENTIALS_FILE": empty}, "BOTO_CONFIG": empty, "s3": "https://s3.amazonaws.com"}])


def test_the_terminal_size_of_the_host_is_gone_when_a_case_starts(tmp_path):
    """宿主设了 COLUMNS 与 LINES：用例开始时两项都不在，取终端尺寸得到给出的后备值（会话的标准输出不是终端）。"""
    cases = '''def test_probe():
    import shutil
    note({"COLUMNS": os.environ.get("COLUMNS"), "LINES": os.environ.get("LINES"), "size": list(shutil.get_terminal_size((123, 45)))})
'''
    assert _probed(tmp_path, cases, _host(COLUMNS="40", LINES="10")) == (0, [{"COLUMNS": None, "LINES": None, "size": [123, 45]}])


def test_what_a_case_sets_itself_takes_effect(monkeypatch):
    """用例自己设的端点覆盖与终端宽度照常生效：s3 的端点是设下的那一个，终端宽度是设下的列数。"""
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "http://127.0.0.1:9")
    monkeypatch.setenv("COLUMNS", "40")
    assert (boto3.client("s3", region_name="us-east-1").meta.endpoint_url, shutil.get_terminal_size().columns) == (
        "http://127.0.0.1:9", 40)


def test_a_case_without_moto_on_a_host_with_credentials_finds_no_credentials(tmp_path):
    """宿主的环境变量、凭证文件与 HOME 下的凭证文件里都有密钥，另设了容器凭证的地址：没有摆 moto 的 GetCallerIdentity 取不到凭证，以
    NoCredentialsError 结束；没有请求到达 HTTP 会话底下（取凭证的请求也没有）。"""
    home = tmp_path / "home"
    (home / ".aws").mkdir(parents=True)
    (home / ".aws" / "credentials").write_text("[default]\naws_access_key_id = AKIAHOSTFILE\naws_secret_access_key = s\n",
                                               encoding="utf-8")
    host = _host(HOME=str(home), AWS_ACCESS_KEY_ID="AKIAHOSTENV", AWS_SECRET_ACCESS_KEY="s",
                 AWS_SHARED_CREDENTIALS_FILE=str(home / ".aws" / "credentials"),
                 AWS_CONTAINER_CREDENTIALS_FULL_URI="http://127.0.0.1:9/credentials")
    cases = '''def test_probe():
    import boto3
    try:
        boto3.client("sts", region_name="us-east-1").get_caller_identity()
    except Exception as e:
        note({"raised": [type(e).__name__, str(e)]})
'''
    assert _probed(tmp_path, cases, host) == (0, [{"raised": ["NoCredentialsError", "Unable to locate credentials"]}])


@pytest.mark.parametrize("package_tests", ["cli/tests", "core/tests", "runtime/tests", "deploy_aws/tests", "engines/novaact/tests"])
def test_every_package_fails_a_case_whose_request_reaches_the_real_http_session(tmp_path, package_tests):
    """各包的测试目录下，一条摆了假凭证、没有摆 moto 的用例发 GetCallerIdentity：请求不发出，这次调用以 RealEndpointRequest 结束，收尾时
    用例另以那一句失败（core 的假凭证由它自己的自动夹具摆上，这里另摆一次也一样）；没有请求到达 HTTP 会话底下。"""
    cases = '''def test_probe(monkeypatch):
    import boto3
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    boto3.client("sts", region_name="us-east-1").get_caller_identity()
'''
    assert _probed(tmp_path, cases, _host(), conftests=package_tests) == (1, [
        {"when": "call", "raised": ["RealEndpointRequest", _STS]},
        {"when": "teardown", "raised": ["Failed", f"有请求到达了 botocore 真实的 HTTP 会话：\n- {_STS}"]}])


def test_cases_after_one_that_replaced_a_botocore_layer_with_monkeypatch_see_it_as_usual(tmp_path):
    """前两条用例各经 monkeypatch 换掉一层（包一层 `Endpoint.make_request`、换掉 `URLLib3Session.send`），收尾时撤回。之后：摆了 moto
    的用例由 moto 作答；摆了假凭证、没有摆 moto 的用例照样被拦下；带 integration 标记的用例（用新建的 boto3 会话，不沿用前面用例在缺省
    会话里取下的凭证与配置）的请求到了 HTTP 会话底下垫的那一层。"""
    host = _host(AWS_ACCESS_KEY_ID="AKIAHOSTENV", AWS_SECRET_ACCESS_KEY="s", AWS_EC2_METADATA_DISABLED="true")
    cases = '''import boto3
from botocore.config import Config
from botocore.endpoint import Endpoint
from botocore.httpsession import URLLib3Session
from moto import mock_aws


def test_a_wraps_make_request(monkeypatch):
    wrapped = Endpoint.make_request
    monkeypatch.setattr(Endpoint, "make_request", lambda endpoint, *args: wrapped(endpoint, *args))


def test_b_replaces_send(monkeypatch):
    monkeypatch.setattr(URLLib3Session, "send", lambda session, request: None)


def test_c_under_moto():
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="bkt-1")
        note({"buckets": [bucket["Name"] for bucket in s3.list_buckets()["Buckets"]]})


def test_d_without_moto(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    boto3.client("sts", region_name="us-east-1").get_caller_identity()


@pytest.mark.integration
def test_e_marked_integration():
    sts = boto3.session.Session().client("sts", region_name="us-east-1", config=Config(retries={"total_max_attempts": 1}))
    try:
        sts.get_caller_identity()
    except Exception as e:
        note({"raised": [type(e).__name__, str(e)]})
'''
    assert _probed(tmp_path, cases, host) == (1, [
        {"buckets": ["bkt-1"]},
        {"when": "call", "raised": ["RealEndpointRequest", _STS]},
        {"when": "teardown", "raised": ["Failed", f"有请求到达了 botocore 真实的 HTTP 会话：\n- {_STS}"]},
        {"urlopen": ["https", "sts.us-east-1.amazonaws.com", "POST", "/"]},
        {"raised": ["HTTPClientError", "An HTTP Client raised an unhandled exception: 请求到了 urllib3 这一层"]}])


def test_a_case_marked_integration_keeps_the_aws_settings_of_the_host(tmp_path):
    """带 integration 标记的用例：凭证、region 与端点覆盖保留宿主的值；生产代码读的别的设置与终端尺寸照样去掉。"""
    host = _host(AWS_ACCESS_KEY_ID="AKIAHOSTENV", AWS_REGION="eu-west-2", AWS_ENDPOINT_URL_S3="http://127.0.0.1:9",
                 GHERKAI_STEPS_DIR="/host/steps", COLUMNS="40")
    cases = '''@pytest.mark.integration
def test_probe():
    note({k: os.environ.get(k) for k in ("AWS_ACCESS_KEY_ID", "AWS_REGION", "AWS_ENDPOINT_URL_S3", "GHERKAI_STEPS_DIR", "COLUMNS")})
'''
    assert _probed(tmp_path, cases, host) == (0, [
        {"AWS_ACCESS_KEY_ID": "AKIAHOSTENV", "AWS_REGION": "eu-west-2", "AWS_ENDPOINT_URL_S3": "http://127.0.0.1:9",
         "GHERKAI_STEPS_DIR": None, "COLUMNS": None}])


def test_a_case_marked_integration_sends_requests_to_the_http_session(tmp_path):
    """带 integration 标记的用例不装拦下真实端点请求的那一项：GetCallerIdentity 经 HTTP 会话到了它底下垫的那一层（那一层抛出，请求
    没有发出）。"""
    host = _host(AWS_ACCESS_KEY_ID="AKIAHOSTENV", AWS_SECRET_ACCESS_KEY="s", AWS_EC2_METADATA_DISABLED="true")
    cases = '''@pytest.mark.integration
def test_probe():
    import boto3
    from botocore.config import Config
    try:
        boto3.client("sts", region_name="us-east-1", config=Config(retries={"total_max_attempts": 1})).get_caller_identity()
    except Exception as e:
        note({"raised": [type(e).__name__, str(e)]})
'''
    assert _probed(tmp_path, cases, host) == (0, [
        {"urlopen": ["https", "sts.us-east-1.amazonaws.com", "POST", "/"]},
        {"raised": ["HTTPClientError", "An HTTP Client raised an unhandled exception: 请求到了 urllib3 这一层"]}])



# ── SIGINT 的处置 ─────────────────────────────────────────────────────────────

# 探针里把信号处置写成名字
_DISPOSITION = '''import signal


def disposition(handler):
    names = {id(signal.default_int_handler): "default_int_handler", id(signal.SIG_IGN): "SIG_IGN", id(signal.SIG_DFL): "SIG_DFL"}
    return names.get(id(handler), repr(handler))


'''


def test_a_session_started_with_sigint_ignored_runs_each_case_with_the_interpreter_default(tmp_path):
    """会话以忽略 SIGINT 与 SIGTERM 的处置启动（收集时两者都是忽略）：用例开始时 SIGINT 是解释器的缺省处置、SIGTERM 仍是忽略；用例里发出
    的 SIGINT 抛出 KeyboardInterrupt，用例起的子进程里 SIGINT 不再被忽略（解释器照常装上缺省的处理函数）、SIGTERM 仍是继承来的忽略；
    全部用例结束之后 SIGINT 复原成忽略。"""
    cases = _DISPOSITION + '''import atexit, subprocess, sys

note({"collected": [disposition(signal.getsignal(signal.SIGINT)), disposition(signal.getsignal(signal.SIGTERM))]})
atexit.register(lambda: note({"after the session": disposition(signal.getsignal(signal.SIGINT))}))


def test_probe():
    try:
        signal.raise_signal(signal.SIGINT)
        raised = None
    except KeyboardInterrupt:
        raised = "KeyboardInterrupt"
    child = subprocess.run([sys.executable, "-c", "import signal; print(signal.getsignal(signal.SIGINT) is signal.default_int_handler, "
                            "signal.getsignal(signal.SIGTERM) == signal.SIG_IGN)"], capture_output=True, text=True).stdout
    note({"case": [disposition(signal.getsignal(signal.SIGINT)), disposition(signal.getsignal(signal.SIGTERM))], "raised": raised,
          "child": child})
'''
    assert _probed(tmp_path, cases, _host(), interrupts_ignored=True) == (0, [
        {"collected": ["SIG_IGN", "SIG_IGN"]},
        {"case": ["default_int_handler", "SIG_IGN"], "raised": "KeyboardInterrupt", "child": "True True\n"},
        {"after the session": "SIG_IGN"}])


def test_a_case_that_ignores_sigint_itself_does_not_carry_it_into_the_next_case(tmp_path):
    """前一条用例自己把 SIGINT 设成忽略：它发出的 SIGINT 被忽略；后一条用例开始时 SIGINT 又是解释器的缺省处置。"""
    cases = _DISPOSITION + '''def test_a_ignores_sigint():
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.raise_signal(signal.SIGINT)
    note({"a": disposition(signal.getsignal(signal.SIGINT))})


def test_b():
    note({"b": disposition(signal.getsignal(signal.SIGINT))})
'''
    assert _probed(tmp_path, cases, _host()) == (0, [{"a": "SIG_IGN"}, {"b": "default_int_handler"}])


# ── 宿主为 worker、标准库与解释器设的环境变量 ─────────────────────────────────

# 宿主为 Nova Act worker 设的各项（模块导入时读的几项另由下面的用例核）
_HOST_WORKER_SETTINGS = {
    "RUN_ID": "host-run", "SCOPE_ID": "host-scope", "EVENTS_FD": "9", "EVENTS_DDB_TABLE": "host-events", "JOB_S3_URI": "s3://host/job",
    "ARTIFACT_S3_BUCKET": "host-artifacts", "ARTIFACT_S3_PREFIX": "host/", "NOVA_LOGS_DIR": "/host/logs", "GHERKAI_NO_ARTIFACTS": "1",
    "GHERKAI_PARENT_PID": "1", "GHERKAI_SESSION_WARMUP_URL": "https://host.invalid/warmup", "GHERKAI_EXTRA_HTTP_HEADERS": "{}",
    "NOVA_MODEL_ID": "host-model", "NOVA_GRACE_MARGIN_S": "11", "NOVA_SESSION_STOP_BUDGET_S": "3"}


def test_the_worker_settings_of_the_host_are_gone_when_a_case_starts(tmp_path):
    """宿主设了 Nova Act worker 读的事件通道、产物落点、运行标识、所属进程、预热与模型一类的变量：用例开始时它们都不在。"""
    cases = f'''def test_probe():
    note({{k: os.environ.get(k) for k in {sorted(_HOST_WORKER_SETTINGS)!r}}})
'''
    assert _probed(tmp_path, cases, _host(**_HOST_WORKER_SETTINGS)) == (0, [{
        "ARTIFACT_S3_BUCKET": None, "ARTIFACT_S3_PREFIX": None, "EVENTS_DDB_TABLE": None, "EVENTS_FD": None,
        "GHERKAI_EXTRA_HTTP_HEADERS": None, "GHERKAI_NO_ARTIFACTS": None, "GHERKAI_PARENT_PID": None, "GHERKAI_SESSION_WARMUP_URL": None, "JOB_S3_URI": None,
        "NOVA_GRACE_MARGIN_S": None, "NOVA_LOGS_DIR": None, "NOVA_MODEL_ID": None, "NOVA_SESSION_STOP_BUDGET_S": None, "RUN_ID": None,
        "SCOPE_ID": None}])


def test_the_output_settings_the_standard_library_reads_are_gone_when_a_case_starts(tmp_path):
    """宿主设了解释器输出的颜色（PYTHON_COLORS=1）与 asyncio 的调试（PYTHONASYNCIODEBUG=1）：用例开始时两项都不在，标准错误不是终端时
    解释器不上色，新建的事件循环不在调试模式。"""
    cases = '''def test_probe():
    import _colorize, asyncio
    loop = asyncio.new_event_loop()
    note({"PYTHON_COLORS": os.environ.get("PYTHON_COLORS"), "PYTHONASYNCIODEBUG": os.environ.get("PYTHONASYNCIODEBUG"),
          "colorized": _colorize.can_colorize(), "loop debug": loop.get_debug()})
    loop.close()
'''
    assert _probed(tmp_path, cases, _host(PYTHON_COLORS="1", PYTHONASYNCIODEBUG="1")) == (0, [
        {"PYTHON_COLORS": None, "PYTHONASYNCIODEBUG": None, "colorized": False, "loop debug": False}])


# 宿主为解释器设的、只在启动时读的各项（`INTERPRETER_SETTINGS` 的每一项各给一个改变子进程输出的值）
_HOST_INTERPRETER_SETTINGS = {
    "PYTHONWARNINGS": "default", "PYTHONDEVMODE": "1", "PYTHONWARNDEFAULTENCODING": "1", "PYTHONIOENCODING": "utf-8:backslashreplace", "PYTHONUTF8": "0",
    "PYTHONCOERCECLOCALE": "warn", "PYTHONUNBUFFERED": "1", "PYTHONVERBOSE": "1", "PYTHONPROFILEIMPORTTIME": "1",
    "PYTHONMALLOCSTATS": "1", "PYTHONOPTIMIZE": "1", "PYTHONNODEBUGRANGES": "1", "PYTHONINTMAXSTRDIGITS": "640"}


def test_the_interpreter_settings_of_the_host_reach_no_child_but_stay_in_the_test_process(tmp_path):
    """宿主为解释器设了警告、开发模式、编码、缓冲、导入记录、内存统计、优化、回溯的位置与整数位数上限：用例开始时这些变量都不在，用例
    起的、继承它的环境的 Python 子进程按缺省设置执行（缺省 locale 下标准输出是 UTF-8、错误处置是 surrogateescape，没有警告选项、不在
    开发模式、不去掉 assert、整数位数上限是缺省的 4300、标准错误为空）；测试进程自己启动时已按它们生效的开发模式、警告选项与优化级别
    不变，这是测试环境保证不了的那一部分。"""
    cases = f'''def test_probe():
    import subprocess, sys
    child = subprocess.run([sys.executable, "-c", "import sys; print(sys.stdout.encoding, sys.stdout.errors, sys.warnoptions, "
                            "sys.flags.dev_mode, sys.flags.optimize, sys.get_int_max_str_digits())"], capture_output=True)
    note({{"env": {{k: os.environ.get(k) for k in {sorted(_HOST_INTERPRETER_SETTINGS)!r}}},
          "child": [child.returncode, child.stdout.decode("utf-8"), child.stderr.decode("utf-8")],
          "this process": [sys.flags.dev_mode, sys.warnoptions, sys.flags.optimize]}})
'''
    assert _probed(tmp_path, cases, _host(**_HOST_INTERPRETER_SETTINGS)) == (0, [{
        "env": {"PYTHONCOERCECLOCALE": None, "PYTHONDEVMODE": None, "PYTHONINTMAXSTRDIGITS": None, "PYTHONIOENCODING": None,
                "PYTHONMALLOCSTATS": None, "PYTHONNODEBUGRANGES": None, "PYTHONOPTIMIZE": None, "PYTHONPROFILEIMPORTTIME": None,
                "PYTHONUNBUFFERED": None, "PYTHONUTF8": None, "PYTHONVERBOSE": None, "PYTHONWARNDEFAULTENCODING": None,
                "PYTHONWARNINGS": None},
        "child": [0, "utf-8 surrogateescape [] False 0 4300\n", ""], "this process": [True, ["default"], 1]}])


# 宿主选定 locale 的各项：取的 locale 名执行测试的机器上不一定装着
_HOST_LOCALE_SETTINGS = {"LANG": "zh_CN.UTF-8", "LC_ALL": "en_US.UTF-8", "LC_CTYPE": "en_US.UTF-8", "LANGUAGE": "zh_CN:en"}


def test_the_locale_of_the_host_reaches_no_child_whether_it_inherits_the_environment_or_is_given_worker_env(tmp_path):
    """宿主设了 LANG、LC_ALL、LC_CTYPE 与 LANGUAGE：用例开始时这些变量都不在；继承用例环境的 Python 子进程与经 `worker_env` 起的 Python
    子进程都在缺省 locale 下执行，标准流的设置相同（标准输入与标准输出是 UTF-8、错误处置是 surrogateescape，标准错误是 UTF-8、错误处置
    是 backslashreplace）。"""
    cases = f'''def test_probe():
    import subprocess, sys
    from _exits import worker_env
    shown = [sys.executable, "-c", "import sys; print(sys.stdin.encoding, sys.stdin.errors, sys.stdout.encoding, sys.stdout.errors, "
             "sys.stderr.encoding, sys.stderr.errors)"]
    inherited = subprocess.run(shown, stdin=subprocess.DEVNULL, capture_output=True)
    given = subprocess.run(shown, stdin=subprocess.DEVNULL, capture_output=True, env=worker_env())
    note({{"env": {{k: os.environ.get(k) for k in {sorted(_HOST_LOCALE_SETTINGS)!r}}},
          "inherited": [inherited.returncode, inherited.stdout.decode("utf-8"), inherited.stderr.decode("utf-8")],
          "worker_env": [given.returncode, given.stdout.decode("utf-8"), given.stderr.decode("utf-8")]}})
'''
    default_locale = [0, "utf-8 surrogateescape utf-8 surrogateescape utf-8 backslashreplace\n", ""]
    assert _probed(tmp_path, cases, _host(**_HOST_LOCALE_SETTINGS)) == (0, [{
        "env": {"LANG": None, "LANGUAGE": None, "LC_ALL": None, "LC_CTYPE": None}, "inherited": default_locale,
        "worker_env": default_locale}])


def test_the_settings_that_locate_code_stay_and_reach_the_children(tmp_path):
    """宿主设了定位代码与字节码缓存的几项（PYTHONPATH 前面多一个放着标记模块的目录，PYTHONSAFEPATH、PYTHONNOUSERSITE、PYTHONUSERBASE、
    PYTHONPYCACHEPREFIX、PYTHONDONTWRITEBYTECODE）：它们不在去掉的清单里，用例开始时原样都在；继承用例环境的 Python 子进程导入得到那个
    标记模块，并按这几项执行。"""
    marked = tmp_path / "marked"
    marked.mkdir()
    (marked / "rg_marker.py").write_text("WHERE = 'marked'\n", encoding="utf-8")
    inherited = os.environ.get("PYTHONPATH")
    path = os.pathsep.join([str(marked), *([inherited] if inherited else [])])
    userbase, pycache = str(tmp_path / "userbase"), str(tmp_path / "pycache")
    locating = {"PYTHONPATH": path, "PYTHONSAFEPATH": "1", "PYTHONNOUSERSITE": "1", "PYTHONUSERBASE": userbase,
                "PYTHONPYCACHEPREFIX": pycache, "PYTHONDONTWRITEBYTECODE": "1"}
    cases = f'''def test_probe():
    import subprocess, sys
    child = subprocess.run([sys.executable, "-c", "import site, sys, rg_marker; print(rg_marker.WHERE, sys.flags.safe_path, "
                            "sys.flags.no_user_site, sys.dont_write_bytecode, sys.pycache_prefix, site.getuserbase())"],
                           capture_output=True, text=True)
    note({{"env": {{k: os.environ.get(k) for k in {sorted(locating)!r}}}, "child": [child.returncode, child.stdout, child.stderr]}})
'''
    assert _probed(tmp_path, cases, _host(**locating)) == (0, [{
        "env": {"PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1", "PYTHONPATH": path, "PYTHONPYCACHEPREFIX": pycache,
                "PYTHONSAFEPATH": "1", "PYTHONUSERBASE": userbase},
        "child": [0, f"marked True 1 True {pycache} {userbase}\n", ""]}])


# ── CDK 环境查询缓存的位置 ────────────────────────────────────────────────────

def test_the_cdk_context_cache_of_a_case_is_neither_under_the_home_nor_where_the_host_points(tmp_path):
    """宿主的家目录里有一份 `~/.cache/gherkai/cdk-context/gherkai-cdk.context.json`，宿主另设的 XDG_CACHE_HOME 指向的目录里也有一份：
    前后两条用例里，部署取的缓存位置（`context_cache_path("gherkai-")`）都在 pytest 临时目录之下、各是各的，不在那两处，那里没有文件。"""
    home, host_cache = tmp_path / "host-home", tmp_path / "host-cache"
    for cached in (home / ".cache" / "gherkai" / "cdk-context" / "gherkai-cdk.context.json",
                   host_cache / "gherkai" / "cdk-context" / "gherkai-cdk.context.json"):
        cached.parent.mkdir(parents=True)
        cached.write_text("{}\n", encoding="utf-8")
    cases = '''def _cache():
    from gherkai_deploy_aws.cli import context_cache_path
    path = context_cache_path("gherkai-")
    return [str(path), path.exists()]


def test_a():
    note({"a": _cache()})


def test_b():
    note({"b": _cache()})
'''
    case_cache = tmp_path / "basetemp" / "xdg-cache"
    assert _probed(tmp_path, cases, _host(HOME=str(home), XDG_CACHE_HOME=str(host_cache))) == (0, [
        {"a": [str(case_cache / "1" / "gherkai" / "cdk-context" / "gherkai-cdk.context.json"), False]},
        {"b": [str(case_cache / "2" / "gherkai" / "cdk-context" / "gherkai-cdk.context.json"), False]}])


# ── Nova Act worker 在导入时读的常量与它的停止状态 ────────────────────────────

def test_the_worker_constants_read_at_import_are_the_defaults_whatever_the_host_sets(tmp_path):
    """宿主设了 worker 在模块导入时读的 region、单个 act 的上限、模型、grace 余量与会话 Stop 的预算：engines/novaact 的测试目录下收集到
    的模块常量都是不设这些变量时的缺省值（没有 region、120 秒、锁定的模型、30 秒、8 秒）；导入之后宿主的设置复原，带 integration 标记、
    不替换 AWS 设置的用例看到的仍是宿主的 region（worker 的模型设置照样在每条用例开始之前去掉）。"""
    host = _host(AWS_REGION="eu-west-2", NOVA_ACT_TIMEOUT_S="7", NOVA_MODEL_ID="host-model", NOVA_GRACE_MARGIN_S="11",
                 NOVA_SESSION_STOP_BUDGET_S="3")
    cases = '''from gherkai_worker_novaact import run_scope as rs
from gherkai_worker_novaact.lib import constants as C


def test_a_constants():
    note({"REGION": rs.REGION, "ACT_TIMEOUT_S": rs.ACT_TIMEOUT_S, "MODEL_ID": C.MODEL_ID, "NOVA_GRACE_MARGIN_S": C.NOVA_GRACE_MARGIN_S,
          "SESSION_STOP_BUDGET_S": C.SESSION_STOP_BUDGET_S})


@pytest.mark.integration
def test_b_marked_integration():
    note({"AWS_REGION": os.environ.get("AWS_REGION"), "NOVA_MODEL_ID": os.environ.get("NOVA_MODEL_ID")})
'''
    assert _probed(tmp_path, cases, host, conftests="engines/novaact/tests") == (0, [
        {"REGION": None, "ACT_TIMEOUT_S": 120, "MODEL_ID": "nova-act-v1.0", "NOVA_GRACE_MARGIN_S": 30, "SESSION_STOP_BUDGET_S": 8.0},
        {"AWS_REGION": "eu-west-2", "NOVA_MODEL_ID": None}])


def test_a_stop_signal_and_an_uploader_from_one_case_are_not_carried_into_the_next(tmp_path):
    """engines/novaact 的测试目录下，前一条用例经 worker 真实的信号处理函数收到 SIGTERM（停止标志置位、记下信号号），并建起了产物上传器：
    后一条用例开始时停止标志没有置位、信号号与上传器都是空的。"""
    cases = '''import signal

from gherkai_worker_novaact import run_scope as rs


def test_a_receives_a_stop_signal():
    rs._on_signal(signal.SIGTERM, None)
    rs._get_uploader()
    note({"a": [rs._stop.is_set(), rs._stop_signum == signal.SIGTERM, rs._uploader_singleton is not None]})


def test_b():
    note({"b": [rs._stop.is_set(), rs._stop_signum, rs._uploader_singleton]})
'''
    assert _probed(tmp_path, cases, _host(), conftests="engines/novaact/tests") == (0, [{"a": [True, True, True]},
                                                                                      {"b": [False, None, None]}])


def test_module_caches_cleared_resets_the_worker_stop_state_and_the_default_boto3_session_on_entering_and_leaving():
    """进入之前 Nova Act worker 经它真实的信号处理函数收到 SIGTERM、建起了产物上传器，boto3 建起了缺省会话：进入时停止标志复位，信号号、
    上传器与缺省会话都是空的；块里再收到 SIGINT、再建起上传器与缺省会话，块结束时同样复位。"""
    import signal

    from gherkai_worker_novaact import run_scope as rs

    def state() -> list:
        return [rs._stop.is_set(), rs._stop_signum, rs._uploader_singleton is None, boto3.DEFAULT_SESSION is None]

    def fill(signum) -> None:
        rs._on_signal(signum, None)
        rs._get_uploader()
        boto3.setup_default_session()

    fill(signal.SIGTERM)
    seen = [state()]
    with module_caches_cleared():
        seen.append(state())
        fill(signal.SIGINT)
        seen.append(state())
    seen.append(state())
    assert typed(seen) == [[True, signal.SIGTERM, False, False], [False, None, True, True], [True, signal.SIGINT, False, False],
                           [False, None, True, True]]


# ── boto3 的缺省会话 ──────────────────────────────────────────────────────────

def test_the_default_boto3_session_one_case_built_is_not_left_to_the_next(tmp_path):
    """前一条用例在自己设的凭证下经 `boto3.client()` 建起缺省会话，会话取下了那份凭证：后一条用例开始时没有缺省会话，再经
    `boto3.client()` 建起的缺省会话取不到凭证（测试环境里没有凭证），不是前一条用例的那一份。"""
    cases = '''def test_a_builds_the_default_session(monkeypatch):
    import boto3
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAFROMCASEA")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "s")
    boto3.client("sts", region_name="us-east-1")
    note({"a": boto3.DEFAULT_SESSION.get_credentials().access_key})


def test_b():
    import boto3
    started_without = boto3.DEFAULT_SESSION is None
    boto3.client("sts", region_name="us-east-1")
    note({"b": [started_without, boto3.DEFAULT_SESSION.get_credentials()]})
'''
    assert _probed(tmp_path, cases, _host()) == (0, [{"a": "AKIAFROMCASEA"}, {"b": [True, None]}])


# ── 整份比对失败时的说明 ──────────────────────────────────────────────────────

# 一条必然失败的比较 → 失败说明的整句（两边的简写；第一处不同的路径、哪里不同与两边在那里的值；两边的整份）
_EXPLAINED = {
    "typed-type-differs-deep-inside": (
        'typed({"a": [1, 2]}) == {"a": [1, 2.0]}',
        "assert {'a': [1, 2]} == {'a': [1, 2.0]}\n"
        "  typed 包着的值与期望不相等，第一处不同在 ['a'][1]：类型不同：取回的是 int，期望是 float\n"
        "    取回的：2\n"
        "    期望的：2.0\n"
        "  取回的整份：\n"
        "    {'a': [1, 2]}\n"
        "  期望的整份：\n"
        "    {'a': [1, 2.0]}"),
    "json-doc-matching-object-does-not-hold": (
        'json_doc(\'{"id": "x-1", "n": 2}\\n\') == {"id": matching_text("y-[0-9]"), "n": 2}',
        "assert {'id': 'x-1', 'n': 2} == {'id': <整串匹配 'y-[0-9]' 的字符串>, 'n': 2}\n"
        "  json_doc 读出的值与期望不相等，第一处不同在 ['id']：按要素比的期望判定为不合\n"
        "    取回的：'x-1'\n"
        "    期望的：<整串匹配 'y-[0-9]' 的字符串>\n"
        "  取回的整份：\n"
        "    {'id': 'x-1', 'n': 2}\n"
        "  期望的整份：\n"
        "    {'id': <整串匹配 'y-[0-9]' 的字符串>, 'n': 2}"),
    "json-lines-a-line-missing": (
        'json_lines(\'{"t": 1}\\n\') == [{"t": 1}, {"t": 2}]',
        "assert [{'t': 1}] == [{'t': 1}, {'t': 2}]\n"
        "  json_lines 读出的各行与期望不相等，第一处不同在 [1]：期望里有、取回的值里没有这一项（取回 1 项，期望 2 项）\n"
        "    取回的：（没有）\n"
        "    期望的：{'t': 2}\n"
        "  取回的整份：\n"
        "    [{'t': 1}]\n"
        "  期望的整份：\n"
        "    [{'t': 1}, {'t': 2}]"),
    "typed-key-only-in-the-expectation-written-on-the-left": (
        '{"a": 1, "b": 2} == typed({"a": 1})',
        "assert {'a': 1, 'b': 2} == {'a': 1}\n"
        "  typed 包着的值与期望不相等，第一处不同在 ['b']：期望里有这个键，取回的值里没有\n"
        "    取回的：（没有）\n"
        "    期望的：2\n"
        "  取回的整份：\n"
        "    {'a': 1}\n"
        "  期望的整份：\n"
        "    {'a': 1, 'b': 2}"),
    "typed-named-tuple-field-text-differs-on-a-line": (
        'typed(Exit(0, "one\\ntwo\\n", "")) == Exit(0, "one\\nthree\\n", "")',
        "assert Exit(code=0, out='one\\ntwo\\n', err='') == Exit(code=0, out='one\\nthree\\n', err='')\n"
        "  typed 包着的值与期望不相等，第一处不同在 .out：文字从第 2 行起不同\n"
        "    取回的：'two\\n'\n"
        "    期望的：'three\\n'\n"
        "  取回的整份：\n"
        "    Exit(code=0, out='one\\ntwo\\n', err='')\n"
        "  期望的整份：\n"
        "    Exit(code=0, out='one\\nthree\\n', err='')"),
    "typed-folded-cell-folds-differently": (
        'typed(parse_table(render_table(["引擎", "说明"], [["m", "未定位到 worker。装法：npm i -g x"]], wrap=[1], width=32), '
        'folded=(1,), end="")) == Table(["引擎", "说明"], [["m", "未定位到 worker。装法：npm i -g y"]])',
        "assert Table(header=['引擎', '说明'], rows=[['m'... == Table(header=['引擎', '说明'], rows=[['m'...\n"
        "  typed 包着的值与期望不相等，第一处不同在 .rows[0][1]：折行的格放进宽 21 的列里折出的各行不同\n"
        "    取回的：('未定位到', 'worker。装法：npm i', '-g x')\n"
        "    期望的：('未定位到', 'worker。装法：npm i', '-g y')\n"
        "  取回的整份：\n"
        "    Table(header=['引擎', '说明'], rows=[['m', '未定位到 worker。装法：npm i -g x']])\n"
        "  期望的整份：\n"
        "    Table(header=['引擎', '说明'], rows=[['m', '未定位到 worker。装法：npm i -g y']])"),
    "typed-dataclass-field-differs": (
        "typed(Dir(493, 1)) == Dir(493, 2)",
        "assert Dir(mode=493, mtime_ns=1) == Dir(mode=493, mtime_ns=2)\n"
        "  typed 包着的值与期望不相等，第一处不同在 .mtime_ns：值不同\n"
        "    取回的：1\n"
        "    期望的：2\n"
        "  取回的整份：\n"
        "    Dir(mode=493, mtime_ns=1)\n"
        "  期望的整份：\n"
        "    Dir(mode=493, mtime_ns=2)"),
    "typed-text-without-newlines-differs-from-a-character": (
        'typed("abc") == "abd"',
        "assert 'abc' == 'abd'\n"
        "  typed 包着的值与期望不相等，第一处不同在最外一层：文字从第 3 个字符起不同\n"
        "    取回的：'abc'\n"
        "    期望的：'abd'\n"
        "  取回的整份：\n"
        "    'abc'\n"
        "  期望的整份：\n"
        "    'abd'"),
    # 第 1 行里有 `str.splitlines` 也在那里断开的每一种别的行分隔符，第 2 行里有其中一种：行按 `\n` 数，给出的是第 2 行的整行
    "typed-text-lines-are-counted-by-newlines-only": (
        r'typed("a\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029\rb\nx\x1cy\n") == "a\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029\rb\nx\x1cz\n"',
        r"assert 'a\x0b\x0c\x1c\x1d\x1e\x85\u2028\u202... == 'a\x0b\x0c\x1c\x1d\x1e\x85\u2028\u202..." "\n"
        "  typed 包着的值与期望不相等，第一处不同在最外一层：文字从第 2 行起不同\n"
        r"    取回的：'x\x1cy\n'" "\n"
        r"    期望的：'x\x1cz\n'" "\n"
        "  取回的整份：\n"
        r"    'a\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029\rb\nx\x1cy\n'" "\n"
        "  期望的整份：\n"
        r"    'a\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029\rb\nx\x1cz\n'"),
    "typed-set-members-unmatched-by-exact-type-on-both-sides": (
        "typed({1, 2}) == {1, 2.0, 3}",
        "assert {1, 2} == {1, 2.0, 3}\n"
        "  typed 包着的值与期望不相等，第一处不同在最外一层：集合的成员不同：依次是取回的值多出的、期望里多出的\n"
        "    取回的：[2]\n"
        "    期望的：[2.0, 3]\n"
        "  取回的整份：\n"
        "    {1, 2}\n"
        "  期望的整份：\n"
        "    {1, 2.0, 3}"),
    "typed-float-differs-by-repr": (
        "typed(-0.0) == 0.0",
        "assert -0.0 == 0.0\n"
        "  typed 包着的值与期望不相等，第一处不同在最外一层：浮点数按 repr 比不同\n"
        "    取回的：-0.0\n"
        "    期望的：0.0\n"
        "  取回的整份：\n"
        "    -0.0\n"
        "  期望的整份：\n"
        "    0.0"),
    "typed-key-differs-by-exact-type": (
        'typed({1: "a"}) == {True: "a"}',
        "assert {1: 'a'} == {True: 'a'}\n"
        "  typed 包着的值与期望不相等，第一处不同在 [1] 的键：类型不同：取回的是 int，期望是 bool\n"
        "    取回的：1\n"
        "    期望的：True\n"
        "  取回的整份：\n"
        "    {1: 'a'}\n"
        "  期望的整份：\n"
        "    {True: 'a'}"),
    # 键按取回的值里的先后走：先走到的是只在取回的值里的 'z'，不是两边值不同的 'a'
    "typed-key-only-in-the-actual-value-reached-in-its-key-order": (
        'typed({"z": 0, "a": 1}) == {"a": 2}',
        "assert {'z': 0, 'a': 1} == {'a': 2}\n"
        "  typed 包着的值与期望不相等，第一处不同在 ['z']：取回的值里有这个键，期望里没有\n"
        "    取回的：0\n"
        "    期望的：（没有）\n"
        "  取回的整份：\n"
        "    {'z': 0, 'a': 1}\n"
        "  期望的整份：\n"
        "    {'a': 2}"),
    "typed-an-item-only-in-the-actual-value": (
        "typed([1, 2, 3]) == [1, 2]",
        "assert [1, 2, 3] == [1, 2]\n"
        "  typed 包着的值与期望不相等，第一处不同在 [2]：取回的值多出这一项（取回 3 项，期望 2 项）\n"
        "    取回的：3\n"
        "    期望的：（没有）\n"
        "  取回的整份：\n"
        "    [1, 2, 3]\n"
        "  期望的整份：\n"
        "    [1, 2]"),
    "no-comparison-object-keeps-the-explanation-of-pytest": (
        '{"a": 1} == {"a": 2}',
        "assert {'a': 1} == {'a': 2}\n"
        "  \n"
        "  Differing items:\n"
        "  {'a': 1} != {'a': 2}\n"
        "  Use -v to get more diff"),
}


@pytest.mark.parametrize("case", list(_EXPLAINED))
def test_a_failed_whole_comparison_points_at_the_first_difference(tmp_path, case):
    """一条必然失败的整份比较：`==` 的一边是 `typed`、`json_doc`、`json_lines` 给出的比较对象时，失败说明在两边的简写之后指出第一处
    不同的路径（键、键本身、项、具名元组与数据类的字段）、哪里不同（类型、值、浮点数的 repr、按要素比的判定、多出与缺的项和键、集合
    两边各自配不上的成员、文字从第几行或第几个字符起、折行的格折出的各行）与两边在那里的值，其后是两边的整份；期望写在左边同样认得。
    两边都不是比较对象时是 pytest 自己的说明。"""
    comparison, explained = _EXPLAINED[case]
    cases = f'''from _exits import Dir, Exit, Table, json_doc, json_lines, matching_text, parse_table, typed
from gherkai_runtime.textui import render_table


def test_probe():
    assert {comparison}
'''
    assert _probed(tmp_path, cases, _host()) == (1, [{"when": "call", "raised": ["AssertionError", explained]}])


def _compared_pairs() -> dict:
    """名字 → (取回的值, 期望, 两边按 `typed` 那一层是否相等)：`_exits._same` 的每一种走法各有相等与不相等的值对。"""
    cell = parse_table(render_table(["引擎", "说明"], [["m", "未定位到 worker。装法：npm i -g x"]], wrap=[1], width=32),
                       folded=(1,), end="").rows[0][1]
    nan = float("nan")
    return {
        # 按要素比的期望；折行的格交给它的是格里的文字（确切类型是 str）
        "matching-holds": ("x-1", matching_text("x-[0-9]"), True),
        "matching-does-not-hold": ("x-1", matching_text("y-[0-9]"), False),
        "matching-on-a-folded-cell-holds-for-its-text": (cell, matching_text("(?s)未定位到.*-g x"), True),
        "matching-on-a-folded-cell-does-not-hold": (cell, matching_text("未定位到"), False),
        # 嵌在取回的值里与写成期望的比较对象
        "comparison-object-inside-the-actual-value": ((json_doc('{"a": 1}\n'), json_lines('{"t": 1}\n')), ({"a": 1}, [{"t": 1}]), True),
        "comparison-object-inside-the-actual-value-differs": ((json_doc('{"a": 1}\n'), 1), ({"a": 1.0}, 1), False),
        "comparison-object-as-the-expectation": (1, typed(1), True),
        "comparison-object-as-the-expectation-differs": (1, typed(True), False),
        # 折行的格
        "folded-cell-and-the-text-that-folds-the-same": (cell, "未定位到 worker。装法：npm i -g x", True),
        "folded-cell-and-another-text": (cell, "未定位到 worker。装法：npm i -g y", False),
        "folded-cell-and-itself": (cell, cell, True),
        "folded-cell-and-a-number": (cell, 5, False),
        # 确切类型
        "bool-and-int": (True, 1, False),
        "int-and-float": (1, 1.0, False),
        "none-and-false": (None, False, False),
        "named-tuple-and-tuple": (Exit(0, "a", ""), (0, "a", ""), False),
        "dict-subclass-and-dict": (collections.OrderedDict(a=1), {"a": 1}, False),
        # 数据类
        "dataclass-same-fields": (Dir(493, 1), Dir(493, 1), True),
        "dataclass-field-differs": (Dir(493, 1), Dir(493, 2), False),
        "dataclass-field-differs-by-type": (File(b"x", True), File(b"x", 1), False),
        # 字典
        "dict-keys-in-another-order": ({"a": 1, "b": 2}, {"b": 2, "a": 1}, True),
        "dict-key-only-in-the-actual-value": ({"a": 1, "b": 2}, {"a": 1}, False),
        "dict-key-only-in-the-expectation": ({"a": 1}, {"a": 1, "b": 2}, False),
        "dict-key-int-and-float": ({1: "a"}, {1.0: "a"}, False),
        "dict-key-int-and-bool": ({1: "a"}, {True: "a"}, False),
        "dict-value-deep-inside-differs-by-type": ({"a": [1]}, {"a": [1.0]}, False),
        # 列表、元组与具名元组
        "list-same-items": ([1, [2]], [1, [2]], True),
        "list-item-only-in-the-actual-value": ([1, 2, 3], [1, 2], False),
        "list-item-only-in-the-expectation": ([1], [1, 2], False),
        "tuple-same-items": ((1, "a"), (1, "a"), True),
        "named-tuple-same-fields": (Exit(0, "a\n", ""), Exit(0, "a\n", ""), True),
        "named-tuple-field-differs": (Exit(0, "a\n", ""), Exit(0, "b\n", ""), False),
        # 集合
        "set-same-members": ({1, 2}, {2, 1}, True),
        "set-member-int-and-float": ({1, 2}, {1, 2.0}, False),
        "set-member-tuple-differs-by-type-inside": ({(1, 2)}, {(1, 2.0)}, False),
        "set-member-only-in-the-expectation": ({1, 2}, {1, 2, 3}, False),
        "set-member-only-in-the-actual-value": ({1, 2, 3}, {1, 2}, False),
        "frozenset-and-set": (frozenset({1}), {1}, False),
        "set-with-the-same-nan": ({nan}, {nan}, True),
        "set-with-another-nan": ({nan}, {float("nan")}, False),
        # 浮点数
        "nan-and-another-nan": (nan, float("nan"), True),
        "minus-zero-and-zero": (-0.0, 0.0, False),
        "float-sum-and-the-nearest-literal": (0.1 + 0.2, 0.3, False),
        "float-same": (1.5, 1.5, True),
        # 文字
        "text-same-lines": ("a\nb\n", "a\nb\n", True),
        "text-a-line-differs": ("a\nb\n", "a\nc\n", False),
        "text-carriage-return-before-the-newline": ("a\r\nb", "a\nb", False),
        "text-a-character-differs": ("abc", "abd", False),
        "text-one-is-a-prefix-of-the-other": ("ab", "abc", False),
        # 别的值：类型相同之后按 `==`
        "decimals-equal-by-value": (Decimal("1.0"), Decimal("1.00"), True),
        "decimals-differ": (Decimal("1"), Decimal("2"), False),
        "none-and-none": (None, None, True),
    }


def test_the_first_difference_is_given_exactly_when_the_whole_comparison_fails():
    """`_exits._same` 的每一种走法各有相等与不相等的值对：`typed(取回的值) == 期望` 的判定是写出的那一个，第一处不同的说明恰在不相等时
    给出、相等时为 None，钩子与比较按同一套规则判定。"""
    pairs = _compared_pairs()
    got = {name: (typed(actual) == expected, first_difference_explained(typed(actual), expected) is None)
           for name, (actual, expected, _) in pairs.items()}
    assert typed(got) == {name: (equal, equal) for name, (_, _, equal) in pairs.items()}


@pytest.mark.parametrize("package_tests", ["cli/tests", "core/tests", "runtime/tests", "deploy_aws/tests", "engines/novaact/tests"])
def test_every_package_runs_its_cases_with_the_interpreter_default_sigint_and_explains_a_whole_comparison(tmp_path, package_tests):
    """各包的测试目录下，会话以忽略 SIGINT 与 SIGTERM 的处置启动：用例开始时 SIGINT 是解释器的缺省处置；用例里一条按确切类型比的比较
    不相等，失败说明指出第一处不同。"""
    cases = _DISPOSITION + '''from _exits import typed


def test_probe():
    note({"sigint": disposition(signal.getsignal(signal.SIGINT))})
    assert typed([1, True]) == [1, 1]
'''
    assert _probed(tmp_path, cases, _host(), conftests=package_tests, interrupts_ignored=True) == (1, [
        {"sigint": "default_int_handler"},
        {"when": "call", "raised": ["AssertionError", (
            "assert [1, True] == [1, 1]\n"
            "  typed 包着的值与期望不相等，第一处不同在 [1]：类型不同：取回的是 bool，期望是 int\n"
            "    取回的：True\n"
            "    期望的：1\n"
            "  取回的整份：\n"
            "    [1, True]\n"
            "  期望的整份：\n"
            "    [1, 1]")]}])
