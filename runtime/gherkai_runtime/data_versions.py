"""数据版本（ADR 0037 决策 7）在 runtime 的一处：本方的三个值，读后端记下的值，逐对比较，拼比不上时的说明与 doctor 的数据版本一行。

三个号各管一条边界，常量各在自己管的那一层：run 记录格式版本 `serialize.RUN_RECORD_FORMAT_VERSION` 与 worker 协议版本
`wire.WORKER_PROTOCOL_VERSION` 在 core，云端后端接口版本 `names.BACKEND_INTERFACE_VERSION` 在 runtime 的命名真源。这里把三者合成
本方的一组值，键是数据版本参数里的三个键（`names.DATA_VERSIONS_FIELDS`）：stack 写数据版本参数要取它（参数的值与后端代码认的值由此
出自同一组已安装的包，ADR 0037 决策 6「数据版本参数」条），各入口拿后端的值比较时，本方一侧也要取它。

拿后端的值比的各入口都经这里（同一决策「各入口比什么」首段）：`read_backend_data_versions` 读参数、分出三种读数与读取失败（「后端的
三个值怎样读」），`compare_data_versions` 逐对比较、给出结构化的不合项，判断只看不合项；说明由下面几个函数另拼，只描述读到的与比出的，
不按方向说该升哪一边、不拼命令（总则 4）。版本戳在有一项比不上时、以及要显示后端发行版本时（doctor、list-workers 的表头、deploy 的
数据版本表）另读一次（`read_backend_release`，「版本戳另读」），结论与退出码不随它的读数变。deploy 的数据版本表（`deploy_report`）
与 cdk 之后比不上时的一句（`deploy_after_cdk_message`）同样在这里拼；数未结束的 run 与默认不继续的结尾是部署命令自己的事，在 provider
里接上。

两个读函数在调用时才取 compose 的 SSM 句柄钩子与错误分类：stack 合成时只要本方的三个值，不必为此装入 compose。
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum

from gherkai_core.data_versions import DATA_VERSIONS_MUST_MATCH, UNKNOWN_RELEASE_TEXT, gherkai_release
from gherkai_core.serialize import RUN_RECORD_FORMAT_VERSION
from gherkai_core.wire import WORKER_PROTOCOL_VERSION, read_record_json

from gherkai_runtime import names

# 数据版本参数读不懂时，说明里带上的原值至多这么多字节（ADR 0037 决策 7「后端的三个值怎样读」），截在字符边界
UNREADABLE_EXCERPT_BYTES = 200


def local_data_versions() -> dict[str, int]:
    """本方（已安装的这一组包）的三个数据版本：键是 `names.DATA_VERSIONS_FIELDS` 里的三个键、按那里的次序，值是三个常量。"""
    return {
        names.RUN_RECORD_FORMAT_FIELD: RUN_RECORD_FORMAT_VERSION,
        names.WORKER_PROTOCOL_FIELD: WORKER_PROTOCOL_VERSION,
        names.BACKEND_INTERFACE_FIELD: names.BACKEND_INTERFACE_VERSION,
    }


# ============================================================================
# 读后端记下的数据版本
# ============================================================================

@dataclass(frozen=True)
class BackendDataVersions:
    """一次读数据版本参数（`ssm_path(prefix, DATA_VERSIONS_KEY)`）得到的结果，读取失败不在其内（抛 `DataVersionsReadError`）。

    三种读数：参数存在且内容合法，`values` 是三个值；参数不存在（没有记下），`found` 为假；参数存在而内容读不懂，`values` 为 None，
    `excerpt` 是原值的前 `UNREADABLE_EXCERPT_BYTES` 个字节。后两种后端一侧都算无值，与任何值都不相等（总则 1）。`region` 是读它的
    区域，说明里点名。"""

    prefix: str
    region: str | None
    found: bool
    values: Mapping[str, int] | None = None
    excerpt: str | None = None

    @property
    def path(self) -> str:
        """参数的完整路径（含前缀）。"""
        return names.ssm_path(self.prefix, names.DATA_VERSIONS_KEY)


class DataVersionsReadError(Exception):
    """读数据版本参数本身失败（凭证、权限、网络一类）：既不当作比不上，也不当作比得上，调用方以退出码 2 结束、把这一句交给使用者。

    处理办法一并点名前缀：凭证的 `ssm:GetParameter` 只授在部署的那个前缀之下时（ADR 0033「编排进程角色」），前缀写错可能也落在这里，
    而不是参数不存在。`fact` 是不带处理办法的那半句：`deploy` 在 cdk 之后读取失败时，接的是部署四步共用的收尾句（ADR 0038「四步的
    失败语义」），不接这里的处理办法。"""

    def __init__(self, *, path: str, region: str | None, error: BaseException) -> None:
        where = f"在区域 {region} " if region else "没有指定区域，"
        self.fact = f"{where}读取 {path}（这个后端记下的数据版本）失败：{error}。"
        super().__init__(f"{self.fact}请核对前缀、凭证、权限与区域后重新执行。")
        self.path, self.region, self.error = path, region, error


def parse_data_versions(raw: str) -> dict[str, int] | None:
    """数据版本参数的原值 → 三个值，键按 `names.DATA_VERSIONS_FIELDS` 的次序；读不懂时为 None。

    读不懂：不是 JSON 对象（文本按标准 JSON 读，`wire.read_record_json`：有 NaN 一类字面量的，含在被后一个重复键盖掉的值里，同样
    读不懂）；键集不恰为那三个（多一个或少一个都算：以后加一个维度时，持旧版本的读方按读不懂结束，不忽略新键照判三项相同）；某个值
    不是正整数（布尔值、带小数点的数都不算）。"""
    try:
        doc = read_record_json(raw)
    except ValueError:
        return None
    if not isinstance(doc, dict) or set(doc) != set(names.DATA_VERSIONS_FIELDS):
        return None
    if not all(type(v) is int and v >= 1 for v in doc.values()):
        return None
    return {field: doc[field] for field in names.DATA_VERSIONS_FIELDS}


def _excerpt(raw: str) -> str:
    return raw.encode("utf-8")[:UNREADABLE_EXCERPT_BYTES].decode("utf-8", errors="ignore")


def read_backend_data_versions(*, prefix: str, region: str | None, profile: str | None = None,
                               ssm=None) -> BackendDataVersions:
    """读后端记下的数据版本（`ssm:GetParameter` 一次，ADR 0037 决策 7「后端的三个值怎样读」）。

    `ParameterNotFound` 是没有记下；读到的值按 `parse_data_versions` 判读，读不懂时留下原值的前一段；其余 AWS 错误（含建 client
    时就得到的，如没有可用的区域、profile 不存在）抛 `DataVersionsReadError`（点名参数与区域）。原值不去空白、不把任何内容当作参数
    不存在：读到什么就按什么判。缺 boto3 时的 `ImportError` 与 AWS 错误之外的异常原样抛出：先按异常类型认出 AWS 错误，再按错误码
    分流，不是 botocore 的异常即使带着同样形态的错误码也不当作没有记下。ssm client 可由调用方给出（已有句柄的部署命令），未给时经
    compose 的 `_make_ssm_client` 钩子建，与读别的后端参数同一条会话与区域的解析。
    """
    from gherkai_runtime import compose

    path = names.ssm_path(prefix, names.DATA_VERSIONS_KEY)
    try:
        if ssm is None:
            ssm = compose._make_ssm_client(region=region, profile=profile)
        raw = ssm.get_parameter(Name=path)["Parameter"]["Value"]
    except Exception as e:
        if not compose.is_botocore_error(e):
            raise
        if compose._aws_error_code(e) == "ParameterNotFound":
            return BackendDataVersions(prefix=prefix, region=region, found=False)
        raise DataVersionsReadError(path=path, region=region, error=e) from e
    values = parse_data_versions(raw)
    if values is None:
        return BackendDataVersions(prefix=prefix, region=region, found=True, excerpt=_excerpt(raw))
    return BackendDataVersions(prefix=prefix, region=region, found=True, values=values)


# ============================================================================
# 逐对比较
# ============================================================================

@dataclass(frozen=True)
class DataVersionMismatch:
    """一个比不上的号：`field` 是 `names.DATA_VERSIONS_FIELDS` 里的一个键，`local` 是本方的值，`backend` 是后端的值（后端无值时为 None）。"""

    field: str
    local: int
    backend: int | None


@dataclass(frozen=True)
class DataVersionsComparison:
    """本方的三个值与一次读数逐对比较的结果。`mismatches` 按 `names.DATA_VERSIONS_FIELDS` 的次序列出比不上的号，后端无值时三个都在；
    读到的三个值在 `backend.values` 里（部署命令的表要列全三行，云端提交记下后端的协议版本）。"""

    local: Mapping[str, int]
    backend: BackendDataVersions
    mismatches: tuple[DataVersionMismatch, ...]

    def mismatch(self, field: str) -> DataVersionMismatch | None:
        """`field` 这个号比不上时给出它，比得上时为 None。"""
        return next((m for m in self.mismatches if m.field == field), None)


def compare_data_versions(backend: BackendDataVersions) -> DataVersionsComparison:
    """拿本方的三个值（`local_data_versions`）与一次读数逐对比较：只比是否相等，不比大小、不分方向（总则 1）。"""
    local = local_data_versions()
    got = backend.values or {}
    mismatches = tuple(DataVersionMismatch(field=f, local=local[f], backend=got.get(f))
                       for f in names.DATA_VERSIONS_FIELDS if got.get(f) != local[f])
    return DataVersionsComparison(local=local, backend=backend, mismatches=mismatches)


def compare_with_backend(*, prefix: str, region: str | None, profile: str | None = None,
                         ssm=None) -> DataVersionsComparison:
    """读一次后端记下的数据版本并与本方比较；读取失败抛 `DataVersionsReadError`（见 `read_backend_data_versions`）。"""
    return compare_data_versions(read_backend_data_versions(prefix=prefix, region=region, profile=profile, ssm=ssm))


# ============================================================================
# 版本戳另读
# ============================================================================

class ReleaseRecord(Enum):
    """后端版本戳的三种读取结果（ADR 0037 决策 7「版本戳另读」），三个不同的事实，说明里各写各的一句。"""

    RECORDED = "recorded"          # 读到了记下的值
    NOT_RECORDED = "not_recorded"  # 参数不存在：后端没有记下发行版本
    READ_FAILED = "read_failed"    # 其余 AWS 错误：没有证据表明参数存在，不写成记下了而读不出


@dataclass(frozen=True)
class BackendRelease:
    """一次读后端版本戳（`ssm_path(prefix, BACKEND_VERSION_KEY)`）的结果：读到值时 `value` 是它，读取出错时 `error` 是原错误的文字。"""

    record: ReleaseRecord
    value: str | None = None
    error: str | None = None

    @property
    def shown(self) -> str | None:
        """读到的值在说明里的写法：部署时取不到发行版本而写下的 `names.UNKNOWN_RELEASE_VERSION` 写成「未知」（决策 6「版本戳」），
        别的值原样；没有读到值时为 None。"""
        if self.record is not ReleaseRecord.RECORDED:
            return None
        return UNKNOWN_RELEASE_TEXT if self.value == names.UNKNOWN_RELEASE_VERSION else self.value


def read_backend_release(*, prefix: str, region: str | None, profile: str | None = None, ssm=None) -> BackendRelease:
    """读后端版本戳，给出三种读取结果之一；AWS 错误不抛（读取出错是三种结果之一），别的异常原样抛出，异常类型与错误码的先后同
    `read_backend_data_versions`。只在要放进说明或要显示后端发行版本时调用：它只作事实，不参与任何判断。ssm client 的来源同
    `read_backend_data_versions`。"""
    from gherkai_runtime import compose

    try:
        if ssm is None:
            ssm = compose._make_ssm_client(region=region, profile=profile)
        value = ssm.get_parameter(Name=names.ssm_path(prefix, names.BACKEND_VERSION_KEY))["Parameter"]["Value"]
    except Exception as e:
        if not compose.is_botocore_error(e):
            raise
        if compose._aws_error_code(e) == "ParameterNotFound":
            return BackendRelease(ReleaseRecord.NOT_RECORDED)
        return BackendRelease(ReleaseRecord.READ_FAILED, error=str(e))
    return BackendRelease(ReleaseRecord.RECORDED, value=value)


def backend_release_fact(release: BackendRelease) -> str:
    """单独显示后端发行版本时的写法（list-workers 的表头）：三种读取结果各一句，与说明括号里的那一段相同。调用方已读到后端记下的
    数据版本，版本戳不存在写「后端没有记下发行版本」。"""
    return _release_clause(release)


# ============================================================================
# 比不上时的说明（ADR 0037 决策 7「说明的要点」表）：末尾带固定话，一条说明里只出现一次
# ============================================================================

def _release_clause(release: BackendRelease, *, data_versions_found: bool = True) -> str:
    """括号里讲后端发行版本的那一段。数据版本参数也不存在时，版本戳不存在写「这个前缀与区域下也没有记下发行版本」：那时不预设这里
    部署过后端（「说明的要点」表「读不到数据版本」一行）。"""
    if release.record is ReleaseRecord.RECORDED:
        return f"后端记下的发行版本：{release.shown}"
    if release.record is ReleaseRecord.NOT_RECORDED:
        return "后端没有记下发行版本" if data_versions_found else "这个前缀与区域下也没有记下发行版本"
    return f"未能读取后端记下的发行版本：{release.error}"


def interface_problem_message(comparison: DataVersionsComparison, *, cli_version: str | None,
                              release: BackendRelease) -> str:
    """云端命令开头接口版本没有比上时的一句：读不到数据版本、读不懂与接口版本不同三种各一句。`cli_version` 是命令行工具自己的发行
    版本，由调用点传入，取不到时为 None（写「未知」）。接口版本比得上时调用是调用方的缺陷，抛 ValueError。"""
    backend = comparison.backend
    if not backend.found:
        return (f"在区域 {backend.region} 的 {backend.path} 读不到这个后端记下的数据版本"
                f"（{_release_clause(release, data_versions_found=False)}）。"
                f"本机 {gherkai_release(cli_version, '的云端后端接口版本是')} "
                f"{comparison.local[names.BACKEND_INTERFACE_FIELD]}。{DATA_VERSIONS_MUST_MATCH}")
    if backend.values is None:
        return (f"{backend.path} 的内容读不懂：{backend.excerpt}（{_release_clause(release)}；本机 {gherkai_release(cli_version)}）。"
                f"{DATA_VERSIONS_MUST_MATCH}")
    mismatch = comparison.mismatch(names.BACKEND_INTERFACE_FIELD)
    if mismatch is None:
        raise ValueError("云端后端接口版本相同，没有要说明的不合")
    return (f"本机 {gherkai_release(cli_version, '与这个云端后端')}（前缀 {backend.prefix}，区域 {backend.region}）的云端后端"
            f"接口版本不同：本机 {mismatch.local}，后端记下的是 {mismatch.backend}（{_release_clause(release)}）。"
            f"没有读写这个后端的任何 run 记录。{DATA_VERSIONS_MUST_MATCH}")


# 接口版本相同之后，命令行工具自己的值与后端的另比一项时，说明里的主语（接在「本机 gherkai <发行版本>」之后）
_CLI_SIDE_SUBJECTS = {
    names.RUN_RECORD_FORMAT_FIELD: "写出的 run 记录格式版本",
    names.WORKER_PROTOCOL_FIELD: "的 worker 协议版本",
}


def _cli_side_message(mismatch: DataVersionMismatch, *, cli_version: str | None, release: BackendRelease,
                      outcome: str) -> str:
    """「本机 gherkai X <号>是 A，这个后端记下的是 B（后端记下的发行版本：V）。<没有做的事>」加固定话。"""
    return (f"本机 {gherkai_release(cli_version, _CLI_SIDE_SUBJECTS[mismatch.field])}是 {mismatch.local}，"
            f"这个后端记下的是 {mismatch.backend}（{_release_clause(release)}）。{outcome}{DATA_VERSIONS_MUST_MATCH}")


def submit_mismatch_message(mismatch: DataVersionMismatch, *, cli_version: str | None, release: BackendRelease) -> str:
    """云端 submit 在接口版本相同之后，记录格式版本或命令行工具自己的 worker 协议版本与后端不同时的一句。别的号抛 ValueError。"""
    if mismatch.field not in _CLI_SIDE_SUBJECTS:
        raise ValueError(f"云端提交另比的只有记录格式版本与协议版本，不说明 {mismatch.field}")
    return _cli_side_message(mismatch, cli_version=cli_version, release=release, outcome="没有写下任何记录。")


def push_mismatch_message(mismatch: DataVersionMismatch, *, cli_version: str | None, release: BackendRelease) -> str:
    """push-worker 在接口版本相同之后，命令行工具自己的 worker 协议版本与后端不同时的一句（「说明的要点」表「推送：协议版本不同」
    一行的前一句）。别的号抛 ValueError。"""
    if mismatch.field != names.WORKER_PROTOCOL_FIELD:
        raise ValueError(f"推送另比的只有命令行工具的协议版本，不说明 {mismatch.field}")
    return _cli_side_message(mismatch, cli_version=cli_version, release=release, outcome="没有推送这个镜像。")


def push_image_mismatch_message(*, image: str, image_version: str, cli_version: str | None, local: int,
                                backend: int | None) -> str:
    """镜像的协议版本标注与命令行工具的不同时的一句（「说明的要点」表「推送：协议版本不同」一行的后一句）：推送与部署的基础镜像同步
    读的是打好 tag 的目标引用，deploy 在 cdk 之前核基础镜像同步的前提时读的是拉下来的基础镜像。写镜像、命令行工具与后端三方的值，
    末尾加固定话。`image` 是使用者给的本地引用（部署同步时是拉下来的基础镜像），`image_version` 是镜像的协议版本标注的十进制写法
    （调用方截取原值的前一段，不做整数转换），`local` 是命令行工具自己的值，`backend` 是这条命令开头那一次读到的后端的值；推送与 cdk
    之后的同步走到这里时开头已比过命令行工具与后端，两者相同，后端一侧写「也是」。deploy 在 cdk 之前核基础镜像时后端的值与本次的不同；
    后端没有记下或读不懂数据版本时没有值（None），不写后端一侧，后端的情形由同一次输出里的数据版本表陈述。"""
    side = "" if backend is None else f"，这个后端记下的{'也' if backend == local else ''}是 {backend}"
    return (f"镜像 {image} 的 worker 协议版本是 {image_version}，本机 {gherkai_release(cli_version, '是')} {local}{side}。"
            f"没有推送这个镜像。{DATA_VERSIONS_MUST_MATCH}")


def variant_image_mismatch(resolution, *, backend: int, release: BackendRelease | None = None) -> str:
    """所选变体在一个引擎上的镜像的 worker 协议版本与后端不同时的那一段事实（不含句号）：哪个变体、哪个引擎、镜像与后端两边的值，括号里
    是后端记下的发行版本（给了 `release` 时）与这个镜像推送的时刻。`resolution` 是变体解析给出的 `compose.WorkerResolution`，推送时刻
    取自同一次读到的对应关系记录：带时区的时刻换算到本机时区；没有记下时照实说；记下的不是带时区的时刻时原样引出、不换算。云端提交的说明经
    `submit_image_mismatch_message` 用它；doctor 的逐引擎行照常往下，直接用它、不带发行版本（`backend.data_versions` 一行已列出两边的
    发行版本），也不加固定话（总则 4）。"""
    # 记下的推送时刻分哪一种只在 `read_pushed_at` 判断，与 list-workers 的推送时间一列同一条规则、同一种写法（本机时区）
    from gherkai_runtime.compose import read_pushed_at

    recorded = read_pushed_at(resolution.pushed_at)
    if recorded is None:
        pushed = "没有记下这个镜像的推送时刻"
    elif recorded.local:
        pushed = f"这个镜像推送于 {recorded.text}"
    else:
        pushed = f"记下的这个镜像的推送时刻是「{recorded.text}」"
    clauses = [pushed] if release is None else [_release_clause(release), pushed]
    return (f"变体 {resolution.variant} 在 {resolution.engine} 上的镜像的 worker 协议版本是 "
            f"{resolution.worker_protocol_version}，后端记下的是 {backend}（{'；'.join(clauses)}）")


def submit_image_mismatch_message(resolutions, *, backend: int, release: BackendRelease) -> str:
    """云端 submit 在变体解析之后，所选变体在用到的引擎上的镜像的 worker 协议版本与后端不同时的说明（「说明的要点」表「提交：镜像的
    协议版本不同」一行）：`resolutions` 是协议版本不同的那几个引擎的解析结果，每个一行、按给出的次序；「没有写下任何记录。」与固定话
    接在最后一行末尾，只出现一次。`backend` 是命令开头那一次读到的后端的协议版本，`release` 是另读一次的版本戳。"""
    lines = [f"{variant_image_mismatch(r, backend=backend, release=release)}。" for r in resolutions]
    if not lines:
        raise ValueError("没有协议版本不同的镜像，没有要说明的不合")
    lines[-1] += f"没有写下任何记录。{DATA_VERSIONS_MUST_MATCH}"
    return "\n".join(lines)


# ============================================================================
# doctor 的数据版本一行（ADR 0041 决策四、ADR 0037 决策 7「各入口比什么」的 doctor 一段）：命令照常往下，不加固定话
# ============================================================================

# 三个号在说明里的名字，按 `names.DATA_VERSIONS_FIELDS` 的键
DATA_VERSION_LABELS = {
    names.RUN_RECORD_FORMAT_FIELD: "run 记录格式版本",
    names.WORKER_PROTOCOL_FIELD: "worker 协议版本",
    names.BACKEND_INTERFACE_FIELD: "云端后端接口版本",
}


def _backend_side(backend: BackendDataVersions, field: str) -> str:
    """一对值里后端的那一半：读到值时是它，参数不存在写「未记下」，读到了而读不懂写「读不懂」（同 deploy 的数据版本表）。"""
    if not backend.found:
        return "后端未记下"
    if backend.values is None:
        return "后端读不懂"
    return f"后端 {backend.values[field]}"


def doctor_detail(comparison: DataVersionsComparison, *, cli_version: str | None, release: BackendRelease) -> str:
    """doctor 的 `backend.data_versions` 一行的说明：先陈述比的结果（都相同、哪几个号不同、读不到、读不懂），再逐号列出后端与本机的
    一对值，括号里是两边的发行版本。这一行比不上时 doctor 照常往下（其后的云端各行记为未查），所以不加固定话（总则 4）；读参数本身
    失败不经这里，调用方给 `DataVersionsReadError` 的那一句。"""
    backend = comparison.backend
    if not backend.found:
        lead = f"在区域 {backend.region} 的 {backend.path} 读不到这个后端记下的数据版本"
    elif backend.values is None:
        lead = f"{backend.path} 的内容读不懂：{backend.excerpt}"
    elif comparison.mismatches:
        lead = "、".join(DATA_VERSION_LABELS[m.field] for m in comparison.mismatches) + "与后端不同"
    else:
        lead = "本机与后端的数据版本都相同"
    pairs = "；".join(f"{DATA_VERSION_LABELS[field]} {_backend_side(backend, field)}、本机 {comparison.local[field]}"
                     for field in names.DATA_VERSIONS_FIELDS)
    return (f"{lead}。{pairs}（{_release_clause(release, data_versions_found=backend.found)}；"
            f"本机 {gherkai_release(cli_version)}）")


# ============================================================================
# deploy 的数据版本表与 cdk 之后比不上时的一句（ADR 0037 决策 7「`deploy` 入口的检查」）。两处的 stack 都已在，后端一侧的版本戳不存在
# 时写「后端没有记下发行版本」，不用「读不到数据版本」那一行里不预设部署过后端的写法。`cli_version` 是这次部署的发行版本，取不到时
# 为 None（写「未知」）。
# ============================================================================

# 数据版本表里后端一侧没有值时的两种写法（参数不存在、读到了而读不懂），与 doctor 一行里的「后端未记下」「后端读不懂」同义
_TABLE_NOT_RECORDED = "未记下"
_TABLE_UNREADABLE = "读不懂"


def _backend_cell(backend: BackendDataVersions, field: str) -> str:
    if not backend.found:
        return _TABLE_NOT_RECORDED
    if backend.values is None:
        return _TABLE_UNREADABLE
    return str(backend.values[field])


def deploy_report(comparison: DataVersionsComparison, *, cli_version: str | None, release: BackendRelease) -> str:
    """deploy 入口的检查（与 `deploy --diff`）在有不同时输出的开头：一句表头（两边的发行版本），三行表格（每个号在后端的值与本次的
    值，相同的号也列），后端没有记下或读不懂时另一句（读不懂的那一句带原值的前一段）。之后的事实句与结尾由调用方接上。只陈述读到的
    值与本次的值，不加固定话：这里是命令照常往下的信息（总则 4）。表头只在后端读得出值时说两边的不同；没有记下或读不懂时只作表的
    标题，不说后端记下了数据版本，由表后那一句陈述后端的情形。三个号都相同时调用是调用方的缺陷，抛 ValueError。"""
    from gherkai_runtime.textui import render_table

    if not comparison.mismatches:
        raise ValueError("数据版本都相同，deploy 不输出数据版本表")
    backend = comparison.backend
    lead = "后端记下的数据版本与本次的不同" if backend.values is not None else "后端与本次的数据版本"
    lines = [f"{lead}（{_release_clause(release)}，本次是 {gherkai_release(cli_version)}）：",
             render_table(("数据版本", "后端", "本次"),
                          [(DATA_VERSION_LABELS[f], _backend_cell(backend, f), str(comparison.local[f]))
                           for f in names.DATA_VERSIONS_FIELDS])]
    if not backend.found:
        lines.append("这个后端没有记下数据版本。")
    elif backend.values is None:
        lines.append(f"这个后端记下的数据版本读不懂：{backend.excerpt}")
    return "\n".join(lines)


def deploy_after_cdk_message(comparison: DataVersionsComparison, *, cli_version: str | None,
                             release: BackendRelease) -> str:
    """deploy 在 cdk 之后的三步开头重读数据版本、与本次的值比不上时的一句（「说明的要点」表「`deploy` 在 cdk 之后比不上」一行）：
    stack 已生效，逐个列出比不上的号在后端与本次的值，括号里是两边的发行版本，再说后三步都没有做，末尾加固定话。不给重新执行
    `gherkai deploy` 的提示：比不上的常见原因是另一位部署方刚部署了别的版本，提示重新执行会引导覆盖对方的部署（ADR 0038「四步的
    失败语义」）。三个号都相同时调用是调用方的缺陷，抛 ValueError。"""
    if not comparison.mismatches:
        raise ValueError("数据版本都相同，没有要说明的不合")
    backend = comparison.backend
    if not backend.found:
        lead = f"在区域 {backend.region} 的 {backend.path} 读不到后端现在记下的数据版本"
    elif backend.values is None:
        lead = f"后端现在记下的数据版本读不懂（{backend.path} 的内容：{backend.excerpt}）"
    else:
        lead = "后端现在记下的数据版本与本次部署的不同"
    pairs = "；".join(f"{DATA_VERSION_LABELS[m.field]} {_backend_side(backend, m.field)} · 本次 {m.local}"
                      for m in comparison.mismatches)
    return (f"本次部署的 stack 已生效，{lead}：{pairs}（{_release_clause(release)}，本次是 {gherkai_release(cli_version)}）。"
            f"本次没有同步基础镜像、没有初始化默认指针、没有重派生既有变体。{DATA_VERSIONS_MUST_MATCH}")
