"""ArtifactUploader 单测（ADR 0029 第一期）：整目录上传 + 删本地 + reportRef 报 s3://，无落点 env 时 no-op 报 file://。

mock boto3 client（不连真 AWS、不加 moto 依赖）。重点护 ADR 0029：
- **key 镜像本地 run 树** + **ref 与上传 key 逐字一致**（否则 index 链接断）。
- **两级时机**：to_report_ref 实时传（不删）；flush_and_cleanup scope 末传剩余（跳过已传）+ 全成功才删整目录。
- **整目录传，不按文件挑**（抗 SDK 升级）：flush walk 整目录，log/.json 一并传。
- **失败护栏**：reportRef 实时传失败抛（可观测）；剩余 flush 失败吞掉但整目录不删；全成功才 rmtree。
- **no-op**：无 ARTIFACT_S3_BUCKET → 报 file://、不上传、不删。
- **后台队列**（ADR 0042 决策一）：enqueue 的 key 与 `ref_for` 先算的 URI 逐字一致（否则 evidence 里的截图 URI
  悬空）、FIFO、失败重试一次后一行日志放弃、成功让 flush 跳过、drain 有界（超时返 False，剩下的交给 flush）。
"""
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

from gherkai_worker_novaact.lib.artifact_upload import ArtifactUploader

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "cli" / "tests"))
from _exits import CallExit, Dir, File, Raised, call_exit, outcome, tree, typed  # noqa: E402


class _Calls(list):
    """upload_file 调用记录：list 元素是 (local, bucket, key)，`extra_by_key` 另记 ExtraArgs。"""

    def __init__(self) -> None:
        super().__init__()
        self.extra_by_key: dict = {}

        self.config_by_key = {}


def _uploader_with_mock(bucket, prefix, run_dir, *, fail_keys=(), fail_times=None, delay_s=0.0):
    """造 uploader + 塞 mock s3 client（记录 upload_file 调用）。

    `fail_keys`：该 key 每次都抛（永久失败）。`fail_times`：{key: 前 N 次抛}（测「重试一次即成」）。
    `delay_s`：每次上传睡这么久（测 drain 的有界性——队列在途时 drain 应超时返 False）。
    """
    u = ArtifactUploader(bucket=bucket, prefix=prefix, run_dir=Path(run_dir))
    client = MagicMock()
    calls = _Calls()
    left = dict(fail_times or {})

    def _upload(local, bkt, key, ExtraArgs=None, Config=None):  # noqa: N803  boto3 的形参名就是驼峰
        calls.append((local, bkt, key))
        calls.extra_by_key[key] = ExtraArgs
        calls.config_by_key[key] = Config
        if delay_s:
            time.sleep(delay_s)
        if key in fail_keys:
            raise RuntimeError(f"s3 fail: {key}")
        if left.get(key):
            left[key] -= 1
            raise RuntimeError(f"s3 flaky: {key}")

    client.upload_file.side_effect = _upload
    u._client = client
    return u, calls


# ---- no-op（无落点 env）：报 file://、不上传、不删、flush 是 no-op ----
def test_noop_reports_file_uri_and_no_delete(tmp_path):
    f = tmp_path / "nova-trajectories" / "sess" / "act_0.html"
    f.parent.mkdir(parents=True); f.write_text("html")
    u = ArtifactUploader(bucket=None, prefix="reports/rid/", run_dir=tmp_path)
    assert typed((u.enabled, u.to_report_ref(str(f)))) == (False, f"file://{f}")  # 裸 abspath、不 resolve
    u.flush_and_cleanup(tmp_path / "nova-trajectories")
    # no-op 不碰本地
    assert typed(tree(tmp_path)) == {".": Dir(), "nova-trajectories": Dir(), "nova-trajectories/sess": Dir(),
                              "nova-trajectories/sess/act_0.html": File(b"html")}


def test_noop_preserves_bare_path_no_symlink_resolve():
    u = ArtifactUploader(bucket=None, prefix="", run_dir=None)
    assert u.to_report_ref("/tmp/foo/bar.html") == "file:///tmp/foo/bar.html"


# ---- to_report_ref：实时传（不删）、key 镜像 run 树、ref 逐字一致 ----
def test_report_ref_uploads_realtime_key_mirrors_tree_no_delete(tmp_path):
    run_dir = tmp_path / "reports" / "rid"
    art = run_dir / "nova-trajectories" / "sess"
    art.mkdir(parents=True)
    f = art / "act_0.html"; f.write_text("traj")
    u, calls = _uploader_with_mock("bkt", "reports/rid/", run_dir)
    ref = u.to_report_ref(str(f))
    expected_key = "reports/rid/nova-trajectories/sess/act_0.html"
    assert typed(list(calls)) == [(str(f), "bkt", expected_key)]           # 实时传、key 镜像 run 树
    assert typed(ref) == f"s3://bkt/{expected_key}"                  # ref 与 key 逐字一致（0029 主验）
    # 实时传**不删**（留到 flush 整目录删）
    assert typed(tree(run_dir)) == {".": Dir(), "nova-trajectories": Dir(), "nova-trajectories/sess": Dir(),
                                    "nova-trajectories/sess/act_0.html": File(b"traj")}


# ---- flush_and_cleanup：传剩余（跳过已传）+ 全成功删整目录 ----
def test_flush_uploads_rest_skips_uploaded_and_deletes_dir(tmp_path):
    run_dir = tmp_path / "reports" / "rid"
    art = run_dir / "nova-trajectories" / "sess"
    art.mkdir(parents=True)
    html = art / "act_0.html"; html.write_text("traj")           # reportRef 文件（实时传）
    js = art / "act_0_trajectory.json"; js.write_text("{}")      # 剩余（flush 传）
    log = run_dir / "nova-trajectories" / "run.log"; log.write_text("log")  # 剩余（flush 传，非产物也传）
    u, calls = _uploader_with_mock("bkt", "reports/rid/", run_dir)
    u.to_report_ref(str(html))          # 实时传 html
    u.flush_and_cleanup(run_dir / "nova-trajectories")
    # html 只传一次（实时；flush 跳过）；json + log 由 flush 传（整目录、不按文件挑）。flush 按目录遍历的先后上传，先后随文件系统
    # 而定，所以排序之后比
    assert typed(sorted(calls)) == sorted([
        (str(html), "bkt", "reports/rid/nova-trajectories/sess/act_0.html"),
        (str(js), "bkt", "reports/rid/nova-trajectories/sess/act_0_trajectory.json"),
        (str(log), "bkt", "reports/rid/nova-trajectories/run.log"),
    ])
    # 全部成功 → 整目录删（本地零残留，含 log/.json）
    assert typed(tree(run_dir)) == {".": Dir()}


# ---- 幂等：已成功传的文件再调 to_report_ref → 不重传、直接返 s3:// ref（ADR 0029 幂等去重）----
def test_report_ref_idempotent_no_reupload(tmp_path):
    run_dir = tmp_path / "reports" / "rid"
    art = run_dir / "nova-trajectories" / "sess"
    art.mkdir(parents=True)
    f = art / "act_0.html"; f.write_text("traj")
    u, calls = _uploader_with_mock("bkt", "reports/rid/", run_dir)
    ref1 = u.to_report_ref(str(f))   # 首次：真传
    ref2 = u.to_report_ref(str(f))   # 再调（模拟 except 重建 reportRefs）：幂等短路、不重传
    ref = "s3://bkt/reports/rid/nova-trajectories/sess/act_0.html"
    assert typed((ref1, ref2, list(calls))) == (ref, ref, [(str(f), "bkt", "reports/rid/nova-trajectories/sess/act_0.html")])


# ---- reportRef 实时传失败 → 抛（可观测），本地不删 ----
def test_report_ref_upload_failure_raises_and_keeps_local(tmp_path):
    run_dir = tmp_path / "reports" / "rid"
    art = run_dir / "midscene-run"  # 借 run 树内任意路径
    art.mkdir(parents=True)
    f = art / "x.html"; f.write_text("html")
    key = "reports/rid/midscene-run/x.html"
    u, _ = _uploader_with_mock("bkt", "reports/rid/", run_dir, fail_keys={key})
    assert outcome(u.to_report_ref, str(f)) == Raised(RuntimeError, f"s3 fail: {key}")
    # 失败不删
    assert typed(tree(run_dir)) == {".": Dir(), "midscene-run": Dir(), "midscene-run/x.html": File(b"html")}


# ---- 剩余 flush 失败 → 吞掉，但整目录不删（护栏：产物不丢）----
def test_flush_failure_swallowed_but_dir_kept(tmp_path):
    run_dir = tmp_path / "reports" / "rid"
    art = run_dir / "nova-trajectories" / "sess"
    art.mkdir(parents=True)
    html = art / "act_0.html"; html.write_text("traj")
    js = art / "act_0_trajectory.json"; js.write_text("{}")
    js_key = "reports/rid/nova-trajectories/sess/act_0_trajectory.json"
    u, _ = _uploader_with_mock("bkt", "reports/rid/", run_dir, fail_keys={js_key})
    u.to_report_ref(str(html))                       # 实时传 html（成功）
    u.flush_and_cleanup(run_dir / "nova-trajectories")  # 传 json 失败 → 吞掉
    # 剩余失败被吞（不抛），但整目录**保留不删**（产物不丢）
    assert typed(tree(run_dir)) == {".": Dir(), "nova-trajectories": Dir(), "nova-trajectories/sess": Dir(),
                             "nova-trajectories/sess/act_0.html": File(b"traj"),
                             "nova-trajectories/sess/act_0_trajectory.json": File(b"{}")}


# ---- Content-Type：.html 显式打 text/html（与 Midscene uploader 同一规则，ADR 0024 两引擎对称）----
# boto3 不猜 content type：不显式给 → binary/octet-stream → presigned 直开 trajectory 被当附件下载。
def test_html_gets_text_html_content_type_both_paths(tmp_path):
    run_dir = tmp_path / "reports" / "rid"
    art = run_dir / "nova-trajectories" / "sess"
    art.mkdir(parents=True)
    ref_html = art / "act_0.html"; ref_html.write_text("traj")        # 实时传（to_report_ref）
    rest_html = art / "act_1.html"; rest_html.write_text("traj")      # 剩余（flush）
    js = art / "act_0_trajectory.json"; js.write_text("{}")           # 非 html：不设 ContentType
    u, calls = _uploader_with_mock("bkt", "reports/rid/", run_dir)
    u.to_report_ref(str(ref_html))
    u.flush_and_cleanup(run_dir / "nova-trajectories")
    # .json 亦显式打（ADR 0042 决策一：evidence.json 要能直开、不被当二进制下载；trajectory json 同规则受益）
    assert typed(calls.extra_by_key) == {
        "reports/rid/nova-trajectories/sess/act_0.html": {"ContentType": "text/html; charset=utf-8"},
        "reports/rid/nova-trajectories/sess/act_1.html": {"ContentType": "text/html; charset=utf-8"},
        "reports/rid/nova-trajectories/sess/act_0_trajectory.json": {"ContentType": "application/json"},
    }


# ---- evidence 的截图/json Content-Type（ADR 0042 决策一）：不显式给 → 浏览器直开变下载 ----
def test_evidence_screenshot_and_json_content_types(tmp_path):
    run_dir = tmp_path / "reports" / "rid"
    art = run_dir / "nova-trajectories" / "evidence" / "sc" / "step-2"
    art.mkdir(parents=True)
    (art / "act-0-frame-4.jpg").write_bytes(b"\xff\xd8")
    (art / "act-0-frame-5.jpeg").write_bytes(b"\xff\xd8")
    (art / "shot.PNG").write_bytes(b"\x89PNG")
    (art / "evidence.json").write_text("{}")
    u, calls = _uploader_with_mock("bkt", "reports/rid/", run_dir)
    u.flush_and_cleanup(run_dir / "nova-trajectories")
    base = "reports/rid/nova-trajectories/evidence/sc/step-2/"
    assert typed(calls.extra_by_key) == {
        base + "act-0-frame-4.jpg": {"ContentType": "image/jpeg"},
        base + "act-0-frame-5.jpeg": {"ContentType": "image/jpeg"},
        base + "shot.PNG": {"ContentType": "image/png"},  # 后缀比对大小写无关
        base + "evidence.json": {"ContentType": "application/json"},
    }


def test_xml_gets_application_xml_content_type(tmp_path):
    """`.xml` → application/xml（ADR 0042 决策一，两引擎同规则同步改）：设备目标的原始控件树是 .xml（ADR 0051 决策 8），Midscene 上传器
    已按它打类型；本引擎当前不产 .xml，同步加上是为了两份映射不漂移。"""
    run_dir = tmp_path / "reports" / "rid"
    art = run_dir / "nova-trajectories" / "evidence" / "sc" / "step-0"
    art.mkdir(parents=True)
    (art / "page-source.xml").write_text("<hierarchy/>")
    (art / "PAGE.XML").write_text("<hierarchy/>")
    u, calls = _uploader_with_mock("bkt", "reports/rid/", run_dir)
    u.flush_and_cleanup(run_dir / "nova-trajectories")
    base = "reports/rid/nova-trajectories/evidence/sc/step-0/"
    assert typed(calls.extra_by_key) == {
        base + "page-source.xml": {"ContentType": "application/xml"},
        base + "PAGE.XML": {"ContentType": "application/xml"},  # 后缀比对大小写无关
    }


# ---- ref_for：只算 ref、不上传（ADR 0042 决策一「上传时机分两类」；截图字节随 scope 末 flush 走）----
def test_ref_for_equals_report_ref_without_uploading(tmp_path):
    run_dir = tmp_path / "reports" / "rid"
    art = run_dir / "nova-trajectories" / "evidence" / "sc" / "step-2"
    art.mkdir(parents=True)
    shot = art / "act-0-frame-4.jpg"; shot.write_bytes(b"\xff\xd8")
    u, calls = _uploader_with_mock("bkt", "reports/rid/", run_dir)
    key = "reports/rid/nova-trajectories/evidence/sc/step-2/act-0-frame-4.jpg"
    # 关键：算 ref 不产生 PutObject（判定临界路径零网络）
    assert typed((u.ref_for(str(shot)), list(calls))) == (f"s3://bkt/{key}", [])
    # 与真上传给出的 ref 逐字一致（否则 URI 悬空）；这一次才是真上传
    assert typed((u.to_report_ref(str(shot)), list(calls))) == (f"s3://bkt/{key}", [(str(shot), "bkt", key)])


def test_ref_for_noop_reports_same_file_uri_as_report_ref(tmp_path):
    f = tmp_path / "nova-trajectories" / "evidence" / "sc" / "step-0" / "act-0-frame-0.jpg"
    f.parent.mkdir(parents=True); f.write_bytes(b"\xff\xd8")
    u = ArtifactUploader(bucket=None, prefix="reports/rid/", run_dir=tmp_path)
    assert typed((u.ref_for(str(f)), u.to_report_ref(str(f)))) == (f"file://{f}", f"file://{f}")
    # no-op 不碰本地
    assert typed(tree(tmp_path)) == {".": Dir(), "nova-trajectories": Dir(), "nova-trajectories/evidence": Dir(),
                                     "nova-trajectories/evidence/sc": Dir(), "nova-trajectories/evidence/sc/step-0": Dir(),
                                     "nova-trajectories/evidence/sc/step-0/act-0-frame-0.jpg": File(b"\xff\xd8")}


def test_ref_for_does_not_need_the_file_to_exist(tmp_path):
    """key 是确定性纯路径计算 → 截图还没落盘也能先算 URI 写进 evidence.json。"""
    run_dir = tmp_path / "reports" / "rid"
    u, calls = _uploader_with_mock("bkt", "reports/rid/", run_dir)
    missing = run_dir / "nova-trajectories" / "evidence" / "sc" / "step-0" / "act-0-frame-0.jpg"
    assert u.ref_for(str(missing)) == (
        "s3://bkt/reports/rid/nova-trajectories/evidence/sc/step-0/act-0-frame-0.jpg")
    assert typed(list(calls)) == []


def test_content_type_suffix_match_is_case_insensitive(tmp_path):
    run_dir = tmp_path / "reports" / "rid"
    art = run_dir / "nova-trajectories"
    art.mkdir(parents=True)
    f = art / "REPORT.HTML"; f.write_text("html")
    u, calls = _uploader_with_mock("bkt", "reports/rid/", run_dir)
    u.to_report_ref(str(f))
    assert typed(calls.extra_by_key) == {"reports/rid/nova-trajectories/REPORT.HTML": {"ContentType": "text/html; charset=utf-8"}}


# ---- from_env：读注入 env，run_dir 取 NOVA_LOGS_DIR 的父级 ----
def test_from_env_enabled_when_bucket_set(monkeypatch, tmp_path):
    logs = tmp_path / "reports" / "rid" / "nova-trajectories"
    monkeypatch.setenv("ARTIFACT_S3_BUCKET", "bkt")
    monkeypatch.setenv("ARTIFACT_S3_PREFIX", "reports/rid/")
    monkeypatch.setenv("NOVA_LOGS_DIR", str(logs))
    u = ArtifactUploader.from_env()
    # run 树根即 NOVA_LOGS_DIR 的父级
    assert typed((u.enabled, u._bucket, u._prefix, u._run_dir)) == (True, "bkt", "reports/rid/", tmp_path / "reports" / "rid")


def test_from_env_noop_when_no_bucket(monkeypatch):
    monkeypatch.delenv("ARTIFACT_S3_BUCKET", raising=False)
    u = ArtifactUploader.from_env()
    assert u.enabled is False


# ---- boto client 超时/重试契约（ADR 0029「上传必须套超时」/退出时间有界）：真建 client 查 meta.config，
# 不 mock（别的测试都塞 mock _client、绕过 _s3()，故这些护栏值零覆盖——绿≠对，见 CLAUDE.md）。不连真 AWS。----
def test_s3_client_has_bounded_timeouts_and_no_retry():
    u = ArtifactUploader(bucket="bkt", prefix="reports/rid/", run_dir=Path("/tmp/rid"))
    cfg = u._s3().meta.config  # 真建 boto3 client（本地构造、不发请求）
    assert typed(cfg.connect_timeout) == 5
    assert typed(cfg.read_timeout) == 10
    # max_attempts=0 → botocore 归一化 total_max_attempts=1（真单次、零重试、零退避——「快速失败」意图）。
    # 若误写 max_attempts=1 会变成 total=2（1 重试 + 退避 sleep），此断言会红——锁住
    # 「max_attempts=0 才是单次尝试」这一点（语义见 lib/artifact_upload.py _s3 的注释）。
    assert typed(cfg.retries["total_max_attempts"]) == 1


def test_bucket_without_logs_dir_fails_loud(monkeypatch):
    """半注入(有桶缺 NOVA_LOGS_DIR)→ 装配矛盾 fail-loud(静默 no-op 会让产物随容器盘销毁必丢,ADR 0033)。"""
    monkeypatch.setenv("ARTIFACT_S3_BUCKET", "b")
    monkeypatch.delenv("NOVA_LOGS_DIR", raising=False)
    assert outcome(ArtifactUploader.from_env) == Raised(
        ValueError, "产物上传：已注入 ARTIFACT_S3_BUCKET 但缺 NOVA_LOGS_DIR，算不出产物落点、无法上传（起 worker 的一方须同时注入两者，"
                    "否则产物随容器盘销毁）")


# ---- 后台队列（ADR 0042 决策一「上传时机分两类」）：截图在 step_done 之后入队、字节不压判定临界路径 ----
def _shots(run_dir, n=3):
    art = run_dir / "nova-trajectories" / "evidence" / "sc" / "step-2"
    art.mkdir(parents=True, exist_ok=True)
    out = []
    for j in range(n):
        f = art / f"act-0-frame-{j}.jpg"
        f.write_bytes(b"\xff\xd8")
        out.append(f)
    return out


def _enqueue_then_drain(u: ArtifactUploader, paths: list[str], timeout_s: float, *, then_wait_s: float = 0.0) -> bool:
    """入队、有界排空，再等 then_wait_s 秒，返回排空的结果。队列线程入队即开始上传，它在这一段里写的日志都落在这一次调用的两条流里。"""
    u.enqueue(paths)
    drained = u.drain(timeout_s)
    time.sleep(then_wait_s)
    return drained


_GIVE_UP = "证据截图上传失败（已重试后放弃，不影响判定与报告；该截图链接可能打不开）："


def test_enqueue_uploads_in_background_with_same_key_as_ref_for(tmp_path):
    """队列传出去的 key **必须**等于 evidence.json 里先算好的那个 URI——不等即永久 404。"""
    run_dir = tmp_path / "reports" / "rid"
    shots = _shots(run_dir)
    u, calls = _uploader_with_mock("bkt", "reports/rid/", run_dir)
    keys = [f"reports/rid/nova-trajectories/evidence/sc/step-2/act-0-frame-{j}.jpg" for j in range(3)]
    # evidence.json 里写下的 URI（只算不传）
    assert typed(([u.ref_for(str(f)) for f in shots], list(calls))) == ([f"s3://bkt/{k}" for k in keys], [])
    u.enqueue(str(f) for f in shots)               # step_done emit 之后入队（可迭代即可）
    # 与上面的 URI 逐字一致 + FIFO 顺序；ExtraArgs 同 to_report_ref
    assert typed((u.drain(10.0), list(calls), calls.extra_by_key)) == (
        True, [(str(f), "bkt", k) for f, k in zip(shots, keys)], {k: {"ContentType": "image/jpeg"} for k in keys})


def test_flush_skips_files_already_uploaded_by_queue(tmp_path):
    run_dir = tmp_path / "reports" / "rid"
    shots = _shots(run_dir, 2)
    u, calls = _uploader_with_mock("bkt", "reports/rid/", run_dir)
    u.enqueue([str(f) for f in shots])
    queued = [(str(f), "bkt", f"reports/rid/nova-trajectories/evidence/sc/step-2/act-0-frame-{j}.jpg") for j, f in enumerate(shots)]
    assert typed((u.drain(10.0), list(calls))) == (True, queued)
    u.flush_and_cleanup(run_dir / "nova-trajectories")
    # flush 一次都没重传（走已传集合）；全成功 → 整目录删（队列传的也算成功）
    assert typed((list(calls), tree(run_dir))) == (queued, {".": Dir()})


def test_queue_retries_once_then_gives_up_and_keeps_going(tmp_path):
    """永久失败的那张：共 2 次尝试（首次 + 重试一次）→ 一行日志放弃；后面的项照传（线程不死）。"""
    run_dir = tmp_path / "reports" / "rid"
    bad, good = _shots(run_dir, 2)
    bad_key = "reports/rid/nova-trajectories/evidence/sc/step-2/act-0-frame-0.jpg"
    good_key = "reports/rid/nova-trajectories/evidence/sc/step-2/act-0-frame-1.jpg"
    u, calls = _uploader_with_mock("bkt", "reports/rid/", run_dir, fail_keys={bad_key})
    # 首次 + 重试一次，然后放弃、只写一行；后一项照传
    assert typed((call_exit(_enqueue_then_drain, u, [str(bad), str(good)], 10.0), list(calls))) == (
        CallExit(True, "", f"{_GIVE_UP}act-0-frame-0.jpg\n"),
        [(str(bad), "bkt", bad_key), (str(bad), "bkt", bad_key), (str(good), "bkt", good_key)])
    # 放弃的那张仍在本地 → flush 还有一次机会（这就是「放弃」的代价上界）
    assert typed(tree(run_dir)) == {".": Dir(), "nova-trajectories": Dir(), "nova-trajectories/evidence": Dir(),
                             "nova-trajectories/evidence/sc": Dir(), "nova-trajectories/evidence/sc/step-2": Dir(),
                             "nova-trajectories/evidence/sc/step-2/act-0-frame-0.jpg": File(b"\xff\xd8"),
                             "nova-trajectories/evidence/sc/step-2/act-0-frame-1.jpg": File(b"\xff\xd8")}


def test_queue_retry_succeeds_on_second_attempt(tmp_path):
    run_dir = tmp_path / "reports" / "rid"
    (shot,) = _shots(run_dir, 1)
    key = "reports/rid/nova-trajectories/evidence/sc/step-2/act-0-frame-0.jpg"
    u, calls = _uploader_with_mock("bkt", "reports/rid/", run_dir, fail_times={key: 1})
    # 第一次抖动、第二次成；成了就不报失败
    assert typed((call_exit(_enqueue_then_drain, u, [str(shot)], 10.0), list(calls))) == (
        CallExit(True, "", ""), [(str(shot), "bkt", key), (str(shot), "bkt", key)])
    u.flush_and_cleanup(run_dir / "nova-trajectories")
    assert typed(list(calls)) == [(str(shot), "bkt", key), (str(shot), "bkt", key)]      # 已记进已传集合 → flush 跳过


def test_drain_is_bounded_returns_false_while_item_in_flight(tmp_path):
    """drain 有界：在途项没传完就到点 → False（调用方据此打一行日志，剩下的交给 flush）。"""
    run_dir = tmp_path / "reports" / "rid"
    (shot,) = _shots(run_dir, 1)
    u, calls = _uploader_with_mock("bkt", "reports/rid/", run_dir, delay_s=0.5)
    assert u.drain(0.0) is True          # 空队列：立即 True
    u.enqueue([str(shot)])
    t0 = time.monotonic()
    assert u.drain(0.05) is False        # 在途 → 到点即返（不等它）
    assert time.monotonic() - t0 < 0.4   # 真的没等满 0.5s 的上传
    assert u.drain(10.0) is True         # 传完后再问 → True
    assert typed(list(calls)) == [(str(shot), "bkt", "reports/rid/nova-trajectories/evidence/sc/step-2/act-0-frame-0.jpg")]


def test_noop_uploader_enqueue_and_drain_are_immediate(tmp_path):
    """本机 no-op 路径：截图就在本地，队列/排空都是直接返回（不起线程、不碰 boto3）。"""
    u = ArtifactUploader(bucket=None, prefix="reports/rid/", run_dir=tmp_path)
    u.enqueue(["/nonexistent/act-0-frame-0.jpg"])
    assert u.drain(0.0) is True
    assert u._worker is None and u._pending == 0


def test_concurrent_report_ref_and_queue_share_uploaded_set(tmp_path):
    """线程安全 smoke：主流程实时传 + 队列并发传各自的文件 → 不抛、两边都记进同一个已传集合。"""
    run_dir = tmp_path / "reports" / "rid"
    art = run_dir / "nova-trajectories"
    art.mkdir(parents=True)
    queued = _shots(run_dir, 6)
    realtime = []
    for i in range(6):
        f = art / f"act_{i}.html"
        f.write_text("traj")
        realtime.append(f)
    u, calls = _uploader_with_mock("bkt", "reports/rid/", run_dir)
    start = threading.Event()

    def _realtime():
        start.wait()
        for f in realtime:
            u.to_report_ref(str(f))

    t = threading.Thread(target=_realtime)
    t.start()
    u.enqueue([str(f) for f in queued])
    start.set()
    t.join(10)
    assert u.drain(10.0) is True
    assert not t.is_alive()
    # 12 个文件各传一次，无异常、无丢账；两条线程交错上传，先后不定，所以排序之后比
    files = queued + realtime
    keys = [f"reports/rid/{f.relative_to(run_dir).as_posix()}" for f in files]
    assert typed((u._uploaded, sorted(calls))) == ({str(f) for f in files}, sorted((str(f), "bkt", k) for f, k in zip(files, keys)))


def test_uploads_run_in_calling_thread_not_s3transfer_pool(tmp_path):
    """upload_file 必带 TransferConfig(use_threads=False)（ADR 0042 决策一）：否则传输落在 s3transfer 的非 daemon
    线程池，解释器退出被 atexit join、进程多拖一次 client 超时，drain 的「有界」名不副实（实际运行中量过 ≈10s）。
    队列与主流程 to_report_ref 两条路径都要带。"""
    root = tmp_path / "reports" / "rid"; d = root / "nova-trajectories" / "evidence"; d.mkdir(parents=True)
    a = d / "a.jpg"; a.write_bytes(b"x"); b = d / "b.json"; b.write_text("{}")
    u, calls = _uploader_with_mock("bkt", "reports/rid/", root)
    u.enqueue([str(a)]); assert u.drain(5.0) is True
    u.to_report_ref(str(b))
    assert typed({key: (type(cfg).__name__, cfg.use_threads) for key, cfg in calls.config_by_key.items()}) == {
        "reports/rid/nova-trajectories/evidence/a.jpg": ("TransferConfig", False),
        "reports/rid/nova-trajectories/evidence/b.json": ("TransferConfig", False),
    }


def test_drain_timeout_abandons_queue_silently(tmp_path):
    """drain 超时放弃后队列线程转入静默：后续项不再发起上传、不再写 stderr（进程正在退出，finalization 期写
    buffered stderr 可能致命）。"""
    root = tmp_path / "reports" / "rid"; d = root / "nova-trajectories" / "evidence"; d.mkdir(parents=True)
    files = []
    for i in range(3):
        f = d / f"s{i}.jpg"; f.write_bytes(b"x"); files.append(str(f))
    u, calls = _uploader_with_mock("bkt", "reports/rid/", root, delay_s=0.3)
    # 首项在途即超时 → 放弃；再等 1.2 秒，给线程时间执行完剩余项（若它还在传，会多出 PutObject；被跳过的项若照常记放弃，会写出
    # 那一行日志）。只有放弃前已发起的那一次上传，两条流都为空
    assert typed((call_exit(_enqueue_then_drain, u, files, 0.05, then_wait_s=1.2), list(calls))) == (
        CallExit(False, "", ""), [(files[0], "bkt", "reports/rid/nova-trajectories/evidence/s0.jpg")])


def test_flush_still_uploads_after_drain_timeout(tmp_path):
    """drain 超时后主线程 flush **照传**剩余文件：放弃标志只约束队列线程，不该把兜底整条关掉。

    这一种情形恰是最需要 flush 的一种（ADR 0042 决策一：队列有界排空、flush 只兜漏网）——若 flush 也被放弃标志
    gate 掉，整目录一个字节都不再传、`_flush_ok` 也留 False 使目录不删，云端后端产物随容器盘销毁即永久 404。
    """
    root = tmp_path / "reports" / "rid"
    art = root / "nova-trajectories"
    d = art / "evidence"
    d.mkdir(parents=True)
    shots = []
    for i in range(3):
        f = d / f"s{i}.jpg"
        f.write_bytes(b"x")
        shots.append(f)
    traj = art / "act_0_trajectory.json"
    traj.write_text("{}")                   # 从未入队：只有 flush 会传它
    u, calls = _uploader_with_mock("bkt", "reports/rid/", root, delay_s=0.3)
    u.enqueue([str(f) for f in shots])
    assert u.drain(0.05) is False           # 首项在途即超时 → 队列线程放弃
    deadline = time.monotonic() + 5
    while u._pending > 0 and time.monotonic() < deadline:
        time.sleep(0.02)                    # 等队列把剩余项走完（放弃后它们只是被跳过、不上传）
    s0 = (str(shots[0]), "bkt", "reports/rid/nova-trajectories/evidence/s0.jpg")
    assert typed((u._pending, list(calls))) == (0, [s0])  # 只有放弃前已发起的那一次
    u.flush_and_cleanup(art)
    # 队列跳过的两张 + 从未入队的 json 都由 flush 传出去了，且队列已传成功的 s0 不被 flush 重传（幂等去重仍在）。flush 按目录遍历的
    # 先后上传，先后随文件系统而定，所以排序之后比
    assert typed((calls[0], sorted(calls[1:]))) == (s0, sorted([
        (str(shots[1]), "bkt", "reports/rid/nova-trajectories/evidence/s1.jpg"),
        (str(shots[2]), "bkt", "reports/rid/nova-trajectories/evidence/s2.jpg"),
        (str(traj), "bkt", "reports/rid/nova-trajectories/act_0_trajectory.json"),
    ]))
    # 全成功 → 整目录删（本地零残留）
    assert typed((u._flush_ok, tree(root))) == (True, {".": Dir()})
