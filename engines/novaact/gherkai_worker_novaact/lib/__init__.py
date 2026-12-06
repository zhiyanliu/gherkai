"""worker 的 I/O 边缘组件（ADR 0024「I/O 边缘可注入接口」）及包根共用的辅助模块。

`job_source` / `event_sink` / `artifact_upload` 各自封一条边缘的两态（fd/stdin ↔ S3/DDB，判据一律是
「注入了哪个 env」而非「是否 Fargate」，ADR 0016 红线）；`workflow_setup` / `constants` 是与 spike 共用
的建连前置与单一真源常量；`precheck`（建会话前对 job 行的自检，ADR 0049 决策 7）与 `redact`（工具自产文字的凭据
脱敏，ADR 0035 决策 5）是不读 env、不建会话的纯函数；`event_bounds`（发出事件之前对说明与设备描述的截断，ADR 0024
「字段语义」节）同样不读 env、不建会话，说明被截断时经调用方传入的日志函数写一行；`tunnel_warmup`（隧道会话预热，
ADR 0051 决策 13）通过调用方传入的页面对象导航；`output_encoding`（写出的文本一律按 UTF-8，ADR 0037 决策 7「标准 JSON」条）
设定标准输出与标准错误的写法，并给出事件行在 `event_sink.EventSink.emit` 里写好转义所用的函数（`utf8_writable`），两种事件通道
写下同一行。各自的契约见模块头。

放在子包里而非包根，是为了让「协议/派发逻辑」（包根的 `run_scope` / `deterministic*`）与「跟外界打交道
的那几个 I/O 边缘组件」在目录上就分开——后者是单测里被替换掉的那部分。
"""
