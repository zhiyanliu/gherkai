# Graph Report - yaozhou  (2026-12-01)

## Corpus Check
- 523 files · ~1,182,443 words
- Verdict: corpus is large enough that graph structure adds value.
- Unclassified: 31 file(s) not represented in the graph (top: (none) 17, .feature 7, .xml 6)

## Summary
- 17040 nodes · 41557 edges · 527 communities (391 shown, 136 thin omitted)
- Extraction: 91% EXTRACTED · 9% INFERRED · 0% AMBIGUOUS · INFERRED: 3816 edges (avg confidence: 0.89)
- Token cost: 0 input · 0 output

## Graph Freshness
- Built from commit: `2b5e8522`
- Run `git rev-parse HEAD` and compare to check if the graph is stale.
- Run `graphify update .` after code changes (no API cost).

## Community Hubs (Navigation)
- guard.mts
- test_backend_cloud.py
- _event_mutations.py
- stderr-outlets.test.mts
- run_reconcile_loop
- _InterruptState
- test_schedule.py
- _Backend
- test_compose.py
- pytest
- workers.py
- _FakeEcs
- CommitOutcome
- _run_step
- _fake_locator
- test_stderr_redaction.py
- test_stack.py
- test_the_handler_paths_use_every_listed_grant
- test_deploy_cmd.py
- test_wire.py
- query_capabilities
- test_codex_usage.py
- test_list_runs.py
- test_handoff.py
- _explain
- ensure_workflow_definition
- core/tests/conftest.py
- test_report_store.py
- test_cloud_integration.py
- CONTRIBUTING（contributor 入口）
- device_reprobe.mts
- test_workers_real_aws.py
- test_abort_flag_records_only_the_first_cause_under_concurrent_set
- render.py
- test_worker_variant.py
- _all_option_dests
- LocalRunStore
- test_report_dir_in_output.py
- seed_backend
- gherkai agent skill 主文
- _stream_record
- test_terminal.py
- _state
- test_user_steps.py
- JobState
- test_ddb_run_store.py
- instant_to_iso
- test_termination_parity.py
- skipif
- log
- device/surface.test.mts
- _runs_items
- initial_run_state
- _FakeSdk
- test_definition_schema.py
- test_interrupt_model.py
- appium.mts
- plan
- codex_usage.py
- guard.test.mts
- test_sqlite_event_log.py
- _StopWindowTime
- kicker_handler
- surface-desktop.mts
- manifest.json
- evidence.mts
- ArtifactUploader
- _runs_stream_record
- _is_transient_network
- warmup.mts
- test_event_field_mutations.py
- run_foreground
- probe.test.mts
- argparse
- test_subprocess_engine.py
- _ev
- main
- core/tests/test_redact.py
- test_ending_and_commit_writes.py
- ../lib/tunnel-warmup.mjs
- test_report_dir_length.py
- test_user_docs.py
- test_settle_cloud.py
- shutil
- _make_run
- Provider
- run_scope.py
- workers_real_aws/conftest.py
- test_ddb_error_ending.py
- README Video Specs
- TypeScript Build Config
- evidence.test.mts
- ../device/limits.mjs
- Composition Root Architecture
- test_project_config.py
- test_settle.py
- test_adr_hygiene.py
- Video Material Files
- local_target
- .acquireSteps
- test_provider.py
- test_event_bounds.py
- 决策
- Run Store Persistence Ports
- _ask_worker
- test_codex_review.py
- 决策
- 决策
- interface.mts
- Job
- pathlib
- app.mts
- codex_usage.py
- test_local_run_store_lock.py
- parametrize
- 06-devicefarm-appium.mts
- test_each_combination_gets_its_reason_and_only_the_settled_ones_write
- test_devicefarm.py
- with
- tunnel_warmup.py
- no-device-deps.test.mts
- 推进权与状态投影：ADR 写回的结果与实装线索
- test_event_log_recording.py
- test_tunnel_cli.py
- test_skill.py
- _as_list
- run-scope.test.mts
- 0054. 运行期限、生命期锁与 run 处置：每个 run 遵守由 job 预算推出的期限；本机 run 由持有生命期锁的进程推进，死活由锁回答；run 结束之后记录不变、不再接受新的认领；管它的进程不在了、或已过期限加 300 秒的 run 可由处置方结束
- test_app_upload.py
- _sigint_right_after_restoring_it
- probe.mts
- Media Conversion Verification
- package.json
- test_artifact_upload.py
- os
- RetryingResultStore
- AppiumInterface
- DynamoDB Events Transport ADR
- instant_to_iso
- 决策
- ArtifactUploader
- _seed_run
- handoff.py
- main
- Stateless Run Core Model
- test_evidence.py
- argument.mts
- test_user_facing_messages.py
- schedule.py
- session.test.mts
- 0050. 确定性 step 多句柄注册与测试分层
- wire.py
- _resend_applied_end_write
- deploy
- _device_explain_job
- progress
- ref_node_assert
- test_settle_runs.py
- SqliteEventLog
- _submit_cloud
- test_lambda_handlers.py
- .feature (Gherkin 用例)
- ddb_capacity.py
- Graphify Refresh Script
- InlineChildren
- job-source.mts
- read-points.test.mts
- Cooperative Stop Design
- _Worker
- harness.py
- test_names_schedules.py
- adapters.contract.test.mts
- parametrize
- Engine Port & Job Planning
- Scope Tag Parsing
- SubprocessWorkerHandle
- textui.py
- test_project.py
- Graceful Stop Contract
- Worker Termination Contract
- Package URL Links
- _call_with_timeout
- test_persist.py
- session.mts
- _create
- _assert_swept_once
- HookedEcs
- ports.py
- ADR 0044: 引擎模型选择与覆盖
- BackendStack
- config.py
- job_entry_store
- test_read_resource.py
- Gherkin Parse Seam
- exerciseSession
- bin.mts
- event-bounds.mts
- _Daemon
- Commit Gate Script
- Derived Sync Script
- Wording Guard Script
- scan
- 逐条
- Architecture Diagrams
- Slide Frame SSIM Checks
- check_version_skew
- test_devicefarm_client_placement.py
- env
- test_ctrl_c_before_the_settle_of_a_given_run_changes_nothing
- compose.py
- test_fargate_engine.py
- app.test.mts
- echo_worker.py
- DeviceFarmSessionBlock
- Step Matching & Plan Annotation
- build_fargate_engines
- reconciler.py
- gherkai_deploy_aws/names.py
- test_doc_rules_check.py
- test_container.py
- e2e_harness.py
- precheck.mts
- _ReadRecorder
- Index Wait Script
- gherkai Workspace Root
- test_reconcile.py
- resolve_or_create_project
- .waitRunning
- Execution Backend
- Feature Files
- Error Type Classification
- Local Per-Run Advance Process
- test_names_device_farm.py
- gherkai Core Package
- AWS Deploy Package
- Runtime Package
- NovaAct Worker Package
- ensure_app_object
- test_stores.py
- write_report_from_record
- test_writing_the_mapping_is_followed_by_removing_retired_at_from_the_new_revision
- test_lambda_asset.py
- _one_line
- _seed_claimed_run
- build_diagrams.mjs
- resolve_region
- jobs
- test_review_round_gate.py
- _pipeline_failures
- .resolve
- Bundled JetBrains Mono WOFF2 Subsets
- xcuitest.mts
- _Recorder
- 项目约定
- _fail_fast_after_a_stops
- with
- npm
- uiautomator2.mts
- ADR 0026: schedule 模块（job 间并发调度 + 失败隔离 + 优雅终止）
- _fix_now
- appium.test.mts
- test_cloud_failure_before_the_end_write_says_nothing_was_recorded
- run-scope.mts
- deterministic.py
- normalize_origin
- session-name.mts
- exit_observer.py
- settle_run
- deploy.py
- stopTimeout=120 / grace 预算校准
- check_dist_metadata.py
- test_main.py
- ci.yml
- _render_status
- test_tunnel.py
- event-sink.mts
- image-gate
- _Store
- User Guide 入口
- test_run_dir.py
- use_color
- DeviceSurface
- 逐条
- DeviceFarmApi
- image-gate
- include
- test_detached_launcher.py
- _setup
- advancer_grants
- NgrokTunnel
- parametrize
- steps
- _cmd_plan
- CloudTarget
- TunnelInfo
- ArtifactUploader
- tunnel.py
- _seed_run
- xcuitest.test.mts
- runtime/tests/conftest.py
- finalize.test.mts
- _handle_timeout
- test_detached_launcher.py
- image_token_probe：截图缩放后的图片 token 探针
- ./deterministic.mjs
- _FakeSchedulerClient
- InlineChild
- test_an_end_write_resent_by_the_sdk_after_it_took_effect_is_already_finished_without_a_report
- WatchChannel
- test_release_notes.py
- AppiumSession
- parent-watchdog.mts
- _World
- _state
- _count_local_reads
- test_both_reports_come_from_the_same_snapshot_even_when_a_request_completes_after_the_command_returns
- tick
- severity 数值序（_STATUS_SEVERITY）
- _recording_build_local_stores
- events_wallclock.py
- jobs
- run_dir.py
- .calls
- parametrize
- doc_rules_check.py
- match
- _BucketRegionObserver
- model.py
- node
- _Party
- build
- images
- encode
- test_skill_deploy_tokens.py
- default_name
- DeviceFarmSessions
- go
- _fake_gherkai
- Fargate/ECS RunTask 执行后端
- test_the_pump_returns_after_stopping_the_worker_when_the_exit_record_cannot_be_written_either
- test_reconcile.py
- on
- 逐条
- fixture
- codex_review.py
- TargetSurface
- _FakeDdbClient
- job_to_json
- test_report_dir_utf8.py
- S3 Key Mirrors Local Run Tree
- 输出契约：流式 JSON Lines 事件流
- 成本信封：engine 只报原生量、core 只合计
- ecs_task_timing.py
- LineEngine
- test_commit_lost_to_another_advancer_ends_without_a_result
- sleep.mts
- test_interrupt_process.py
- _settle
- RunMeta
- 产品文案护栏（AST 扫禁词表）
- main
- _arm_run_timers
- _StubEcs
- 决策
- _state
- _ClientError
- classifyCreateFailure
- _make_devicefarm_client
- 逐条
- test_both_reports_come_from_the_same_snapshot_even_when_a_request_completes_after_the_command_returns
- .settle
- ./deterministic.steps.mjs
- _named
- _FakeSink
- _wire_capture
- 逐条
- deviceFarmApi
- test_a_record_failure_that_comes_with_an_interrupt_ends_as_the_failure
- list_open_sessions
- test_current_version_mappings_filters_one_engine_and_version_out_of_a_shared_enumeration
- test_cloud_settle_runs_installs_the_interrupt_handler_before_any_cloud_read
- signal
- _raise_classified
- .attempt
- _Backend
- WebdriverCtx
- register
- diffAgainstFixture
- test_replan_keeps_what_the_first_pass_committed
- gherkai_cli/__main__.py
- _RunsNotDone
- test_without_the_lock_a_name_that_no_longer_points_to_the_opened_directory_is_left_alone
- ADR 0023: Nova Act acting 锁 Python
- fixture
- .execute
- _gated_engine
- test_precheck.py
- _MemoryJobsObjects
- ScenarioStarted
- TickOutcome
- test_the_runs_to_settle_leave_out_listed_runs_that_read_back_finished
- _stopped_by_its_own_claim
- LocalRunDirs
- _BackendProbes
- _resource_label
- image_gate.sh
- patch-package 补丁 @cucumber+cucumber+13.0.0
- load_named_details
- cloud
- _RecordingTunnel
- 词表与退役词
- error-text.mts
- test_ddb_capacity.py
- read_project_arn
- Holder
- DefinitionHeader
- _IncClock
- _FakeSdk
- FeatureContractError
- _FakeLambda
- 行为文档（随所改行为的实装批同一提交改）
- holders
- test_list_workers_json_keys_match_contract_doc
- .call
- FakeContainer
- test_an_exception_whose_response_has_an_unexpected_shape_is_raised_unchanged
- 评分子代理提示词模板
- ADR 0043: 随 CLI 发行的 agent skill
- _optional_paths
- test_status_wait_ctrl_c_while_showing_the_run_does_not_change_the_result
- EventRecordingEngine
- _RecordingResultStore
- RunStateWriteContended
- _events_table_actions
- staging_names
- MatchInputError
- test_available_and_unsupported_targets_are_pure_set_operations
- _FakeListener
- run_store
- test_task_role_resource_arns_narrowed
- _CountingRunStore
- 状态取法与结束写（core 与两个 RunStore adapter）
- test_the_cloud_target_lists_only_when_asked_and_checks_the_index_first
- test_list_workers_json_sends_diagnostics_to_err_sink
- .__init__
- _EventsTable
- 输入契约：一个 scope 的 Job（展开后的有序 step）
- cli/tests/conftest.py
- _StubBackend
- test_ctrl_c_while_printing_the_result_lets_the_output_finish_once
- surface.mts
- 收尾
- test_cli_json_contract.py
- DriverAdapter
- ProcessEvents
- toClassification
- navigate
- test_product_cap_is_one_number_in_core
- review-round-gate.sh
- __getattr__
- DeterministicCtx
- AdapterRegistry
- AppiumConnector
- CapabilityProbe
- DeviceFinalizer
- GuardFactory
- StepClassification
- ACQUIRE_INTERRUPTED_MESSAGE
- ACQUIRE_TIMEOUT_MESSAGE
- AddressAttempt
- AgentFactory
- APP_LOCATION_MISSING_MESSAGE
- APP_PREPARE_TIMEOUT_MESSAGE
- ConnectOutcome
- _FakeTunnelService
- ConnectRequest
- DeviceChoice
- DeviceParts
- DevicePartsEnv
- 推进权与状态投影：实装线索逐条对到 code 的摸底
- DevicePartsFactory
- DeviceSurfaceOptions
- listRegistry
- FinalizeHooks
- FinalizeResult
- FINALIZING_ACQUIRE_MESSAGE
- HANDLER_KIND_MISMATCH_MESSAGE
- HELPER_REJECTED_AGAIN_MESSAGE
- HELPER_REJECTED_NO_TIME_MESSAGE
- LIVENESS_FAILED_MESSAGE
- test_retired_at_of_the_replaced_revision_is_read_after_the_mapping_write
- ADR-0022
- ADR-0039
- ADR-0042
- ADR-0044
- ADR-0050
- ADR-0051
- ADR-0052
- Outcome
- PRE_STEP_FAILED_MESSAGE
- ProbeConclusion
- ReadyState
- RemoteSession
- RESTORE_FAILED_TAIL
- RunningSession
- SESSION_LOST_BEFORE_START_MESSAGE
- SESSION_LOST_MESSAGE
- SurfaceConfig
- WEB_CONTEXT_ON_APP_MESSAGE
- WEB_CONTEXT_PROBE_ERROR_MESSAGE
- WEB_CONTEXT_UNAVAILABLE_MESSAGE
- WebContextVerdict
- WindowOutcome
- cli.py
- tunnel.py（--expose-local 隧道 provider）
- RunState 物化读视图
- ADR 0024: worker–core 协议

## God Nodes (most connected - your core abstractions)
1. `Status` - 526 edges
2. `main()` - 445 edges
3. `JobState` - 313 edges
4. `RunState` - 238 edges
5. `LocalRunStore` - 204 edges
6. `Job` - 194 edges
7. `schedule()` - 184 edges
8. `RunMeta` - 181 edges
9. `JobResult` - 160 edges
10. `FakeEngine` - 149 edges

## Surprising Connections (you probably didn't know these)
- `5. 收尾顺序、终结四阶段与退出码` --references--> `stop_reason()`  [INFERRED]
  docs/adr/0051-device-session-lifecycle-and-app-distribution.md → core/tests/test_project.py
- `词表与退役词` --references--> `test_each_write_entry_keeps_top_level_extras()`  [INFERRED]
  docs/journey/0018-run-ownership-adr-writeback-plan.md → core/tests/test_conditional_writes.py
- `测试` --references--> `test_create_derives_group_from_the_initial_status()`  [INFERRED]
  docs/journey/0018-run-ownership-adr-writeback-plan.md → core/tests/test_status_group.py
- `查看-6（mixed，S）` --references--> `check_report_dir()`  [INFERRED]
  docs/journey/0021-run-ownership-implementation-clue-map.md → core/gherkai_core/adapters/run_store/run_dir.py
- `补-2（code，S）` --references--> `_submit_cloud()`  [INFERRED]
  docs/journey/0021-run-ownership-implementation-clue-map.md → cli/gherkai_cli/__main__.py

## Import Cycles
- None detected.

## Hyperedges (group relationships)
- **archify 图源到发布的三段流程** — docs_adr_0045_documentation_layering_and_placement_diagram_pipeline, docs_ai_eng_diagram_authoring_task, tools_build_diagrams_build, docs_diagrams_index_page, docs_diagrams_run_execution_diagram [EXTRACTED 0.80]
- **一次失败的三步读法：status → explain → 原生产物** — docs_internals_artifacts_and_evidence, docs_internals_artifacts_and_evidence_verdict_truth, docs_internals_verdict_model, docs_internals_cli_json_contract [EXTRACTED 0.80]
- **演示媒体制作流水线（生图→配音→成片）** — tools_presentations_gemini_image, tools_presentations_minimax_narration, tools_presentations_video, tools_presentations_production [EXTRACTED 0.80]
- **预检到结果的运行流程** — readme_plan, readme_run, readme_submit, readme_status, readme_explain [EXTRACTED 0.80]
- **断言两层 + 抖动/漏检边界** — docs_adr_0015_v1_positioning_smoke_not_regression_default_ai_assertion, docs_adr_0015_v1_positioning_smoke_not_regression_deterministic_step, docs_adr_0015_v1_positioning_smoke_not_regression_named_check, docs_adr_0015_v1_positioning_smoke_not_regression_judgment_flakiness, docs_adr_0015_v1_positioning_smoke_not_regression_flexible_miss [EXTRACTED 0.85]
- **cloud backend 命名/定位契约链（prefix→SSM→preflight→container 名→组合根）** — docs_adr_0033_iac_aws_backend_and_composition_wiring_two_layer_naming, docs_adr_0033_iac_aws_backend_and_composition_wiring_ssm_subnet_sg, docs_adr_0033_iac_aws_backend_and_composition_wiring_preflight, docs_adr_0033_iac_aws_backend_and_composition_wiring_container_name_contract, docs_adr_0033_iac_aws_backend_and_composition_wiring_compose_fargate [EXTRACTED 0.85]
- **contributor 护栏三层共用同一规则源** — cli_tests_doc_rules_rules, tools_doc_rules_check_check, cli_tests_test_user_docs_tests, cli_tests_test_skill_tests, docs_adr_0046_guardrail_layers_tests_hooks_and_lean_claude_md_adr [EXTRACTED 0.85]
- **跨引擎边界：features/ 共享 + 公共设施落核心库** — docs_adr_0013_cross_engine_sharing_boundary, docs_adr_0013_shared_features_boundary, docs_adr_0013_core_library_shared_infrastructure, docs_adr_0023_novaact_acting_python_locked_no_ts_core, docs_adr_0016_execution_architecture_core_lib_run_model [EXTRACTED 0.85]
- **文档与文案纪律的三层护栏及其规则源** — claude_project_conventions, contributing_guide, context_glossary, context_guardrail [EXTRACTED 0.85]
- **Fargate 中断韧性方案组（丢失风险→安全点上传→grace 预算→reaper 否决）** — docs_adr_0032_fargate_execution_environment_interrupt_loss, docs_adr_0032_fargate_execution_environment_safepoint_upload, docs_adr_0032_fargate_execution_environment_stop_timeout, docs_adr_0032_fargate_execution_environment_act_timeout_decision, docs_adr_0032_fargate_execution_environment_orphan_reaper_rejected [EXTRACTED 0.85]
- **Four-Level Artifact Upload Timing Flow** — docs_adr_0029_engine_artifacts_to_s3_upload_timing, docs_adr_0029_engine_artifacts_to_s3_to_report_ref, docs_adr_0029_engine_artifacts_to_s3_flush_and_cleanup, docs_adr_0029_engine_artifacts_to_s3_act_boundary_presend, docs_adr_0029_engine_artifacts_to_s3_scenario_boundary_presend, docs_adr_0029_engine_artifacts_to_s3_residual_artifacts [EXTRACTED 0.85]
- **Midscene 引擎模型选定链（GPT-5.5 出局 → Qwen3-VL → GPT-5.6 Terra）** — docs_adr_0002_midscene_not_driven_by_gpt55, docs_adr_0003_midscene_grounding_qwen3vl_bedrock, docs_adr_0044_engine_model_selection_and_override, docs_adr_0002_midscene_not_driven_by_gpt55_chat_completions_requirement [EXTRACTED 0.85]
- **判定由谁做出：底层模型披露** — readme_midscene_engine, readme_nova_act_engine, changelog_midscene_default_model, changelog_nova_model_pinning, readme_doctor [EXTRACTED 0.85]
- **窄腰协议的依赖面（plan / schedule / worker / RunReport 全靠 0024 契约）** — docs_adr_0024_worker_core_protocol, docs_adr_0025_plan_module_feature_to_jobs, docs_adr_0026_schedule_module, docs_adr_0027_runreport_aggregation_index, docs_adr_0022_thin_worker [EXTRACTED 0.85]
- **Planning 兼任决策的约束链（Midscene 必附图 × Bedrock 纯文本拒图 × AWS 硬约束）** — docs_adr_0012_planning_shares_qwen3vl_no_text_planner, docs_adr_0012_disjoint_model_sets, docs_adr_0012_planning_role, docs_adr_0009_maximize_aws_hard_constraint, docs_adr_0044_engine_model_selection_and_override [EXTRACTED 0.85]
- **Run 数据三层切分与单向数据流** — docs_adr_0016_execution_architecture_core_lib_run_model_three_layer_split, docs_adr_0016_execution_architecture_core_lib_run_model_run_meta, docs_adr_0016_execution_architecture_core_lib_run_model_run_state, docs_adr_0016_execution_architecture_core_lib_run_model_job_result, docs_adr_0016_execution_architecture_core_lib_run_model_run_result, docs_adr_0016_execution_architecture_core_lib_run_model_run_persistence [EXTRACTED 0.85]
- **worker 定位链与非 job 自述入口** — runtime_gherkai_runtime_compose_resolve_worker_cmd, runtime_gherkai_runtime_compose_ask_worker, runtime_gherkai_runtime_compose_query_capabilities, runtime_gherkai_runtime_compose_match_deterministic, engines_novaact_gherkai_worker_novaact_run_scope_main [EXTRACTED 0.85]
- **worker I/O 边缘可注入接口（subprocess + Fargate 两态）** — docs_adr_0024_worker_core_protocol_job_source, docs_adr_0024_worker_core_protocol_event_sink, docs_adr_0024_worker_core_protocol_engine_port, docs_adr_0024_worker_core_protocol_pipe_transport_retired, docs_adr_0024_worker_core_protocol_fargate_engine_adapter [EXTRACTED 0.85]
- **AI 断言为主 + 抖动治理纪律（投票/配置/确定性补充）** — docs_adr_0014_ai_first_assertions, docs_adr_0014_ai_assertion_voting, docs_adr_0014_assertion_votes, docs_adr_0014_deterministic_step [EXTRACTED 0.90]
- **产物落点→不透明 ref→归集索引→导航链接的闭环** — docs_adr_0029_engine_artifacts_to_s3_injection_driven_upload, docs_adr_0029_engine_artifacts_to_s3_worker_uploads, docs_adr_0027_runreport_aggregation_index_reportref, docs_adr_0027_runreport_aggregation_index_opaque_rule, docs_adr_0027_runreport_aggregation_index_reportstore, docs_adr_0027_runreport_aggregation_index_make_href [EXTRACTED 0.90]
- **云端后台运行的事件级联与两道 detached 拦截** — docs_internals_execution_and_reconciliation_kicker, docs_internals_execution_and_reconciliation_reconciler, docs_internals_execution_and_reconciliation_exit_observer, docs_internals_execution_and_reconciliation_detached_flag, docs_internals_execution_and_reconciliation_events_keyspace [EXTRACTED 0.90]
- **Commit-Point Realtime Persistence Flow** — docs_adr_0030_realtime_persistence_seam_run_persistence, docs_adr_0030_realtime_persistence_seam_create_run, docs_adr_0030_realtime_persistence_seam_save_job_result, docs_adr_0030_realtime_persistence_seam_update_job_state, docs_adr_0030_realtime_persistence_seam_finalize_run, docs_adr_0030_realtime_persistence_seam_report_store_write_isolation [EXTRACTED 0.90]
- **按读者分层的四个文档入口** — docs_readme, docs_user_guide_readme, docs_internals_readme, contributing, claude, docs_adr_0045_documentation_layering_and_placement [EXTRACTED 0.90]
- **events-out 传输三方案选型收敛** — docs_adr_0024_worker_core_protocol_ddb_events_table, docs_adr_0024_worker_core_protocol_rejected_sqs_fifo, docs_adr_0024_worker_core_protocol_rejected_msk, docs_adr_0024_worker_core_protocol_rejected_ddb_streams [EXTRACTED 0.90]
- **Gherkin tag 配置体系（scope/engine/timeout 同构三件套）** — docs_adr_0019_scope_tag, docs_adr_0019_engine_tag, docs_adr_0019_timeout_tag, docs_adr_0025_plan_module_feature_to_jobs [EXTRACTED 0.90]
- **docs/internals 主题归属表：七篇各拥有一个机制** — docs_internals_readme, docs_internals_architecture_overview, docs_internals_execution_and_reconciliation, docs_internals_verdict_model, docs_internals_artifacts_and_evidence, docs_internals_deterministic_step_lifecycle, docs_internals_cloud_backend_carriers, docs_internals_cli_json_contract [EXTRACTED 0.90]
- **job 判定状态模型扩展（派生态+前置态+severity+过滤+终态集）** — docs_adr_0031_job_lifecycle_states_and_severity_status_skipped, docs_adr_0031_job_lifecycle_states_and_severity_status_aborted, docs_adr_0031_job_lifecycle_states_and_severity_status_pending_running, docs_adr_0031_job_lifecycle_states_and_severity_severity_order, docs_adr_0031_job_lifecycle_states_and_severity_non_verdict, docs_adr_0031_job_lifecycle_states_and_severity_terminal_statuses [EXTRACTED 0.90]
- **网络瞬时故障的分类→退出码→异常→job 重试链路** — docs_adr_0028_transient_network_ssl_resilience_is_transient_network, docs_adr_0028_transient_network_ssl_resilience_network_error, docs_adr_0028_transient_network_ssl_resilience_ex_worker_network, docs_adr_0028_transient_network_ssl_resilience_raise_for_worker_exit, docs_adr_0028_transient_network_ssl_resilience_workernetworkerror, docs_adr_0026_schedule_module_network_retry [EXTRACTED 0.90]
- **核心注入接口（ports）+ 组合根注入装配** — docs_adr_0016_execution_architecture_core_lib_run_model_engine_port, docs_adr_0016_execution_architecture_core_lib_run_model_run_store, docs_adr_0016_execution_architecture_core_lib_run_model_result_store, docs_adr_0016_execution_architecture_core_lib_run_model_report_store, docs_adr_0016_execution_architecture_core_lib_run_model_composition_root, docs_adr_0016_execution_architecture_core_lib_run_model_injection_redline [EXTRACTED 0.90]
- **推一个 git tag 的发布链与其发布闸门** — github_workflows_release_release, readme_gherkai, github_release_body_footer_footer, github_workflows_readme_ci_release_guide, context_single_version_source [EXTRACTED 0.90]
- **schedule 对同一事件流的三级归约（status + 成本 + 墙钟）** — docs_adr_0026_schedule_module_schedule, docs_adr_0026_schedule_module_status_reduction, docs_adr_0026_schedule_module_cost_reduction, docs_adr_0026_schedule_module_duration_reduction, docs_adr_0026_schedule_module_scope_done_gate, docs_adr_0026_schedule_module_step_skipped_reduction [EXTRACTED 0.90]
- **skill 评测一轮的资产与流程** — skills_gherkai_evals_materialize_materialize, skills_gherkai_evals_run_evals_run_evals, skills_gherkai_evals_summarize_runs_summarize_runs, skills_gherkai_evals_grader_prompt_grader_prompt, skills_gherkai_evals_evals_dataset [EXTRACTED 0.90]
- **一个 step 的三种执行路径** — readme_ai_step, readme_deterministic_step, readme_navigation_step, readme_gherkin_feature [EXTRACTED 0.90]
- **三层终止契约（逻辑层/机制层/worker 层）** — docs_adr_0024_worker_core_protocol_termination_contract, docs_adr_0024_worker_core_protocol_schedule_stop_request, docs_adr_0024_worker_core_protocol_worker_handle_stop, docs_adr_0024_worker_core_protocol_nova_worker_flag_only, docs_adr_0024_worker_core_protocol_midscene_worker_cleanup [EXTRACTED 0.90]
- **两引擎统一 IAM/SigV4 鉴权（无 bearer key）** — docs_adr_0004_novaact_iam_auth_via_workflow, docs_adr_0008_midscene_bedrock_auth_sigv4_selfsign, docs_adr_0008_create_openai_client, docs_adr_0009_maximize_aws_hard_constraint [EXTRACTED 0.90]
- **Symmetric Uploader Contract Across Two Engines** — docs_adr_0029_engine_artifacts_to_s3_artifact_uploader, docs_adr_0029_engine_artifacts_to_s3_from_env, docs_adr_0029_engine_artifacts_to_s3_to_report_ref, docs_adr_0029_engine_artifacts_to_s3_flush_and_cleanup, docs_adr_0029_engine_artifacts_to_s3_snapshot_report, docs_adr_0029_engine_artifacts_to_s3_snapshot_logs [EXTRACTED 0.90]
- **worker step 派发优先级链（确定性注册表 → URL 导航 → AI catch-all）** — docs_adr_0022_deterministic_registry, docs_adr_0020_url_auto_routing, docs_adr_0020_default_ai_step, docs_adr_0022_thin_worker [EXTRACTED 0.90]
- **「uv run pytest 永不连真 AWS」三重保险** — pyproject_addopts, core_tests_conftest_real_aws, core_tests_conftest_fake_aws_creds, core_tests_test_cloud_integration [EXTRACTED 0.95]
- **detached run 推进的三个触发源（都幂等、并发安全）** — docs_adr_0034_detached_batch_reconciler_kicker_lambda, docs_adr_0034_detached_batch_reconciler_status_relay, docs_adr_0034_detached_batch_reconciler_tick, docs_adr_0034_detached_batch_reconciler_exit_observer [EXTRACTED 0.95]
- **随命令行发行的 agent skill 及其五份参考** — cli_gherkai_cli_skills_gherkai_skill, cli_gherkai_cli_skills_gherkai_references_cli_json_contract, cli_gherkai_cli_skills_gherkai_references_engines, cli_gherkai_cli_skills_gherkai_references_deterministic_steps, cli_gherkai_cli_skills_gherkai_references_setup_and_diagnosis, cli_gherkai_cli_skills_gherkai_references_cloud_backend [EXTRACTED 0.95]
- **无状态 reconciler 的四个关键机制** — docs_adr_0034_detached_batch_reconciler_task_exited_keyspace, docs_adr_0034_detached_batch_reconciler_exit_observer, docs_adr_0034_detached_batch_reconciler_hwm_conditional_write, docs_adr_0034_detached_batch_reconciler_cas_concurrency [EXTRACTED 0.95]
- **Cloud backend and delivery diagram family** — docs_diagrams_cloud_backend_carriers_revision_pinning, docs_diagrams_cloud_backend_upgrade_windows, docs_diagrams_cloud_delivery_identity [INFERRED 0.70]
- **云端一次改动的传播：载体 → 镜像真值源 → 证据落点** — docs_internals_cloud_backend_carriers, docs_internals_cloud_backend_carriers_revision_pinning, docs_internals_deterministic_step_lifecycle_registry, docs_internals_artifacts_and_evidence_evidence_deref [INFERRED 0.70]
- **agent 驾驭面：机读输出 + 证据 + 教材 + 文案纪律** — docs_adr_0041_agent_facing_cli_affordances_json_contract, docs_adr_0042_step_evidence_and_explain_explain, docs_adr_0043_agent_skill_for_driving_gherkai_derived_copy, docs_adr_0039_user_facing_surfaces_no_internal_references_message_guardrail [INFERRED 0.80]

## Communities (527 total, 136 thin omitted)

### Community 0 - "guard.mts"
Cohesion: 0.05
Nodes (44): AFTER_RESULT_UNKNOWN_MESSAGE, commandFailedMessage(), CommandGuardArgs, commandGuardFactory, CONNECTION_ERROR_CODES, CONTEXT_SWITCH_COMMANDS, copyOutcome(), createCommandGuard() (+36 more)

### Community 1 - "test_backend_cloud.py"
Cohesion: 0.02
Nodes (109): _arrange_profile_case(), _backend_with_report_prefix(), _clear_resource_env(), _cloud_submit_argv(), _command_literals_by_function(), visit(), _deadline_offset_s(), _definition() (+101 more)

### Community 2 - "_event_mutations.py"
Cohesion: 0.09
Nodes (26): accept_samples(), Base, Case, _cases_from_events(), context_values(), depth_values(), _everywhere_cases(), field_spec() (+18 more)

### Community 3 - "stderr-outlets.test.mts"
Cohesion: 0.06
Nodes (65): ALIAS_ASSIGNMENTS, Bindings, bindingsOf(), CONSOLE_STDERR, DECLARATION_KINDS, describe(), destructuredKey(), dynamicImportSpecifier() (+57 more)

### Community 4 - "run_reconcile_loop"
Cohesion: 0.05
Nodes (23): LocalResultStore, run_reconcile_loop(), SubprocessLauncher, _BoundedReads, _job(), _mode_job(), _now(), _one_hour_later() (+15 more)

### Community 5 - "_InterruptState"
Cohesion: 0.07
Nodes (10): _cmd_settle_runs(), _emit_settle_runs(), _flush_stdout(), _InterruptState, _record_read(), _settle_one(), _settle_runs_body(), _settle_runs_main() (+2 more)

### Community 6 - "test_schedule.py"
Cohesion: 0.03
Nodes (146): StepSkipped, schedule(), ScheduleOpts, CollectSink, FakeEngine, FakeResolver, test_fail_fast_inflight_job_is_aborted(), stop_hook() (+138 more)

### Community 7 - "_Backend"
Cohesion: 0.03
Nodes (34): _Backend, _cloud_run_not_found(), _cmd_explain(), recover(), _definition_contract_message(), _definition_header_gate(), _definition_missing_message(), _events_unparsable() (+26 more)

### Community 8 - "test_compose.py"
Cohesion: 0.02
Nodes (90): build_engines(), _env(), _inject_aws(), load_feature(), make_resolver(), nova_act_timeout_s(), resolve_cloud_target(), resolve_worker_cmd() (+82 more)

### Community 9 - "pytest"
Cohesion: 0.06
Nodes (52): _cfg(), _outline(), _plan(), _scope_feature(), test_assertion_votes_default_is_one(), test_background_prepended(), test_bare_tag_without_value_errors_with_location(), test_datatable_and_docstring_argument() (+44 more)

### Community 10 - "workers.py"
Cohesion: 0.03
Nodes (62): Aws, cleanup_pass(), CleanupOutcome, _clear_retired_at_after_mapping(), _connect(), current_version_mappings(), _describe_revision(), _ecr_login() (+54 more)

### Community 11 - "_FakeEcs"
Cohesion: 0.04
Nodes (28): _Clock, _FakeEcs, _stopped_filler(), test_a_deadline_timer_arriving_twice_stops_each_job_once(), the_second_invocation_runs_through(), test_handle_timeout_converges_directly_when_task_gone(), test_handle_timeout_converges_from_describe_keeps_timeout_attribution_of_own_stop(), test_handle_timeout_converges_from_describe_when_task_already_stopped() (+20 more)

### Community 12 - "CommitOutcome"
Cohesion: 0.03
Nodes (90): _job_state_to_item(), _run_status_assignment(), _unknown_job_attrs(), _write_seq_increment(), CommitOutcome, test_an_ended_run_returns_false_and_keeps_its_record(), test_unfinished_entries_become_error_and_everything_else_is_copied(), test_writes_before_create_raise_or_write_nothing() (+82 more)

### Community 13 - "_run_step"
Cohesion: 0.06
Nodes (40): _classify_act_error(), _run_step(), _ActBoom, _done(), _FakeNova, _FakeResult, _Meta, _NavErrorNova (+32 more)

### Community 14 - "_fake_locator"
Cohesion: 0.03
Nodes (48): fake(), _cloud_backend_ok(), _doctor_cloud_json(), _doctor_devices_cloud(), _every_row_checked(), _fake_locator(), _no_provider(), _provider_with_doctor() (+40 more)

### Community 15 - "test_stderr_redaction.py"
Cohesion: 0.04
Nodes (36): _log(), _redacting_excepthook(), _assert_redacted(), _calls_redact(), _import_bindings(), _is_sys_module(), _is_writer(), _Outlet (+28 more)

### Community 16 - "test_stack.py"
Cohesion: 0.04
Nodes (58): make_template(), _advancer_env(), _advancer_stmts(), _joined_refs(), _runs_table_mapping(), _ssm_params(), test_advancer_roles_hold_no_ssm_read(), test_advancer_timeout_and_memory_satisfy_their_two_constraints() (+50 more)

### Community 17 - "test_the_handler_paths_use_every_listed_grant"
Cohesion: 0.06
Nodes (24): advancer_denials(), _advancer_calls(), fake_ecs_call(), _make_api_call(), record(), _AwsCall, _call(), _call_kind() (+16 more)

### Community 18 - "test_deploy_cmd.py"
Cohesion: 0.06
Nodes (25): _FakeEP, _patch_eps(), _StubProvider, test_cli_does_not_import_aws_cdk(), test_cli_version_is_handed_to_provider(), test_command_face_flags_reach_provider(), test_dispatch_maps_command_face_to_provider_method(), test_entry_point_class_gets_instantiated() (+17 more)

### Community 19 - "test_wire.py"
Cohesion: 0.04
Nodes (63): records(), event_from_line(), test_make_raw_sink_is_the_shared_writer(), _ev(), _line(), _nested(), _outcome(), _received() (+55 more)

### Community 20 - "query_capabilities"
Cohesion: 0.05
Nodes (34): engine_min_grace(), _is_finite_number(), match_deterministic(), query_capabilities(), _validate_targets(), WorkerIncompatibleError, _caps_json(), _fake_caps_proc() (+26 more)

### Community 21 - "test_codex_usage.py"
Cohesion: 0.13
Nodes (22): call(), complete(), meta(), run(), started(), test_compaction_is_marked_on_the_round_and_the_root_reading(), test_continuation_segment_is_part_of_the_root_thread(), test_default_scope_covers_active_and_archived_sessions() (+14 more)

### Community 22 - "test_list_runs.py"
Cohesion: 0.05
Nodes (62): DynamoDBRunStore, read_page(), _listed_from_live(), RunListingIncomplete, _state_scalars(), status_group(), RunListing, Status (+54 more)

### Community 23 - "test_handoff.py"
Cohesion: 0.06
Nodes (40): main(), peer_closed(), read_line(), wait_readable(), write_all(), _assert_both_ends_released(), _channel(), _close() (+32 more)

### Community 24 - "_explain"
Cohesion: 0.03
Nodes (49): _events_db_with_unfinished_scenario(), _evidence_fixture(), _explain(), _explain_cloud_stores(), _explain_job(), _explain_run(), _explain_two_job_run(), _save_detail() (+41 more)

### Community 25 - "ensure_workflow_definition"
Cohesion: 0.08
Nodes (15): ensure_workflow_definition(), main(), _fmt_seconds(), run(), _time_worked_s(), _FakeNovaActClient, exceptions, ConflictException (+7 more)

### Community 26 - "core/tests/conftest.py"
Cohesion: 0.10
Nodes (12): aws(), ClosingLockHolder, ddb_run_store(), _fake_aws_creds(), fargate(), _host_independent_filesystem_type(), jobs_objects(), jobs_objects_for() (+4 more)

### Community 27 - "test_report_store.py"
Cohesion: 0.04
Nodes (61): device_header_lines(), run_json_doc(), test_console_url_only_for_session_arns(), collect_report_index(), _fmt_ms(), local_path_from_uri(), LocalReportStore, _reason_html() (+53 more)

### Community 28 - "test_cloud_integration.py"
Cohesion: 0.04
Nodes (39): test_explain_cloud_exits_2_without_a_partial_result_when_the_jobs_object_cannot_be_read(), JobsObjectFailure, JobsObjectUnreadable, _ddb_claim(), _ddb_item_type(), _ddb_store(), _entry(), _is_ddb_too_large() (+31 more)

### Community 29 - "CONTRIBUTING（contributor 入口）"
Cohesion: 0.08
Nodes (52): CLAUDE.md（项目约定）, Bash, Claude Code 在本仓库的操作要点, hooks, Workflow, 记忆文件, _doc_rules.py（逐行可判规则与扫描面的唯一源）, test_skill.py（skill 产品面与真值护栏） (+44 more)

### Community 30 - "device_reprobe.mts"
Cohesion: 0.05
Nodes (27): Attempt, Browser, CALL_ORDER, Captured, CaseResult, CaseStatus, ContractCase, ContractFixture (+19 more)

### Community 31 - "test_workers_real_aws.py"
Cohesion: 0.06
Nodes (53): _env(), _injected_mirror(), _insert_positions(), _load_module(), _names(), _outcomes(), _phases_by_case(), _probe_residue() (+45 more)

### Community 33 - "render.py"
Cohesion: 0.03
Nodes (48): _emit_run_list(), _settled_notice(), _wait_notice(), _add_act(), _add_device_evidence(), _add_step(), cloud_unreadable_state_remedy(), _cost_bits() (+40 more)

### Community 34 - "test_worker_variant.py"
Cohesion: 0.03
Nodes (58): ssm_worker_template_path(), ecr_repo_name(), image_tag(), short_digest(), ssm_path(), task_def_name(), worker_image_key(), worker_template_key() (+50 more)

### Community 36 - "LocalRunStore"
Cohesion: 0.04
Nodes (38): _atomic_write_json(), _extras(), _job_extras(), LocalRunStore, mutate(), write(), mutate(), mutate() (+30 more)

### Community 37 - "test_report_dir_in_output.py"
Cohesion: 0.04
Nodes (33): advanced(), another_dir(), _crash_before_reporting(), _gherkai(), given(), _interrupt_on_the_first_line_after_the_report(), _interrupt_right_after_reading_the_report(), _report_dir_of() (+25 more)

### Community 38 - "seed_backend"
Cohesion: 0.04
Nodes (80): _after_mapping_reread(), after_enumeration(), _cleanup(), _final_check_pass(), _held_push(), HookedDdb, HookedEcs, HookedSsm (+72 more)

### Community 39 - "gherkai agent skill 主文"
Cohesion: 0.07
Nodes (40): /code-health-review 入口, /doc-health-review 入口, CLAUDE.md: 项目约定（沟通/文档/代码纪律/工作方式）, doc-diagram 项目级 skill, skill 参考：CLI --json 字段契约, skill 参考：云端后端分工与 variant 交付, skill 参考：确定性 step 的写法, skill 参考：引擎选择与确定性 step 模板 (+32 more)

### Community 40 - "_stream_record"
Cohesion: 0.05
Nodes (20): _stream_record(), test_a_read_failure_fails_only_its_own_record(), _make_api_call(), test_finished_run_gate_keys_on_the_committed_run_status_only(), test_reconciler_advances_a_run_without_the_background_flag(), test_reconciler_ticks_detached_run(), test_reconciler_writes_timestamps_in_compose_clock_format(), test_run_ids_dedup_multi_scope_same_run() (+12 more)

### Community 41 - "test_terminal.py"
Cohesion: 0.03
Nodes (67): _explain_session_views(), _explain_skeleton(), test_explain_skeleton_of_a_device_job_is_zero_only_when_it_never_started(), SessionRecord, append_release_hint(), append_truncation_note(), apply_device_metering(), device_metering() (+59 more)

### Community 42 - "_state"
Cohesion: 0.05
Nodes (29): 小结, 逐条, 隧道（0035）与两种 `submit` 的新流程, 隧道-3（mixed，L）, _bounded_wait_s(), hold_tunnel_for_cloud_run(), map_jobs_to_tunnel(), _one_line() (+21 more)

### Community 43 - "test_user_steps.py"
Cohesion: 0.05
Nodes (39): _ensure_ns_package(), _is_step_file(), load_user_steps(), _module_name(), UserStepsError, _clean_env(), test_broken_steps_dir_makes_capabilities_exit_nonzero(), test_capabilities_shape_and_min_grace_from_injected_act_timeout() (+31 more)

### Community 44 - "JobState"
Cohesion: 0.02
Nodes (100): render_run_state(), project_at(), TerminalStore, _cloud_ended_device_job(), _mk_state(), test_explain_cloud_reads_the_whole_definition_and_lists_a_job_the_ending_write_ended(), test_render_status_shows_run_level_message_in_text_and_json(), test_render_run_state_lists_jobs_and_session_lineage() (+92 more)

### Community 45 - "test_ddb_run_store.py"
Cohesion: 0.03
Nodes (77): RunAlreadyExists, RunCreationUncertain, test_store_without_jobs_objects_reports_missing_wiring_real(), test_ddb_claim_rejected_on_a_run_ended_by_the_error_ending(), test_a_claim_between_its_read_and_write_is_reread_and_the_claimed_job_ends_as_error(), test_a_commit_between_its_read_and_write_keeps_its_terminal_job(), _assert_created(), _client_error() (+69 more)

### Community 46 - "instant_to_iso"
Cohesion: 0.03
Nodes (70): _cutoff_from_claim(), deadline_from_iso(), deadline_of(), job_cutoff(), JobCutoff, overdue_at(), past_deadline(), past_overdue() (+62 more)

### Community 47 - "test_termination_parity.py"
Cohesion: 0.03
Nodes (52): _event_record(), truncate_scope(), line_to_event(), EventLineUnparseable, EventStreamFailed, EventRecord, project_full(), ending_of_stop() (+44 more)

### Community 48 - "skipif"
Cohesion: 0.18
Nodes (5): test_check_existing_dir_raises_other_open_failures_as_they_are(), test_check_report_dir_raises_other_open_failures_as_they_are(), test_darwin_query_failure_cannot_be_judged(), test_darwin_read_back_that_fails_the_sanity_check_cannot_be_judged(), test_linux_reading_without_proc_cannot_be_judged()

### Community 49 - "log"
Cohesion: 0.05
Nodes (18): update_item(), browser_session_timeout_s(), _BrowserSession, _run(), _drain_evidence_uploads(), _enqueue_evidence_shots(), log(), _run_session() (+10 more)

### Community 50 - "device/surface.test.mts"
Cohesion: 0.04
Nodes (32): deleteAppiumSession(), emitAttempted(), finalizeOnce(), ADR-0051, ADR-0052, observedSeconds(), RELEASE_RETRY_DELAY_MS, releaseOne() (+24 more)

### Community 51 - "_runs_items"
Cohesion: 0.10
Nodes (19): _assert_left_alone(), cloud_env(), _report_bytes(), _runs_items(), _seed_a_run_every_recognised_payload_would_change(), test_a_run_ended_after_the_deadline_timer_read_it_keeps_the_result_of_the_other_writer(), list_tasks(), test_a_run_ended_between_the_gate_and_the_advance_is_only_swept() (+11 more)

### Community 52 - "initial_run_state"
Cohesion: 0.07
Nodes (18): initial_run_state(), build_local_event_log(), build_local_stores(), events_db_path(), local_result_store(), now_iso(), advance_local_run(), assemble_local_run() (+10 more)

### Community 53 - "_FakeSdk"
Cohesion: 0.10
Nodes (16): _close_without_interrupt(), _FakeSdk, _start(), test_a_second_close_interrupted_by_ctrl_c_while_waiting_for_the_first_returns_without_raising(), test_a_second_close_waits_until_the_first_one_has_finished(), interrupt(), test_close_disconnects_once_and_later_calls_do_nothing(), test_close_gives_up_when_disconnect_blocks() (+8 more)

### Community 54 - "test_definition_schema.py"
Cohesion: 0.08
Nodes (17): inline_children(), _as_detached_run_in_progress(), _drop_a_target_key(), _release_on_the_second_poll(), _rewrite_schema(), _seed_local_run(), test_background_advancer_advances_the_definition_it_generated_without_reading_it_back(), assemble_then_damage() (+9 more)

### Community 55 - "test_interrupt_model.py"
Cohesion: 0.03
Nodes (46): seen(), _aggregate(), _backoff_interrupted(), _emit_scenario_done_unless_stopped(), _on_signal(), _pid_alive(), _run_scenario(), _start_parent_watchdog() (+38 more)

### Community 56 - "appium.mts"
Cohesion: 0.05
Nodes (30): AppiumConnectorOptions, AppiumSessionArgs, AUTOMATION_NAMES, BROWSER_NAMES, CLIENT_TIMEOUTS, clientOptions(), ClientTimeouts, CommandFailureKind (+22 more)

### Community 57 - "plan"
Cohesion: 0.10
Nodes (18): FeatureSource, plan(), PlanConfig, test_assertion_votes_from_config_propagates_to_all_jobs(), test_cross_file_scope_merge_warns(), test_distinct_uri_ok(), test_duplicate_uri_errors(), test_job_count_is_the_number_after_selection() (+10 more)

### Community 58 - "codex_usage.py"
Cohesion: 0.13
Nodes (20): _catalog(), _context_cell(), _default_sessions_dirs(), _figures(), _locate(), main(), _order_segments(), _pad() (+12 more)

### Community 59 - "guard.test.mts"
Cohesion: 0.07
Nodes (17): adapterWith(), codeError(), FakeElement, FakeExec, FakeServer, fakeWebDriver(), Harness, harness() (+9 more)

### Community 60 - "test_sqlite_event_log.py"
Cohesion: 0.09
Nodes (17): _exit_of(), _log(), _path_of_exactly(), test_a_new_database_has_an_empty_truncation_item(), test_append_and_read_back_events(), test_append_idempotent_same_seq(), test_every_call_closes_its_connection(), test_exit_code_none_stored() (+9 more)

### Community 62 - "kicker_handler"
Cohesion: 0.09
Nodes (12): _assemble(), _backend(), _each_run(), EventBridgeTimeoutWatch, handler(), advance(), kicker_handler(), OneTimeSchedules (+4 more)

### Community 63 - "surface-desktop.mts"
Cohesion: 0.06
Nodes (30): ADR-0033, ADR-0044, AWS_TRANSIENT_NAMES, AWS_TRANSIENT_STATUS, BROWSER_CLOSE_BUDGET_MS, BROWSER_SESSION_TIMEOUT, browserSessionTimeoutS(), CONNECT_BACKOFF_MS (+22 more)

### Community 64 - "manifest.json"
Cohesion: 0.06
Nodes (35): brand_pronunciation, caption_count, caption_sha256, caption_source, deck_file, deck_sha256, duration, emotion (+27 more)

### Community 65 - "evidence.mts"
Cohesion: 0.07
Nodes (36): actionsOf(), buildEvidence(), BuildEvidenceInput, controlItemOf(), deviceKeysOf(), ENGINE, errorTextOf(), EVIDENCE_KIND (+28 more)

### Community 66 - "ArtifactUploader"
Cohesion: 0.09
Nodes (10): ArtifactUploader, _extra_args(), test_bucket_without_logs_dir_fails_loud(), test_from_env_enabled_when_bucket_set(), test_from_env_noop_when_no_bucket(), test_noop_preserves_bare_path_no_symlink_resolve(), test_noop_reports_file_uri_and_no_delete(), test_noop_uploader_enqueue_and_drain_are_immediate() (+2 more)

### Community 67 - "_runs_stream_record"
Cohesion: 0.06
Nodes (21): _run_timer_calls(), _runs_stream_record(), _seed_finished_run(), _seed_finished_run_from(), _terminal_modify(), test_a_batch_with_both_records_of_a_finished_run_passes_the_gate_once(), test_a_claim_stopped_by_its_own_first_write_still_starts_the_task_and_arms_its_timer(), test_a_run_timer_that_cannot_be_armed_does_not_hold_up_the_first_advance_and_fails_its_record() (+13 more)

### Community 68 - "_is_transient_network"
Cohesion: 0.12
Nodes (26): _is_transient_client_error(), _is_transient_network(), _client_error(), _target_closed(), test_agentcore_permanent_wrapping_chain_not_transient(), test_agentcore_startfailed_wrapping_chain_is_transient(), test_client_error_5xx_status_is_transient(), test_client_error_throttling_is_transient() (+18 more)

### Community 69 - "warmup.mts"
Cohesion: 0.05
Nodes (42): ADR-0044, ADR-0052, attempt(), AttemptResult, createDeviceWarmup(), DeviceWarmupDeps, findWarmupMarker(), leaveWarmupPage() (+34 more)

### Community 70 - "test_event_field_mutations.py"
Cohesion: 0.07
Nodes (15): Cloud, field_paths(), nested(), Runner, cloud(), _db_rows(), _given(), _outcomes() (+7 more)

### Community 71 - "run_foreground"
Cohesion: 0.11
Nodes (18): _cli_docs(), _clock(), comparable(), _details(), disagreements(), _explain_recovered(), _local_outputs(), _main() (+10 more)

### Community 72 - "probe.test.mts"
Cohesion: 0.12
Nodes (6): fakeSession(), HERE, ADR-0052, probeWith(), Script, Step

### Community 73 - "argparse"
Cohesion: 0.07
Nodes (30): _finite_float(), _positive_int(), main(), NoRedirect, APIError, download_subtitles(), main(), NoRedirect (+22 more)

### Community 74 - "test_subprocess_engine.py"
Cohesion: 0.03
Nodes (65): _join_pumps(), _pump_log(), _read_events(), _reset_scope_colors(), _scope_color(), SubprocessEngine, EventRecordWriteFailed, _assert_process_gone() (+57 more)

### Community 75 - "_ev"
Cohesion: 0.24
Nodes (7): _ev(), _rejected(), test_scope_done_optional_fields_come_and_go_together(), test_session_closed_keeps_null_observed_distinct_from_zero_and_carries_provider_minutes(), test_session_closed_observed_s_must_be_a_finite_nonnegative_number_or_absent(), test_session_events_reject_unknown_enums_and_missing_pairing_key(), test_session_opened_parses_all_origins_and_opaque_device()

### Community 76 - "main"
Cohesion: 0.02
Nodes (73): _capabilities(), main(), _install_browser_client(), _RecUploader, test_exception_path_drains_and_still_raises(), test_network_exhausted_path_drains(), test_scope_end_drains_before_flush(), test_stop_signal_path_drains_after_session_release() (+65 more)

### Community 77 - "core/tests/test_redact.py"
Cohesion: 0.14
Nodes (9): redact_deep(), redact_secrets(), test_fixture_covers_all_three_rules(), test_json_field_boundary_is_not_crossed(), test_none_passes_through(), test_redact_deep_recurses_values_and_leaves_keys_and_non_strings(), test_redact_deep_scalars(), test_redact_secrets_cases() (+1 more)

### Community 78 - "test_ending_and_commit_writes.py"
Cohesion: 0.06
Nodes (34): _claim(), _create(), _done(), _session_by_job_write(), test_a_job_write_after_an_end_run_changes_nothing(), test_a_job_write_for_a_job_outside_the_run_writes_nothing(), test_a_job_write_replaces_the_model_keys_of_its_entry(), test_a_late_running_write_does_not_reopen_a_committed_job() (+26 more)

### Community 79 - "../lib/tunnel-warmup.mjs"
Cohesion: 0.09
Nodes (24): EXTRA_HTTP_HEADERS_ENV, INCOMPLETE_DEFINITION_MESSAGE, leaveWarmupPage(), ADR-0028, ADR-0039, ADR-0051, reasonOf(), SESSION_WARMUP_KEY (+16 more)

### Community 80 - "test_report_dir_length.py"
Cohesion: 0.09
Nodes (16): _name_too_long(), new_run_id(), report_dir_too_long(), ReportDirNameTooLong, ReportDirPathTooLong, test_new_run_id_takes_its_time_prefix_from_the_given_instant(), _path_of(), test_a_level_of_one_hundred_chinese_characters_is_answered_by_the_filesystem() (+8 more)

### Community 81 - "test_user_docs.py"
Cohesion: 0.05
Nodes (29): changelog_unreleased(), final_transcript(), prose_lines(), wording_scope(), _absolute(), _default_model_claims(), _default_model_ids(), _link_targets() (+21 more)

### Community 82 - "test_settle_cloud.py"
Cohesion: 0.06
Nodes (24): _client_not_found(), _main(), _spy_settles(), test_cloud_explain_exits_2_when_the_run_state_is_there_and_the_submission_record_is_not(), test_cloud_explain_says_the_same_thing_about_an_aws_error_on_any_read_of_the_runs_table(), test_cloud_explain_wait_command_runs_as_given_with_a_non_default_report_prefix(), test_cloud_settle_runs_checks_the_index_before_listing(), denied() (+16 more)

### Community 83 - "shutil"
Cohesion: 0.09
Nodes (34): assert_no_installed_skill(), assert_prepared(), assert_stage_isolated(), _cli_main_digest(), copy_fixture(), fail(), integrity_check(), main() (+26 more)

### Community 84 - "_make_run"
Cohesion: 0.06
Nodes (20): local_target(), _InterposedDirs, _make_run(), test_a_copied_run_dir_is_reported_under_its_own_name(), test_a_definition_that_cannot_be_read_only_counts_when_the_run_is_unfinished(), test_a_definition_that_does_not_match_the_state_leaves_the_run_settled_without_a_report(), test_a_local_end_write_that_fails_is_uncertain(), test_a_named_detail_that_cannot_be_read_leaves_the_run_settled_without_a_report() (+12 more)

### Community 85 - "Provider"
Cohesion: 0.04
Nodes (16): readonly_flag_conflict(), Provider, test_a_bad_profile_exits_2_at_the_entry_not_a_traceback(), test_app_command_uses_current_interpreter_and_module(), test_bootstrap_without_resolvable_region_exits_2(), test_contributed_flag_surface_is_exactly_the_provider_specific_set(), test_delete_worker_is_a_documented_placeholder(), test_generated_cdk_json_carries_app_and_feature_flags_verbatim() (+8 more)

### Community 86 - "run_scope.py"
Cohesion: 0.03
Nodes (39): JobSource, _argument_text(), _attach_evidence(), _attach_traj_refs(), _clean_cell(), _collect_traj(), _cost_from_result(), _DeterministicCtx (+31 more)

### Community 87 - "workers_real_aws/conftest.py"
Cohesion: 0.11
Nodes (15): env_region(), _parse(), _problem_line(), pytest_configure(), pytest_runtest_logreport(), pytest_runtest_makereport(), pytest_runtest_protocol(), pytest_sessionfinish() (+7 more)

### Community 88 - "test_ddb_error_ending.py"
Cohesion: 0.06
Nodes (20): _is_integral_number(), _job_state_from_item(), _run_state_from_item(), RunStateUnreadable, StateCommonPart, _create(), _key(), other() (+12 more)

### Community 89 - "README Video Specs"
Cohesion: 0.08
Nodes (24): readme_video, anonymous_playback, audio_samples_and_timestamps_preserved, bytes, caption_bar_height, caption_boundary_frames_checked, caption_count, caption_font (+16 more)

### Community 90 - "TypeScript Build Config"
Cohesion: 0.11
Nodes (17): compilerOptions, declaration, esModuleInterop, exactOptionalPropertyTypes, forceConsistentCasingInFileNames, lib, module, moduleResolution (+9 more)

### Community 91 - "evidence.test.mts"
Cohesion: 0.09
Nodes (23): build(), DESKTOP_SNAP, desktopSeam(), DEVICE_AI_SNAP, dumpAgent(), exec(), fileRef(), FIXTURE (+15 more)

### Community 92 - "../device/limits.mjs"
Cohesion: 0.05
Nodes (38): ADDRESS_CAPTURE_BUDGET_MS, APP_PRESIGN_EXPIRES_S, BUSY_BACKOFF_CAP_MS, BUSY_BACKOFF_INITIAL_MS, CONTROLS_CAPTURE_BUDGET_MS, CONTROLS_MAX_ITEMS, DEEP_LINK_FOREGROUND_POLL_ATTEMPTS, DEEP_LINK_FOREGROUND_POLL_INTERVAL_MS (+30 more)

### Community 93 - "Composition Root Architecture"
Cohesion: 0.11
Nodes (23): build_cloud_stores（云端三 store 装配）, build_engines（SubprocessEngine 注册表）, build_fargate_engines（云端执行引擎接线点）, build_local_stores（本地三 store 装配）, cli/gherkai_cli（纯皮：argparse + 渲染 + 分派）, compose.py（可复用组合根 / 引擎注册表）, 执行核心库 core/（窄腰，零引擎依赖）, 决策 A：--backend cloud = 存储上云 + Fargate 执行（单一选项） (+15 more)

### Community 94 - "test_project_config.py"
Cohesion: 0.04
Nodes (73): _add_config_flag(), _add_selection_flags(), _build_parser(), _tunnel_providers(), apply_project_config(), configurable_keys(), convert_config_value(), fail() (+65 more)

### Community 95 - "test_settle.py"
Cohesion: 0.08
Nodes (25): RecordFailure, _aws_error(), _client_error(), _fixed_clock(), _is_state(), _raising_once(), _record_errors(), test_a_botocore_error_that_is_a_value_error_is_a_record_failure_not_a_malformed_definition() (+17 more)

### Community 96 - "test_adr_hygiene.py"
Cohesion: 0.09
Nodes (20): _adrs(), _imports_tool_notes(), _rel(), _status_line(), _superseders(), test_adr_has_standard_status_head(), test_ai_side_docs_avoid_coined_compounds(), test_ai_side_docs_take_only_tracked_skills() (+12 more)

### Community 97 - "Video Material Files"
Cohesion: 0.09
Nodes (22): bytes, sha256, files, chapters.md, gherkai-value-method-v12-materials.zip, gherkai-value-method-v12.mp4, gherkai-value-method-v12.pptx, gherkai-value-method-v12.srt (+14 more)

### Community 98 - "local_target"
Cohesion: 0.12
Nodes (15): now(), _Child, children(), advancer(), settler(), _run(), _state_bytes(), test_a_dry_run_writes_nothing_and_another_process_gets_the_lock_at_once() (+7 more)

### Community 99 - ".acquireSteps"
Cohesion: 0.13
Nodes (3): AcquireBudget, Budget, reasonOf()

### Community 100 - "test_provider.py"
Cohesion: 0.04
Nodes (66): _AbsentEngine, _app_context_keys(), _argv(), _context_pairs(), _ctx(), _deploy(), _guard(), _parse() (+58 more)

### Community 101 - "test_event_bounds.py"
Cohesion: 0.05
Nodes (43): bound_event(), bound_text(), utf8_bytes(), _where(), EventSink, redact_secrets(), _emit_step_done(), _logs() (+35 more)

### Community 102 - "决策"
Cohesion: 0.13
Nodes (15): 0048. 测试目标：设备与界面类型两个维度、`@device` 与 `@app` 标签、core 的执行前预检, 1. 测试目标由三个正交维度描述：engine、device、ui_kind, 2. 两个 scope 级 tag：`@device` 与 `@app`, 3. core 的三处改动, 4. 目标不受支持时的拒绝：由能力自述决定，消息给出改法, 5. plan 的标注, 6. 运行期网页上下文不可用：声明了前提的确定性 step 记 error，不转 AI, 7. 应用目标上的导航 step 与落点核对规则 (+7 more)

### Community 103 - "Run Store Persistence Ports"
Cohesion: 0.14
Nodes (20): Commit-point Write Order (data plane first), RunStore.create_run(), DDB Single-Table Schema (run_id + item_type), DynamoDBRunStore, Cloud Failure Exit Code Layering, RunStore.finalize_run(), RunState high_water_mark Conditional Write, JobSink Port (+12 more)

### Community 104 - "_ask_worker"
Cohesion: 0.08
Nodes (12): _ask_worker(), RunListIndexUnavailable, scrubbed_environ(), WorkerNotFoundError, WorkerSelfDescribeError, WorkerUnavailableError, _fake_store_ctors(), _rec() (+4 more)

### Community 105 - "test_codex_review.py"
Cohesion: 0.18
Nodes (27): _brief(), _case_insensitive(), _record(), _run(), _stdin_for(), test_appendix_follows_the_brief_bytes_and_the_brief_file_is_unchanged(), test_disposition_line_is_the_name_a_colon_and_one_of_the_values(), test_each_of_the_five_dispositions_is_accepted() (+19 more)

### Community 106 - "决策"
Cohesion: 0.10
Nodes (19): 0049. worker 能力自述增键：`targets`、step 级 `targets` 与 `max_session_s`, 1. 增键不给 worker 协议版本加号，在既有版本上增键, 2. 顶层 `targets` 必有；step 级缺键即「只在 desktop / web 上有实现」, 3. step 实际可用目标是句柄声明与 worker `targets` 的交集, 4. `max_session_s`：目标的单次会话上限，由 worker 从自己的常量算出, 5. `min_grace_s` 保持顶层单值, 6. 各消费点的呈现, 7. 云端提交时按镜像的能力核对，worker 在建会话前按自己的 `targets` 再自检 (+11 more)

### Community 107 - "决策"
Cohesion: 0.12
Nodes (17): 0052. Appium 界面适配与平台差异处理, 1. 平台差异分三层处理，设备代码不出现系统版本号与机型名, 2. 界面接缝：run-scope 只通过一个接口操作被测对象, 3. 设备模块的划分, 4. 驱动适配器：平台专属命令只在这里出现, 5. 能力探测：每会话一次，能力结论缓存、上下文句柄每次重新定位, 6. 固定规则, 8. 护栏 (+9 more)

### Community 108 - "interface.mts"
Cohesion: 0.05
Nodes (35): AdapterEntry, adapterRegistry(), AppiumInterfaceConfig, autoDismissKeyboardDescription(), decodeXmlEntities(), descendantsOf(), DeviceAgentArgs, DISMISS_KEYBOARD_ACTION (+27 more)

### Community 109 - "Job"
Cohesion: 0.04
Nodes (56): _device_keys_for_explain(), explain_to_dict(), render_explain_text(), render_text(), test_explain_cloud_reads_evidence_from_s3(), test_explain_to_dict_drops_unmatched_scopes_and_keeps_job_fact(), _ended_run(), _explain_doc() (+48 more)

### Community 110 - "pathlib"
Cohesion: 0.08
Nodes (16): expected_rows(), matrix_rows(), test_matrix_lists_exactly_the_two_engines(), test_matrix_rows_for_novaact_match_the_worker_self_description(), test_matrix_target_names_are_the_product_labels(), docs/internals/cli-json-contract.md（机读字段级参考页）, main(), render() (+8 more)

### Community 111 - "app.mts"
Cohesion: 0.08
Nodes (26): APP_LAUNCH_SELF_EXIT_MESSAGE, APP_OBJECT_FORBIDDEN_MESSAGE, APP_OBJECT_MISSING_MESSAGE, APP_RESTART_SELF_EXIT_MESSAGE, APP_STATE, AppControl, appHandle(), AppObjectCheck (+18 more)

### Community 112 - "codex_usage.py"
Cohesion: 0.09
Nodes (16): collect(), main(), BadLine, _complete_objects(), load(), main(), _parse_line(), _scan_string() (+8 more)

### Community 113 - "test_local_run_store_lock.py"
Cohesion: 0.08
Nodes (22): _CloseAtOnce, _meta(), _pending(), _run_together(), _snapshot(), test_a_run_directory_removed_right_before_a_record_is_read_reads_as_no_run(), read_bytes(), read_text() (+14 more)

### Community 114 - "parametrize"
Cohesion: 0.06
Nodes (21): ssm_device_farm_project_path(), _assert_record_read_hint(), _cli_version_verb_call(), _record_target_resolutions(), test_deploy_unreadable_project_record_exits_2_without_resolving(), test_diff_exits_2_when_verifying_the_recorded_project_fails_otherwise(), test_malformed_project_record_command_carries_only_a_profile_the_user_gave(), test_malformed_project_record_exits_2_and_names_the_parameter() (+13 more)

### Community 115 - "06-devicefarm-appium.mts"
Cohesion: 0.10
Nodes (59): amapSteps(), androidAppTypingProbe(), AppiumInterface, appSteps(), capProbe(), caps(), connect(), deeplinkCase() (+51 more)

### Community 116 - "test_each_combination_gets_its_reason_and_only_the_settled_ones_write"
Cohesion: 0.12
Nodes (7): _batch_root(), _Holder, _lock_unavailable(), _replace_with_file(), _set_definition(), test_each_combination_gets_its_reason_and_only_the_settled_ones_write(), test_the_result_carries_what_the_decision_used()

### Community 117 - "test_devicefarm.py"
Cohesion: 0.12
Nodes (9): verify_project(), test_module_never_creates_or_stops_sessions(), test_network_error_propagates_without_listing(), test_verify_project_access_denied_is_classified(), test_verify_project_existing_project_is_true(), test_verify_project_network_error_propagates(), test_verify_project_not_found_is_false_without_listing_or_creating(), test_verify_project_other_client_errors_propagate_unchanged() (+1 more)

### Community 118 - "with"
Cohesion: 0.06
Nodes (33): with, body_path, build-args, cache, cache-dependency-glob, cache-dependency-path, context, enable-cache (+25 more)

### Community 119 - "tunnel_warmup.py"
Cohesion: 0.07
Nodes (17): _leave_warmup_page(), _one_line(), _wait_for_marker(), warmup_session(), WarmupFailure, WarmupStopped, _error_text(), _one_line() (+9 more)

### Community 120 - "no-device-deps.test.mts"
Cohesion: 0.06
Nodes (28): busyBackoffMs(), flushTree(), mkLogDir(), mkShots(), ADR-0029, ADR-0039, ADR-0042, ADR-0051 (+20 more)

### Community 121 - "推进权与状态投影：ADR 写回的结果与实装线索"
Cohesion: 0.06
Nodes (23): documenting 清单（ADR 0048 到 0053 第 7 类内容的汇总）, 移动真机支持（1.5）：实施进度总纲, 遗留项, owner 定的写回口径, owner 的裁定与落实, 另一家模型核落到位, 各批用时与轮数, 实装之前的一批：Status 头清理 (+15 more)

### Community 122 - "test_event_log_recording.py"
Cohesion: 0.08
Nodes (17): _job(), _StubEngine, _StubHandle, test_an_exit_record_that_cannot_be_written_leaves_one_log_line_and_does_not_interrupt(), record_exit(), test_exit_recorder_serializes_the_stop_thread_and_the_event_thread(), test_exit_recorder_serializes_the_truncation_item_and_the_exit_code(), record_exit() (+9 more)

### Community 123 - "test_tunnel_cli.py"
Cohesion: 0.02
Nodes (117): advanced(), _assert_ended_by_the_interrupt(), _at_or_inside(), _break_assembly(), _break_reconcile_log(), Clock, _cloud_submit_argv(), _ended_by_the_interrupt_line() (+109 more)

### Community 124 - "test_skill.py"
Cohesion: 0.04
Nodes (38): bare_flags(), is_placeholder(), skill_markdown_files(), _entries(), test_each_entry_is_term_definition_and_avoid_words(), test_glossary_has_entries(), _all_command_spans(), _allowed_flags() (+30 more)

### Community 125 - "_as_list"
Cohesion: 0.08
Nodes (23): _all_actions(), _as_list(), _bucket_lifecycle_rules(), _grants(), _role_statements(), _scheduler_role(), _sorted_statements(), _statements_with() (+15 more)

### Community 126 - "run-scope.test.mts"
Cohesion: 0.04
Nodes (39): abortableAgent(), ANDROID_WEB, DESKTOP, desktopFactory(), desktopHooks(), desktopSeam(), deviceSeam(), econnreset() (+31 more)

### Community 127 - "0054. 运行期限、生命期锁与 run 处置：每个 run 遵守由 job 预算推出的期限；本机 run 由持有生命期锁的进程推进，死活由锁回答；run 结束之后记录不变、不再接受新的认领；管它的进程不在了、或已过期限加 300 秒的 run 可由处置方结束"
Cohesion: 0.33
Nodes (6): 0054. 运行期限、生命期锁与 run 处置：每个 run 遵守由 job 预算推出的期限；本机 run 由持有生命期锁的进程推进，死活由锁回答；run 结束之后记录不变、不再接受新的认领；管它的进程不在了、或已过期限加 300 秒的 run 可由处置方结束, 实测项（实装时逐项核，结果内联回这里）, 背景与问题, 被拒方案, 边界与已知局限, 重议闸门

### Community 128 - "test_app_upload.py"
Cohesion: 0.17
Nodes (13): AppLocation, ensure_app_object(), _file(), _S3, _S3Redirecting, test_403_on_head_is_a_permission_error_and_other_errors_propagate(), test_ensure_app_object_returns_the_last_signing_region_and_unregisters_on_every_path(), test_first_upload_failure_is_a_product_error_not_a_raw_exception() (+5 more)

### Community 129 - "_sigint_right_after_restoring_it"
Cohesion: 0.29
Nodes (3): _sigint_right_after_restoring_it(), test_settle_runs_interrupted_right_after_restoring_leaves_no_handler_behind(), test_status_wait_interrupted_right_after_restoring_says_what_it_did()

### Community 130 - "probe.mts"
Cohesion: 0.06
Nodes (39): defaultDeviceParts(), applicationLongEdge(), AttemptFailure, ensureNative(), execScreenshot(), firstApplication(), log(), lostOutcome() (+31 more)

### Community 131 - "Media Conversion Verification"
Cohesion: 0.14
Nodes (14): verification, audio_and_subtitle_samples_and_timestamps_preserved, bookends, caption_count, caption_text_and_timing_match_video, chapters_unchanged, complete_decode, minimum_slide_ssim (+6 more)

### Community 132 - "package.json"
Cohesion: 0.03
Nodes (100): ADR-0010, ADR-0012, bin, gherkai-worker-midscene, dependencies, @aws-crypto/sha256-js@^5.2.0, @aws-sdk/client-bedrock-agentcore@^3.1074.0, @aws-sdk/client-device-farm@^3.1150.0 (+92 more)

### Community 133 - "test_artifact_upload.py"
Cohesion: 0.08
Nodes (23): _Calls, _shots(), test_concurrent_report_ref_and_queue_share_uploaded_set(), test_content_type_suffix_match_is_case_insensitive(), test_drain_is_bounded_returns_false_while_item_in_flight(), test_drain_timeout_abandons_queue_silently(), test_enqueue_uploads_in_background_with_same_key_as_ref_for(), test_evidence_screenshot_and_json_content_types() (+15 more)

### Community 134 - "os"
Cohesion: 0.07
Nodes (16): atomic_write_json(), atomic_write_text(), hit_vanished_dir(), _write_then_replace(), ReportStore adapters (local / s3), ResultStore adapters (local / s3), _page(), test_concurrent_reader_never_sees_empty_or_truncated_text() (+8 more)

### Community 135 - "RetryingResultStore"
Cohesion: 0.11
Nodes (8): RetryingResultStore, _FlakyStore, _jr(), test_errors_other_than_oserror_are_not_retried(), test_one_failure_then_success_waits_one_second_and_keeps_the_id(), test_persistent_failure_tries_four_times_and_raises_the_last_error(), test_reads_and_preflight_are_passed_through(), test_retry_over_the_local_store_writes_one_file_under_the_given_id()

### Community 136 - "AppiumInterface"
Cohesion: 0.12
Nodes (10): 7. Midscene 复用边界, AppiumInterface, createAppiumInterface(), DeviceAdapter, dismissKeyboardDescription(), isNoDismissControlError(), keyboardNotDismissedMessage(), keyboardNotHiddenLogLine() (+2 more)

### Community 137 - "DynamoDB Events Transport ADR"
Cohesion: 0.18
Nodes (13): DynamoDB 共享 events 表作 events-out 传输, EventSink（可注入事件出口）, events 表键设计 PK=run_id#scope_id, SK=seq, events item TTL 自动过期（7 天 expires_at）, 读一致性（流式期 EC 游标 + 终读强一致）, 被拒方案：DynamoDB Streams（同步 run 语境）, 被拒方案：MSK（Kafka）, 被拒方案：SQS FIFO per-run 队列 (+5 more)

### Community 138 - "instant_to_iso"
Cohesion: 0.04
Nodes (39): CloudLauncher, TimeoutWatch, DdbEventLog, events_pk(), _expiry_setup(), _FakeStartEngine, _job(), _meta() (+31 more)

### Community 139 - "决策"
Cohesion: 0.17
Nodes (12): 0053. 项目配置文件 gherkai.toml, 1. 文件定位：只有运行侧 CLI 读它，读出的值解析成具体值随 Job 走, 2. 取值顺序：选项、环境变量、配置文件、内建默认依次优先, 3. 节与键, 4. 设备选择要求显式，筛选的挑选规则确定, 5. 与 ADR 0044 覆盖链的关系：worker 侧覆盖项不进配置文件, 6. 护栏, 决策 (+4 more)

### Community 140 - "ArtifactUploader"
Cohesion: 0.12
Nodes (16): CONTENT_TYPES, contentTypeFor(), DEVICE_SESSION_BASENAME, ADR-0016, ADR-0024, ADR-0028, ADR-0029, ADR-0032 (+8 more)

### Community 141 - "_seed_run"
Cohesion: 0.04
Nodes (37): test_list_runs_json_keys_are_documented(), _cloud_list_runs_env(), make_table(), _list_runs_json(), _listing(), _pin_now(), _seed_listing_fixture(), _seed_run() (+29 more)

### Community 142 - "handoff.py"
Cohesion: 0.10
Nodes (21): AdvancerInput, AdvancerReport, _decode(), decode_advancer_input(), decode_advancer_report(), decode_watch_input(), _encode(), encode_advancer_input() (+13 more)

### Community 143 - "main"
Cohesion: 0.04
Nodes (57): session_request_name(), _Answer, _assert_paired(), _check_wire_shape(), _Client, _closed(), _Cm, _job() (+49 more)

### Community 144 - "Stateless Run Core Model"
Cohesion: 0.21
Nodes (12): detached.py（local 无状态批量运行宿主）, EventLog port（无状态推进的写模型）, Job（提交给执行面的单元 = Scope）, JobResult（持有 Job 的判定结果）, Launcher port（CAS 抢占后起一个 job）, project.py（events → RunState/JobResult 纯归约投影）, reconcile.py（无状态推进 tick）, RunMeta（definition：前置身份 + Job[]） (+4 more)

### Community 145 - "test_evidence.py"
Cohesion: 0.03
Nodes (67): act_evidence(), _actions(), ActRecord, _calls(), _decode_data_url(), _kwargs(), read_trajectory(), scenario_key() (+59 more)

### Community 146 - "argument.mts"
Cohesion: 0.43
Nodes (6): argumentText(), buildInstruction(), cleanCell(), ADR-0024, StepArgument, unquote()

### Community 147 - "test_user_facing_messages.py"
Cohesion: 0.04
Nodes (36): _allowed_filesystems_text(), _filesystem_rejected_message(), _run_record_failure(), _settled_but_not_shown(), say(), _unended_run_remedy(), _assigned_names(), _client_error() (+28 more)

### Community 148 - "schedule.py"
Cohesion: 0.03
Nodes (41): WorkerExitError, WorkerNetworkError, severity(), RunRecord, _aggregate(), _AbortFlag, _EndedElsewhere, _Heartbeat (+33 more)

### Community 149 - "session.test.mts"
Cohesion: 0.07
Nodes (19): ADR-0051, assertCommonClassification(), Call, CHOICE, connectionReset(), FAKE_CREDS, FakeClock, FakeFarm (+11 more)

### Community 150 - "0050. 确定性 step 多句柄注册与测试分层"
Cohesion: 0.20
Nodes (10): 0050. 确定性 step 多句柄注册与测试分层, 1. 注册面：handler 位置按句柄种类分键, 3. 测试分层, 4. 写作方法（进 user guide 与 agent skill）, 5. 延后：确定性 step SDK, 决策, 实测依据, 背景与问题 (+2 more)

### Community 151 - "wire.py"
Cohesion: 0.06
Nodes (37): EventProtocolViolation, _argument_to_json(), _bad(), _check_encodable(), _check_opaque_contents(), _cost(), decode_event_line(), _echo() (+29 more)

### Community 152 - "_resend_applied_end_write"
Cohesion: 0.11
Nodes (12): _entry(), _Raw, _resend_applied_end_write(), make(), resend_once(), throttle(), make(), update_item() (+4 more)

### Community 153 - "deploy"
Cohesion: 0.07
Nodes (26): concurrency, cancel-in-progress, group, environment, if, permissions, runs-on, steps (+18 more)

### Community 154 - "_device_explain_job"
Cohesion: 0.10
Nodes (20): _cloud_run_with_two_aborted_device_jobs(), _device_closed(), _device_explain_job(), _device_opened(), _run_ended_while_running(), _run_records(), test_explain_cloud_read_failure_gives_every_job_of_the_read_the_same_reason(), test_explain_cloud_takes_the_sessions_of_a_job_ended_while_running_from_the_events_table() (+12 more)

### Community 155 - "progress"
Cohesion: 0.04
Nodes (36): progress(), resolve_local_app_bucket(), _cloud_skew_gate(), _cloud_target(), _cmd_list_runs(), _list_runs_cloud(), _merge_run_listings(), _run_noun() (+28 more)

### Community 156 - "ref_node_assert"
Cohesion: 0.03
Nodes (56): crossRegionStore(), FAKE_CREDS, LOC, ADR-0050, ADR-0051, ADR-0052, offlineClient(), regionalClient() (+48 more)

### Community 157 - "test_settle_runs.py"
Cohesion: 0.09
Nodes (22): _full_pipe(), _read_all(), _signal_while_writing_the_output(), test_run_writes_its_whole_summary_while_the_handler_is_installed(), test_settle_runs_writes_its_whole_output_while_the_handler_is_installed(), test_status_wait_writes_its_whole_display_while_the_handler_is_installed(), _alive(), _child_env() (+14 more)

### Community 158 - "SqliteEventLog"
Cohesion: 0.08
Nodes (5): make_raw_sink(), SqliteEventLog, test_a_database_path_of_exactly_the_limit_opens_with_this_interpreters_sqlite(), test_records_reads_events_and_exits_from_one_snapshot(), _boom_stateless()

### Community 159 - "_submit_cloud"
Cohesion: 0.05
Nodes (25): _cloud_create_failed(), _cloud_create_uncertain(), _cloud_locator(), _cloud_submit_interrupted(), _end_before_start_failed(), _end_interrupted_before_start(), _ended_elsewhere_notice(), _interrupt_prompt() (+17 more)

### Community 160 - "test_lambda_handlers.py"
Cohesion: 0.04
Nodes (31): _claimed_detached_run(), _described(), _detail_with_times(), _exit_item(), _iso_z(), _legal_payloads(), _malformed_payloads(), _stopped_detail() (+23 more)

### Community 161 - ".feature (Gherkin 用例)"
Cohesion: 0.09
Nodes (28): gherkai destroy, 停止宽限下限由引擎 worker 报告, --max-concurrency 默认值 4, Midscene 默认模型 us.openai.gpt-5.6-terra, Nova Act 固定模型版本 nova-act-v1.0, gherkai deploy push-worker / list-workers, rich 渲染的人读输出, AI step（默认执行路径） (+20 more)

### Community 162 - "ddb_capacity.py"
Cohesion: 0.07
Nodes (24): _capacity_entries(), _cell(), _create_and_write(), _fmt(), json_report(), _line(), main(), _outcome_text() (+16 more)

### Community 163 - "Graphify Refresh Script"
Cohesion: 0.28
Nodes (8): GRAPHIFY_API_TIMEOUT, GRAPHIFY_BEDROCK_MODEL, GRAPHIFY_LLM_TEMPERATURE, GRAPHIFY_MAX_OUTPUT_TOKENS, PYTHONHASHSEED, graphify_refresh.sh script, step(), usage()

### Community 164 - "InlineChildren"
Cohesion: 0.14
Nodes (5): _feature(), _HoldAfterFirstLine, main(), _no_real_sdk(), FakeTunnel

### Community 165 - "job-source.mts"
Cohesion: 0.13
Nodes (11): Job, JOB_KEYS, JobApp, JobDeviceRequest, JobSource, JobTargetShape, Missing, ADR-0016 (+3 more)

### Community 166 - "read-points.test.mts"
Cohesion: 0.07
Nodes (43): ASSIGNMENT_OPERATORS, capabilitiesReads(), COMPARISON_OPERATORS, declarationNamed(), deviceFarmClientSites(), deviceSdkValueImports(), EQUALITY_OPERATORS, Exemption (+35 more)

### Community 167 - "Cooperative Stop Design"
Cohesion: 0.25
Nodes (8): 建连早期误报 engine_error 根治, handler 内零 I/O（只置标志 + 记信号号）, 安全点按「单元完成度」判定丢弃, Nova worker flag-only 协作式停止, 被拒方案：asyncio 化消除 greenlet, 被拒方案：handler raise _Terminated 穿透 with, 泄漏兜底：AgentCore 原生 session TTL, SIGINT（Ctrl-C）纳入 flag-only handler

### Community 169 - "harness.py"
Cohesion: 0.04
Nodes (42): AdaptedEcs, after_each_test(), aws(), _aws_env(), _batch_put(), _client_config(), _conftest(), _delete_repo() (+34 more)

### Community 170 - "test_names_schedules.py"
Cohesion: 0.12
Nodes (9): job_timeout_schedule_name(), run_timer_schedule_name(), schedule_group_name(), _schedule_name(), test_job_timeout_schedule_name_is_the_base_and_a_fixed_length_digest_without_prefix(), test_run_timer_kinds_are_exactly_deadline_and_overdue_and_others_are_rejected(), test_run_timer_schedule_name_is_the_base_and_a_fixed_length_digest_without_prefix(), test_schedule_group_name_carries_the_prefix() (+1 more)

### Community 171 - "adapters.contract.test.mts"
Cohesion: 0.07
Nodes (24): ADAPTERS, ContractCase, ContractFixture, FIXTURES, flatten(), FOREGROUND_POLL, guarded(), HIDE_METHODS (+16 more)

### Community 172 - "parametrize"
Cohesion: 0.06
Nodes (15): _end_the_run_or_drop_its_state(), _RemainingMs, test_handle_timeout_reports_the_run_as_over_when_it_ends_during_the_wait(), change_once(), test_handle_timeout_reports_the_run_as_over_when_the_recheck_reads_it_ended_or_gone(), test_handle_timeout_stops_only_after_reading_a_time_strictly_later_than_the_cutoff(), test_handle_timeout_wait_count_is_bounded_wherever_the_clock_is_stuck(), test_kicker_job_timeout_does_nothing_else_when_the_gate_does_not_admit() (+7 more)

### Community 173 - "Engine Port & Job Planning"
Cohesion: 0.33
Nodes (7): Engine port（run_scope → WorkerHandle + Event 迭代器）, FargateEngine adapter, JobSource（可注入 job 入口）, pipe 传输实现 die（worker I/O 边缘必改）, Job（一个 scope = 一个会话边界）, plan 模块（.feature → Job 列表）, select 谓词（scenario 筛选）

### Community 174 - "Scope Tag Parsing"
Cohesion: 0.29
Nodes (7): engine 解析（scope 级）, id 派生（scopeId / scenarioId 关联键）, 一个 scenario 多个 @scope 值 → 报错, scope seam（tag 分组 + engine 校验）, scope 全局命名空间（跨文件合并，撞名 warning）, timeout 解析（@timeout:N → Job.timeoutS）, uri 互异契约（重复 uri → 报错）

### Community 175 - "SubprocessWorkerHandle"
Cohesion: 0.11
Nodes (4): _ExitRecorder, _recording_events(), _RecordingHandle, SubprocessWorkerHandle

### Community 176 - "textui.py"
Cohesion: 0.09
Nodes (19): _as_text(), _console(), output_width(), plain(), render_table(), render_tree(), walk(), _stdout_is_tty() (+11 more)

### Community 177 - "test_project.py"
Cohesion: 0.03
Nodes (92): test_format_event_renders_session_events_without_endpoints(), ScenarioDone, ScopeDone, ScopeStarted, SessionClosed, SessionOpened, StepStarted, NonTerminalSnapshot (+84 more)

### Community 178 - "Graceful Stop Contract"
Cohesion: 0.33
Nodes (6): act 有界返回（per-act timeout）, 引擎经 --capabilities 自报 min_grace_s, FargateWorkerHandle.stop → StopTask, grace 不对称（subprocess 运行期传参 vs Fargate stopTimeout）, grace 硬约束（grace ≥ ACT_TIMEOUT_S + margin）, 机制层：Engine adapter / WorkerHandle 把停翻成机制

### Community 179 - "Worker Termination Contract"
Cohesion: 0.33
Nodes (6): 事件流结束信号 / 存活判定迁移, exitCode 落值延迟与 MISSING 第三态, 未来演进：显式 core→worker 控制通道, Midscene worker 有序显式 cleanup handler, 逻辑层：schedule 经 worker 句柄请求停（handle.stop）, 终止契约（core 请求 worker 优雅停止）

### Community 180 - "Package URL Links"
Cohesion: 0.33
Nodes (6): package_urls, package-core-link, package-deploy-link, package-midscene-link, package-novaact-link, package-runtime-link

### Community 181 - "_call_with_timeout"
Cohesion: 0.11
Nodes (12): _call_with_timeout(), _late(), _target(), _CallState, _CallTimedOut, test_call_with_timeout_hands_a_late_result_to_on_late_exactly_once(), fn(), on_late() (+4 more)

### Community 182 - "test_persist.py"
Cohesion: 0.03
Nodes (74): RunStore adapters (local / ddb), RunAlreadyEnded, FinalizedRun, result_without_record(), RunPersistence, Engine, EngineResolver, JobSink (+66 more)

### Community 183 - "session.mts"
Cohesion: 0.07
Nodes (27): APPIUM_SERVER_MAJOR_VERSION, AUTH_ERROR_NAMES, CallBound, CallFailure, createDeviceFarmSessions(), CreateResult, DEVICE_FARM_REGION, deviceArnRejectedMessage() (+19 more)

### Community 184 - "_create"
Cohesion: 0.05
Nodes (32): _bytes(), _jobs(), _polls(), _status(), test_explain_on_an_unreadable_state_exits_2_with_the_same_sentence_as_status(), test_local_status_does_not_resolve_the_aws_identity(), test_settle_runs_is_a_public_command_in_the_help(), test_settle_runs_local_record_failure_other_than_permissions_points_at_the_disk() (+24 more)

### Community 185 - "_assert_swept_once"
Cohesion: 0.06
Nodes (23): _assert_swept_once(), _change_head(), _corrupt_state(), _expected_reason(), _forbid_advancing(), _head(), _record_jobs_object_reads(), test_a_run_whose_common_part_is_unreadable_is_left_alone() (+15 more)

### Community 186 - "HookedEcs"
Cohesion: 0.09
Nodes (11): _client_error(), _Deleted, _deny_describe_of(), deny(), _ecs_deleting_on_register(), on_register(), test_reread_finding_both_new_revisions_deleted_fails_the_command(), deny() (+3 more)

### Community 187 - "ports.py"
Cohesion: 0.05
Nodes (19): S3ResultStore, ResultStore, result_store(), _jr(), _public(), _RecordingClient, side(), _Side (+11 more)

### Community 188 - "ADR 0044: 引擎模型选择与覆盖"
Cohesion: 0.08
Nodes (42): ADR 0001: 范围限于英文 UI, 概念：非英文应用用 @engine:midscene 路由, 概念：Nova Act 中文词语级文本匹配短板, ADR 0002: Midscene 不由 GPT-5.5 驱动, 概念：只认响应 body、不认 HTTP 状态码, 概念：Midscene 仅走 chat-completions 接口, ADR 0003: VL 模型选型, ADR 0003: Midscene grounding 用 Qwen3-VL on Bedrock (+34 more)

### Community 189 - "BackendStack"
Cohesion: 0.07
Nodes (4): BackendStack, BackendStack._worker_subnet_ids, test_missing_dependency_fails_loud_naming_it(), test_source_lookup_handles_both_packages_and_single_file_modules()

### Community 190 - "config.py"
Cohesion: 0.05
Nodes (35): AppPlatformConfig, _apps_section(), _billing_method(), ConfigError, DevicePlatformConfig, _devices_section(), DevicesConfig, load_project_config() (+27 more)

### Community 191 - "job_entry_store"
Cohesion: 0.16
Nodes (10): job_entry_store(), entry(), key_of(), path(), set_entry_key(), raw_run_store(), edit(), path() (+2 more)

### Community 192 - "test_read_resource.py"
Cohesion: 0.11
Nodes (11): _make_s3_client(), read_resource(), _no_s3_client_unless_given(), _RecordingS3, test_a_file_ref_reads_the_raw_path_after_the_prefix(), test_a_missing_local_file_raises_the_os_error(), test_a_ref_that_is_neither_a_local_absolute_path_nor_s3_is_refused(), test_an_s3_ref_gives_the_bucket_and_the_raw_key() (+3 more)

### Community 193 - "Gherkin Parse Seam"
Cohesion: 0.50
Nodes (4): gherkin-official 第三方库 seam, keyword 判不出 → fail-fast（PlanError）, parse seam（藏 gherkin-official）, step 顺序 = 书写顺序，keyword 只决定派发

### Community 194 - "exerciseSession"
Cohesion: 0.14
Nodes (22): collapse(), CommandRecorder, contextOf(), diffIsClean(), exerciseSession(), failureLine(), fakeDriver(), finishCase() (+14 more)

### Community 195 - "bin.mts"
Cohesion: 0.07
Nodes (22): fromSource, hookSpec, ADR-0024, ADR-0028, ADR-0037, ADR-0051, installWdioLogMasking(), ADR-0051 (+14 more)

### Community 196 - "event-bounds.mts"
Cohesion: 0.21
Nodes (12): boundEvent(), boundText(), charStart(), DEVICE_FIELD_MAX_BYTES, DEVICE_FIELDS, MESSAGE_EVENTS, MESSAGE_MAX_BYTES, ADR-0024 (+4 more)

### Community 197 - "_Daemon"
Cohesion: 0.09
Nodes (14): decode_watch_report(), WatchReport, _Daemon, _input(), test_hold_closes_the_session_when_the_report_cannot_be_written(), test_hold_ends_at_closes_at_while_polling(), test_hold_keeps_the_report_open_until_the_run_id_then_closes_on_stdin_eof(), test_hold_keeps_the_tunnel_when_the_log_cannot_be_opened() (+6 more)

### Community 201 - "scan"
Cohesion: 0.04
Nodes (48): ai_side_docs(), all_markdown(), classify(), clean_flag(), code_comment_files(), CommandSpan, comment_blocks(), comment_prose_lines() (+40 more)

### Community 202 - "逐条"
Cohesion: 0.09
Nodes (22): 收尾-1（adr，S）, 收尾-2（mixed，M）, 补-2（code，S）, 补-3（mixed，M）, 补-4（mixed，S）, 补-5（adr，S）, 补-8（mixed，M）, 补-9（doc，S） (+14 more)

### Community 203 - "Architecture Diagrams"
Cohesion: 0.67
Nodes (3): 云端交付与 worker 身份拓扑交互图, gherkai 架构图发布入口页, 执行与推进全景交互图

### Community 204 - "Slide Frame SSIM Checks"
Cohesion: 0.67
Nodes (3): slide_area_ssim_checks, at_31_seconds, first_frame

### Community 205 - "check_version_skew"
Cohesion: 0.07
Nodes (17): check_version_skew(), is_pure_release(), _release_cmp(), _release_key(), _variant_miss_hint(), test_pure_release_predicate(), test_skew_block_when_cli_newer_names_both_exits(), test_skew_cli_version_is_mandatory_no_runtime_fallback() (+9 more)

### Community 206 - "test_devicefarm_client_placement.py"
Cohesion: 0.17
Nodes (10): _imports_devicefarm_module(), _is_devicefarm_client_call(), _production(), _python_sources(), test_client_region_is_the_device_farm_region_constant(), test_core_and_lambdas_never_touch_device_farm(), test_devicefarm_client_is_constructed_only_in_the_runtime_module(), test_import_does_not_pull_boto3() (+2 more)

### Community 207 - "env"
Cohesion: 0.22
Nodes (19): steps, DIGEST, ENGINE, IMAGE, OWNER, REPO_NAME, VERSION, steps (+11 more)

### Community 208 - "test_ctrl_c_before_the_settle_of_a_given_run_changes_nothing"
Cohesion: 0.20
Nodes (5): _count_settles(), settle_run(), sleep(), test_ctrl_c_before_the_settle_of_a_given_run_changes_nothing(), test_status_wait_ctrl_c_while_waiting_stops_within_one_slice()

### Community 210 - "compose.py"
Cohesion: 0.03
Nodes (61): _active_revision_arns(), advancer_lambdas(), _aws_error_code(), make_artifacts(), check_advancer_report_prefix(), check_backend_skew(), cloud_artifact_locations(), cloud_run_list_location() (+53 more)

### Community 211 - "test_fargate_engine.py"
Cohesion: 0.12
Nodes (21): FargateEngine, job_to_line(), _engine(), _job(), _spy_run_task(), _start_and_capture_env(), test_artifact_injection_kwargs_are_mandatory(), test_events_pk_composite_run_id_scope_id() (+13 more)

### Community 213 - "app.test.mts"
Cohesion: 0.10
Nodes (18): DEVICE_SESSION_FILE, DEVICE_SESSION_REPORT_KIND, DeviceSessionRecord, ADR-0051, ADR-0052, ProviderMinutes, requireName(), ScaleSource (+10 more)

### Community 214 - "echo_worker.py"
Cohesion: 0.31
Nodes (10): _bad_line_then_wait(), emit(), main(), _on_sigterm(), _release_on_sigterm(), _session(), _slow_stop_on_sigterm(), _touch() (+2 more)

### Community 217 - "build_fargate_engines"
Cohesion: 0.06
Nodes (18): events_table(), _leg(), build_fargate_engines(), _engine(), read_task_def_stop_timeout(), _UnavailableEngine, _worker_container_stop_timeout(), container_name() (+10 more)

### Community 218 - "reconciler.py"
Cohesion: 0.09
Nodes (15): _Assembled, _classify_payload(), _Gate, _image_s(), _is_text(), _Payload, _PayloadKind, _run_ids_from_stream() (+7 more)

### Community 219 - "gherkai_deploy_aws/names.py"
Cohesion: 0.10
Nodes (7): main(), ssm_version_path(), ssm_vpc_path(), stack_name(), test_device_farm_and_app_names_are_reexported_from_runtime(), test_ssm_device_farm_project_path_is_the_shared_key(), test_version_context_is_required()

### Community 220 - "test_doc_rules_check.py"
Cohesion: 0.11
Nodes (13): gate(), run(), _git(), git_repo(), _load_guard_cli(), test_commit_gate_blocks_on_hits_and_reports_tool_failures(), test_commit_gate_picks_the_scan_by_command_form(), test_missing_path_exits_2_even_outside_every_scan_face() (+5 more)

### Community 221 - "test_container.py"
Cohesion: 0.04
Nodes (33): ContainerEngine, ContainerError, digest_for_repo(), ImageInfo, resolve_container_engine(), _tail(), UnsupportedContainerEngine, _containerd_image_store() (+25 more)

### Community 222 - "e2e_harness.py"
Cohesion: 0.16
Nodes (11): ADR 0025 @scope: tag 分组, ADR 0032 Fargate 中断丢失量级与真容器 grace 校准, --interrupt 中断时机矩阵, e2e_harness.py（opt-in 手动端到端验证脚本）, harness 报告判读要点（sample_valid 先于 n_lost）, run(), do_kill(), _watchdog() (+3 more)

### Community 223 - "precheck.mts"
Cohesion: 0.21
Nodes (12): DEVICE_LABEL, ADR-0024, ADR-0049, ADR-0051, precheckJob(), precheckSchema(), precheckTarget(), spaced() (+4 more)

### Community 224 - "_ReadRecorder"
Cohesion: 0.17
Nodes (4): _ReadRecorder, _record(), _table_paths(), test_parsing_reads_only_the_keys_in_the_field_table()

### Community 227 - "test_reconcile.py"
Cohesion: 0.13
Nodes (9): _at(), BoomLauncher, _claimed(), Clock, test_cutoff_is_capped_by_the_run_deadline(), test_each_claim_takes_its_own_time_and_launch_receives_the_cutoff(), test_launch_failure_after_the_cutoff_projects_as_timeout(), test_launch_failure_does_not_wedge_run() (+1 more)

### Community 228 - "resolve_or_create_project"
Cohesion: 0.16
Nodes (16): ProjectResolution, resolve_or_create_project(), _assert_warning(), _enter(), _project(), _stub_get_not_found(), _stub_list_pages(), test_access_denied_after_the_stored_project_vanished_is_flagged() (+8 more)

### Community 229 - ".waitRunning"
Cohesion: 0.24
Nodes (3): classifyCallFailure(), isStopped(), Timers

### Community 235 - "test_names_device_farm.py"
Cohesion: 0.11
Nodes (13): device_farm_interactive_endpoint_resource(), device_farm_session_arn_prefix(), _match_device_farm_project_arn(), validate_device_farm_project_arn(), test_derivations_refuse_malformed_arn(), test_interactive_endpoint_resource_is_the_fixed_literal_in_the_project_account(), test_pending_placeholder_is_plainly_not_an_arn(), test_project_name_is_prefix_plus_base() (+5 more)

### Community 240 - "ensure_app_object"
Cohesion: 0.12
Nodes (7): app_object_key(), AppUploadError, _error_code(), _events(), reuse_window(), sha256_of_file(), _upload()

### Community 241 - "test_stores.py"
Cohesion: 0.03
Nodes (77): official_sequences(), test_plan_json_app_entry_is_exactly_alias_and_app_id(), SubmissionHead, DefinitionContractError, UnsupportedDefinitionSchema, AppRef, DeviceFarmRequest, Target (+69 more)

### Community 242 - "write_report_from_record"
Cohesion: 0.10
Nodes (9): write_report_from_record(), _committed_two_job_run(), _Report, __init__(), test_generating_the_report_raises_each_failure_as_it_is_and_logs_nothing(), test_report_comes_from_the_record_and_the_named_details_not_from_a_second_read_of_the_events(), test_report_generation_failures_are_isolated(), test_report_reads_only_the_details_named_in_the_run_state() (+1 more)

### Community 243 - "test_writing_the_mapping_is_followed_by_removing_retired_at_from_the_new_revision"
Cohesion: 0.12
Nodes (11): aws(), _aws_env(), _change_on_final_check(), on_describe(), _fail_default_pointer(), _failing_default_pointer_put(), act(), _presentation_is_environment_independent() (+3 more)

### Community 244 - "test_lambda_asset.py"
Cohesion: 0.10
Nodes (12): BackendStack._build_lambda_asset, make_stack(), asset_dir(), _fake_installed_sources(), _patch_sources(), test_asset_imports_with_only_stdlib_beside_it(), test_asset_not_written_into_the_installed_package(), test_declared_dependencies_land_in_the_right_shape() (+4 more)

### Community 245 - "_one_line"
Cohesion: 0.16
Nodes (9): _end_write_error(), _one_line(), _table_failing_the_end_write(), test_cloud_end_write_failure_of_any_category_says_it_is_uncertain(), test_cloud_record_failure_on_a_missing_table_names_it_and_how_its_name_was_made(), test_cloud_settle_notice_commands_carry_only_a_profile_the_user_gave(), test_cloud_settle_runs_listing_end_write_failure_says_the_failed_one_is_uncertain(), test_cloud_settle_runs_listing_not_read_in_full_says_runs_were_not_read() (+1 more)

### Community 246 - "_seed_claimed_run"
Cohesion: 0.04
Nodes (32): _before_the_settle(), _exit_check_throttled_for(), _iso_ago(), _record_settles(), settle_run(), _seed_claimed_run(), test_a_job_the_deadline_timer_cannot_stop_does_not_hold_up_the_others_or_the_advance(), test_a_job_the_defensive_scan_cannot_handle_does_not_hold_up_the_others() (+24 more)

### Community 247 - "build_diagrams.mjs"
Cohesion: 0.17
Nodes (15): ADR-0045, args, DEFAULT_DIR, deliver(), dirIdx, exportFrom(), htmlOnly, main() (+7 more)

### Community 248 - "resolve_region"
Cohesion: 0.08
Nodes (14): AwsIdentity, resolve_aws_identity(), resolve_aws_identity_with_source(), resolve_region(), test_resolve_aws_identity_config_profile_after_env(), test_resolve_aws_identity_flag_wins_over_env(), test_resolve_aws_identity_keeps_its_pair_from_the_same_resolution(), test_resolve_aws_identity_takes_profile_from_env() (+6 more)

### Community 249 - "jobs"
Cohesion: 0.14
Nodes (13): concurrency, cancel-in-progress, group, env, NODE_VERSION, PYTHON_VERSION, UV_VERSION, jobs (+5 more)

### Community 250 - "test_review_round_gate.py"
Cohesion: 0.17
Nodes (13): _gate(), _python_stub(), _run(), test_block_message_points_to_the_sending_tool_and_the_guide(), test_direct_call_at_the_start_is_blocked(), test_empty_or_malformed_input_passes(), test_every_hook_script_is_registered(), test_missing_python_passes_silently() (+5 more)

### Community 251 - "_pipeline_failures"
Cohesion: 0.13
Nodes (9): parse_changed(), Parsed, rejection_problems(), _pipeline_failures(), test_accepted_mutations_survive_and_paths_agree(), test_expected_accept_samples(), test_official_worker_samples_survive_the_pipeline(), test_rejections_are_protocol_violations() (+1 more)

### Community 252 - ".resolve"
Cohesion: 0.27
Nodes (9): availabilityRank(), closestVersion(), compareVersions(), eligible(), matchesVersionFamily(), noMatchingDeviceMessage(), segments(), select() (+1 more)

### Community 253 - "Bundled JetBrains Mono WOFF2 Subsets"
Cohesion: 0.29
Nodes (12): Archify Diagram Viewer Preset (classic, showcase quality), Artifacts Evidence Chain Diagram, Cloud Backend Carriers Revision Pinning Diagram, Cloud Backend Upgrade Windows Diagram, Cloud Delivery Identity Diagram, Configuration Env Inheritance Diagram, Deterministic Steps Registry Overview Diagram, Deterministic Steps Truth Sources Diagram (+4 more)

### Community 254 - "xcuitest.mts"
Cohesion: 0.06
Nodes (34): ACCESSORY_DISMISS_BUTTON_QUERY, ACCESSORY_TOOLBAR_MAX_GAP, adjacentAbove(), CLEAR_INPUT_BACKSPACES, createXcuitestAdapter(), DEEP_LINK_UNSUPPORTED_MESSAGE, DISMISS_CONTROL_AMBIGUOUS_MESSAGE, DISMISS_CONTROL_VANISHED_MESSAGE (+26 more)

### Community 255 - "_Recorder"
Cohesion: 0.07
Nodes (15): context_cache_path(), _cache_env(), cdk(), _CdkWritingContext, _clean_aws_env(), _FakeEngine, _Recorder, test_cdk_returncode_is_passed_through() (+7 more)

### Community 256 - "项目约定"
Cohesion: 0.29
Nodes (6): graphify, 代码纪律, 工作方式, 文档纪律, 沟通, 项目约定

### Community 257 - "_fail_fast_after_a_stops"
Cohesion: 0.10
Nodes (15): _fail_fast_after_a_stops(), b_gen(), _failing_a(), gen(), _HandleEngine, _sentinel_c(), gen(), _SlowStopHandle (+7 more)

### Community 258 - "with"
Cohesion: 0.15
Nodes (13): with, cache, cache-dependency-glob, cache-dependency-path, enable-cache, fetch-depth, if-no-files-found, name (+5 more)

### Community 259 - "npm"
Cohesion: 0.15
Nodes (13): npm, pypi, if, name, needs, permissions, runs-on, id-token (+5 more)

### Community 260 - "uiautomator2.mts"
Cohesion: 0.09
Nodes (20): ANDROID_KEYCODES, APP_DID_NOT_HANDLE_ADDRESS_MESSAGE, CHROME_PACKAGE, CLEAR_INPUT_KEY_PRESSES, createUiAutomator2Adapter(), DEFAULT_SCROLL_PERCENT, extractAndroidControls(), FOREGROUND_NOT_APP_MESSAGE (+12 more)

### Community 261 - "ADR 0026: schedule 模块（job 间并发调度 + 失败隔离 + 优雅终止）"
Cohesion: 0.05
Nodes (63): ADR 0016: 执行架构与核心库 run 模型, ADR 0019: feature tags、scope 与 engine, ADR 0026: schedule 模块（job 间并发调度 + 失败隔离 + 优雅终止）, 墙钟时长归约（step/scenario/scope/run duration_ms）, EngineResolver（按 job.engine 解析 Engine）, 失败隔离 / failFast 旋钮, 优雅终止：schedule 只调 handle.stop(grace), _heartbeat_wrap（静默 worker 心跳注入） (+55 more)

### Community 262 - "_fix_now"
Cohesion: 0.13
Nodes (10): _assert_meters_only_what_it_read(), _CloudEvents, _explain_cloud_scopes(), _fix_now(), test_explain_cloud_does_not_recover_a_job_past_the_event_retention(), test_explain_cloud_keeps_the_verdict_metering_of_a_device_job_whose_events_hold_no_session_record(), test_explain_cloud_meters_a_device_job_ended_while_running_only_from_the_session_records_it_read(), test_explain_cloud_recovers_both_kinds_of_job_within_the_event_retention() (+2 more)

### Community 263 - "appium.test.mts"
Cohesion: 0.07
Nodes (19): webdriverio@10.0.2, ACQUIRE_TIMED_OUT, ANDROID_APP, budgetOf(), connector(), connectWith(), FakeClient, fakeWdio() (+11 more)

### Community 264 - "test_cloud_failure_before_the_end_write_says_nothing_was_recorded"
Cohesion: 0.15
Nodes (8): test_cloud_explain_exits_2_without_the_jobs_object(), denied_client(), test_cloud_explain_reads_the_jobs_object_and_lists_the_jobs_a_settle_ended(), recording_client(), client_throttling_reads(), get_object(), test_cloud_status_wait_jobs_object_that_cannot_be_fetched_is_a_record_failure(), denied_client()

### Community 265 - "run-scope.mts"
Cohesion: 0.05
Nodes (61): ADR-0019, ADR-0026, 1. 链路一句话, 2. 签名契约：五条决定成败的细节, 3. 失败模式表, 4. 依赖与自检, Midscene 调 Bedrock 的 SigV4 自签：签什么、不签什么、怎么排障, 延伸阅读 (+53 more)

### Community 266 - "deterministic.py"
Cohesion: 0.04
Nodes (45): clear(), _closed_set(), deterministic(), register(), DeterministicConflict, DeterministicKeywordMismatch, _Entry, Handles (+37 more)

### Community 267 - "normalize_origin"
Cohesion: 0.15
Nodes (8): sub(), normalize_origin(), _reject(), replace_origin(), test_normalize_origin_accepts_origins_and_drops_one_trailing_slash(), test_normalize_origin_rejects_non_origin_values(), test_replace_origin_boundaries(), test_warmup_page_script_classifies_only_401_as_denied()

### Community 268 - "session-name.mts"
Cohesion: 0.14
Nodes (14): AGENTCORE_SESSION_NAME_MAX, DEVICE_FARM_SESSION_NAME_MAX, encode(), encodedUnits(), ADR-0024, ADR-0037, ADR-0051, RFC-3986 (+6 more)

### Community 269 - "exit_observer.py"
Cohesion: 0.19
Nodes (6): _event_log(), _extract(), handler(), exit_from_task(), _task_stopped_at(), BackendStack._reconcile_lambdas 事件链

### Community 270 - "settle_run"
Cohesion: 0.06
Nodes (23): RunStore, _aws_category(), _classify(), decide(), DefinitionRead, _end(), _finished_despite(), _generate_report() (+15 more)

### Community 271 - "deploy.py"
Cohesion: 0.09
Nodes (9): add_parsers(), _add_provider_flag(), provider_entry_points(), resolve_provider(), _cmd_deploy(), _cmd_destroy(), _deploy_provider(), _peek_deploy_provider() (+1 more)

### Community 272 - "stopTimeout=120 / grace 预算校准"
Cohesion: 0.13
Nodes (16): ACT_TIMEOUT_S=120 不压（否决解法 B）, 中断产物丢失风险（容器盘停即销毁）, 孤儿产物扫盘 reaper（经分析否决）, 安全点（step_done/act 边界）提前上传 + SIGTERM handler 兜底, 关 SDK 重试 + 单次墙钟封顶（不拖爆 grace）, stopTimeout=120 / grace 预算校准, 组合根 build_fargate_engines 接线（report ⊥ 执行）, container 名约定 {engine}-worker（CDK↔cli 硬契约） (+8 more)

### Community 273 - "check_dist_metadata.py"
Cohesion: 0.09
Nodes (12): _declared_floors(), _floor(), test_boto_floors_agree_and_cover_conditional_put(), test_installed_botocore_knows_put_object_if_none_match(), check_skill_payload(), fail(), main(), member_dist_names() (+4 more)

### Community 274 - "test_main.py"
Cohesion: 0.01
Nodes (164): _assert_identity_error(), _assert_left_running(), _capturing_schedule(), _deadline_mid_run(), script_a(), _deadline_offset_s(), _detail_files(), _disk_full() (+156 more)

### Community 275 - "ci.yml"
Cohesion: 0.18
Nodes (10): concurrency, cancel-in-progress, group, env, NODE_VERSION, PYTHON_VERSION, UV_VERSION, name (+2 more)

### Community 276 - "_render_status"
Cohesion: 0.13
Nodes (10): _print_artifact_lines(), _render_status(), _args(), test_artifact_lines_report_write_failure_falls_back_to_a_note(), test_render_status_json_no_hint(), test_render_status_prints_the_given_hint_only_without_wait_and_json(), test_render_status_running_no_hint(), test_render_status_terminal_no_hint_and_exitcode() (+2 more)

### Community 277 - "test_tunnel.py"
Cohesion: 0.07
Nodes (24): map_origin_in_jobs(), policy_instant(), render_traffic_policy(), warmup_url_for(), _cookie_in(), _job_with(), _policy(), test_each_start_uses_fresh_secrets_and_has_no_switch_to_turn_auth_off() (+16 more)

### Community 278 - "event-sink.mts"
Cohesion: 0.18
Nodes (7): ADR-0034, EventSink, ADR-0016, ADR-0024, ADR-0032, ADR-0033, resolveEventsFd()

### Community 279 - "image-gate"
Cohesion: 0.18
Nodes (11): name, needs, permissions, runs-on, image-gate, release, contents, name (+3 more)

### Community 280 - "_Store"
Cohesion: 0.13
Nodes (6): any_store(), _Store, test_ending_inserted_after_baseline_read_continues_then_stops(), load_run_state(), load_run_state(), load_run_state()

### Community 281 - "User Guide 入口"
Cohesion: 0.08
Nodes (54): gherkai 变更记录 (CHANGELOG), --expose-local 隧道模式, gherkai-deploy-aws README (AWS 部署 provider), 判定模型：job 结果图, 判定模型：四层归约图, detached 标记（后台 run 分界线）, 同一条事件流的四条物理通道, events 表的两个键空间（seq 段与退出记录） (+46 more)

### Community 282 - "test_run_dir.py"
Cohesion: 0.04
Nodes (68): LockState, StagingSweep, sweep_staging_dir(), _acquired_within(), _built_run(), _fail_opening_the_staging_directory(), open_(), _ForkingCreator (+60 more)

### Community 283 - "use_color"
Cohesion: 0.19
Nodes (11): color_env_override(), stream_is_tty(), use_color(), _clean_env(), _Pipe, test_broken_stream_counts_as_not_tty(), test_force_color_enables_on_pipe(), test_no_color_non_empty_wins_over_tty() (+3 more)

### Community 285 - "逐条"
Cohesion: 0.17
Nodes (12): 行为文档-10（doc，M）, 行为文档-16（doc，M）, 行为文档-17（doc，S）, 行为文档-19（doc，S）, 行为文档-2（doc，L）, 行为文档-4（doc，S）, 行为文档-5（doc，M）, 行为文档-6（mixed，M） (+4 more)

### Community 287 - "image-gate"
Cohesion: 0.20
Nodes (10): name, needs, runs-on, strategy, artifact, engine, image-gate, include (+2 more)

### Community 288 - "include"
Cohesion: 0.22
Nodes (10): strategy, strategy, artifact, context, engine, index, package, include (+2 more)

### Community 289 - "test_detached_launcher.py"
Cohesion: 0.05
Nodes (18): _ExitOrCutoff, _assembled(), _def(), _FastClock, _SettableClock, test_assembly_goes_through_resolve_aws_identity(), test_assembly_host_env_steps_dir_does_not_leak(), test_assembly_injects_run_id_to_both_engines() (+10 more)

### Community 290 - "_setup"
Cohesion: 0.14
Nodes (11): FakeLauncher, _setup(), test_claim_refused_by_the_deadline_triggers_one_replan_in_the_same_round(), test_commit_finding_the_run_ended_elsewhere_stops_without_claiming(), test_first_tick_starts_up_to_concurrency(), test_jobs_already_terminal_in_the_baseline_are_not_handed_to_the_projection(), test_proposed_starts_follow_the_definition_order_not_the_stored_order(), test_tick_idempotent_no_double_launch() (+3 more)

### Community 291 - "advancer_grants"
Cohesion: 0.12
Nodes (9): advancer_grants(), cluster_arn(), condition_text(), _adr_advancer_grants(), _adr_advancer_rows(), _assert_lambda_role_has_only_basic_execution_managed_policy(), test_advancer_role_grants_are_exactly_the_listed_set(), test_exit_observer_role_holds_only_the_events_table_putitem() (+1 more)

### Community 292 - "NgrokTunnel"
Cohesion: 0.13
Nodes (9): NgrokTunnel, _raising(), test_loading_the_sdk_silences_every_log_family_of_its_native_library(), test_missing_or_empty_token_is_rejected_after_the_sdk_loads(), load(), test_prerequisites_pass_with_sdk_and_token_without_touching_the_network(), test_sdk_load_failures_are_told_apart_by_exception_type(), test_start_rejects_a_non_origin_before_loading_the_sdk() (+1 more)

### Community 293 - "parametrize"
Cohesion: 0.11
Nodes (10): _no_sleep(), test_cloud_failure_before_the_end_write_says_nothing_was_recorded(), table_throttling_reads(), get_item(), test_cloud_finished_run_whose_jobs_object_cannot_be_fetched_is_shown_and_skipped(), test_cloud_status_wait_compares_once_and_settles_when_the_overdue_time_passes(), test_cloud_status_wait_interrupted_while_waiting_changes_nothing(), test_cloud_status_wait_on_a_run_deleted_while_waiting() (+2 more)

### Community 294 - "steps"
Cohesion: 0.39
Nodes (9): steps, ENGINE, steps, steps, steps, env, name, run (+1 more)

### Community 295 - "_cmd_plan"
Cohesion: 0.13
Nodes (9): _cmd_plan(), _plan_capabilities(), _arg_hint(), device_session_count(), _dispatch_hint(), plan_to_dict(), plan_tree(), render_plan_text() (+1 more)

### Community 297 - "TunnelInfo"
Cohesion: 0.11
Nodes (8): 0051. 远程访问会话生命周期与应用分发, 实测依据, 背景与问题, 被拒方案（护栏）, 边界与互链, TunnelInfo, TunnelProvider, test_tunnel_info_carries_clean_url_and_keeps_token_and_closer_out_of_repr()

### Community 299 - "tunnel.py"
Cohesion: 0.09
Nodes (14): _cannot_load(), _gen_secret(), _import_sdk(), _load_sdk(), make_tunnel(), _close_late(), _one_line(), _SessionCloser (+6 more)

### Community 300 - "_seed_run"
Cohesion: 0.06
Nodes (20): _build(), _jobs_object_keys_of(), _seed_run(), _seed_worker_ssm(), test_a_job_timeout_payload_with_a_non_list_records_starts_nothing(), test_build_arms_job_timeouts_in_the_schedule_group_of_the_deployed_prefix(), test_build_cap_defaults_to_one_when_env_absent(), test_build_clamps_meta_max_concurrency_to_cap() (+12 more)

### Community 301 - "xcuitest.test.mts"
Cohesion: 0.16
Nodes (14): app(), attrs(), button(), DONE_RECT, FIXTURES, key(), keyboard(), KEYBOARD_RECT (+6 more)

### Community 302 - "runtime/tests/conftest.py"
Cohesion: 0.18
Nodes (4): ClosingLockHolder, _host_independent_filesystem_type(), lock_holder(), _no_real_tunnel_sdk()

### Community 303 - "finalize.test.mts"
Cohesion: 0.08
Nodes (13): acquireWithOrphan(), Call, CHOICE, connectionReset(), Emitted, FakeClock, FakeFarm, Handler (+5 more)

### Community 304 - "_handle_timeout"
Cohesion: 0.11
Nodes (17): _advance(), _handle_timeout(), _check(), _job_cutoff(), on_timeout(), _scan_overdue_timeouts(), 建 run 中途被强杀留下的残留（owner 2026-11-19：要清）, 云端-1（mixed，L） (+9 more)

### Community 305 - "test_detached_launcher.py"
Cohesion: 0.06
Nodes (23): _assert_dead_or_kill(), _by_thread(), _CapturingReports, _echo_resolver(), _foreground_result(), _in_thread(), _ParkedChecks, stop_due() (+15 more)

### Community 306 - "image_token_probe：截图缩放后的图片 token 探针"
Cohesion: 0.50
Nodes (3): image_token_probe：截图缩放后的图片 token 探针, 读数, 运行

### Community 307 - "./deterministic.mjs"
Cohesion: 0.04
Nodes (43): ADR-0025, BUILTIN_KINDS, BuiltinKind, DeterministicAssertion, DeterministicHandler, DeterministicHandlers, DeterministicMeta, Device (+35 more)

### Community 308 - "_FakeSchedulerClient"
Cohesion: 0.09
Nodes (13): _as_scheduler_delivers(), _FakeSchedulerClient, exceptions, ConflictException, _schedules(), test_a_run_timer_whose_time_is_not_later_than_the_clock_reading_is_not_armed(), test_a_scope_that_reads_like_a_scheduler_keyword_is_delivered_as_written(), test_the_inputs_written_into_the_timers_classify_back_to_what_was_written() (+5 more)

### Community 309 - "InlineChild"
Cohesion: 0.08
Nodes (6): InlineChild, InlineChildren, guarded(), _Proc, _RoutedStream, SpawnBeforeReport

### Community 310 - "test_an_end_write_resent_by_the_sdk_after_it_took_effect_is_already_finished_without_a_report"
Cohesion: 0.20
Nodes (4): _Raw, _resend_applied_update(), throttle(), test_an_end_write_resent_by_the_sdk_after_it_took_effect_is_already_finished_without_a_report()

### Community 311 - "WatchChannel"
Cohesion: 0.13
Nodes (6): close_quietly(), WatchChannel, channel_pipes(), pipe(), test_close_quietly_closes_and_ignores_an_already_closed_descriptor(), test_watch_report_and_channel_reprs_leave_out_the_warmup_url()

### Community 312 - "test_release_notes.py"
Cohesion: 0.21
Nodes (9): _check(), _mod(), test_cli_check_exit_codes(), test_render_pins_links_to_the_tag(), test_repo_changelog_has_every_released_tag_and_unreleased(), test_repo_readme_pins_skill_install_to_changelog_top_version(), test_section_extracts_exactly_one_version(), test_section_missing_or_empty_is_an_error() (+1 more)

### Community 314 - "parent-watchdog.mts"
Cohesion: 0.29
Nodes (6): ADR-0024, ownerPidFromEnv(), PARENT_PID_ENV, PARENT_POLL_MS, ParentWatchdogDeps, startParentWatchdog()

### Community 315 - "_World"
Cohesion: 0.13
Nodes (3): _FakeProvider, world(), _World

### Community 316 - "_state"
Cohesion: 0.18
Nodes (9): Action, _plan(), _state(), test_plan_next_never_expires_before_the_stop_start_time(), test_plan_next_past_stop_start_never_proposes_a_start(), test_plan_next_past_stop_start_waits_for_running_jobs(), test_plan_next_proposes_nothing_when_no_job_is_pending_or_running(), test_plan_next_respects_running_slots() (+1 more)

### Community 318 - "test_both_reports_come_from_the_same_snapshot_even_when_a_request_completes_after_the_command_returns"
Cohesion: 0.32
Nodes (5): env(), pipe_results(), direct(), wrapped(), _spawn()

### Community 319 - "tick"
Cohesion: 0.11
Nodes (7): _end_expired(), tick(), _job_files(), test_a_supplemented_timeout_is_committed_and_a_later_real_exit_changes_nothing(), test_launch_failure_isolated_other_job_completes(), test_report_follows_the_committing_round_when_two_advancers_read_different_snapshots(), records()

### Community 320 - "severity 数值序（_STATUS_SEVERITY）"
Cohesion: 0.32
Nodes (8): 退出码基于 run 级 severity, _NON_VERDICT 与 _aggregate 入口过滤, severity 数值序（_STATUS_SEVERITY）, Status.ABORTED（core 派生态）, Status.PENDING / RUNNING（生命周期前置态）, Status.SKIPPED（core 派生态）, step 级短路：step_skipped 事件 + shortcircuited 布尔, TERMINAL_STATUSES（终态真源，取补定义）

### Community 321 - "_recording_build_local_stores"
Cohesion: 0.14
Nodes (4): _recording_build_local_stores(), commit_job_states(), end_run(), fake_build()

### Community 322 - "events_wallclock.py"
Cohesion: 0.18
Nodes (10): _acts_from_scope(), analyze(), _emit_epoch(), main(), _percentile(), _print_human(), _query_by_pk(), _scan_by_run_id() (+2 more)

### Community 323 - "jobs"
Cohesion: 0.29
Nodes (7): name, runs-on, jobs, build-smoke, python, name, runs-on

### Community 324 - "run_dir.py"
Cohesion: 0.04
Nodes (49): Boundary, BoundaryCheck, check_existing_dir(), check_fd(), check_report_dir(), _claim_staging(), _close_in_child(), create_run_dir() (+41 more)

### Community 325 - ".calls"
Cohesion: 0.20
Nodes (8): ensure(), end_run(), _signal_inside_sweep(), sweep(), update_item(), flaky(), failing_once(), on_job_complete()

### Community 326 - "parametrize"
Cohesion: 0.14
Nodes (8): _assert_usage_error(), test_a_report_target_that_is_not_a_plain_file_is_rejected_before_the_command_runs(), test_a_usage_error_ends_before_the_command_runs(), test_an_empty_last_evaluated_key_means_there_is_no_next_page(), test_an_existing_report_that_cannot_be_removed_is_a_usage_error_and_the_command_does_not_run(), test_table_names_of_any_shape_render_on_a_single_line_of_the_text_report(), test_the_command_streams_and_exit_code_are_the_same_with_and_without_the_tool(), test_two_paths_that_name_the_same_file_through_an_alias_are_a_usage_error()

### Community 328 - "doc_rules_check.py"
Cohesion: 0.27
Nodes (6): _changed_lines(), _git(), _names(), _staged_targets(), _uncommitted_targets(), _working_tree_targets()

### Community 329 - "match"
Cohesion: 0.22
Nodes (7): DeterministicConflict, DeterministicKeywordMismatch, isMatchItem(), match(), matchBatch(), MatchInputError, scan()

### Community 330 - "_BucketRegionObserver"
Cohesion: 0.13
Nodes (5): _BucketRegionObserver, _ClientError, _observer_gone(), _Request, test_bucket_region_observer_records_the_signing_region_of_the_last_request()

### Community 331 - "model.py"
Cohesion: 0.02
Nodes (54): require_boto3(), event_log adapters (sqlite / ddb), _header_from_item(), _schema_version_attr(), _classify(), _new_segment(), _parse_ref(), S3JobsObjects (+46 more)

### Community 332 - "node"
Cohesion: 0.33
Nodes (6): run, node, defaults, name, runs-on, working-directory

### Community 333 - "_Party"
Cohesion: 0.07
Nodes (18): lingering_party_threads(), _parties(), _Party, _party_under_broad_except(), target(), _PartyStopped, test_aborted_party_held_under_a_broad_except_issues_no_further_call_and_has_ended(), test_hold_timeout_does_not_let_a_party_under_a_broad_except_go_on() (+10 more)

### Community 334 - "build"
Cohesion: 0.33
Nodes (6): name, outputs, permissions, runs-on, build, version

### Community 335 - "images"
Cohesion: 0.33
Nodes (6): name, needs, permissions, runs-on, images, packages

### Community 336 - "encode"
Cohesion: 0.19
Nodes (8): base_lines(), encode(), encode_line(), mutated_lines(), _utf8(), whole_line_cases(), unknown(), test_in_tree_refs_get_relative_hrefs()

### Community 337 - "test_skill_deploy_tokens.py"
Cohesion: 0.18
Nodes (6): _build(), _deploy_spans(), _nodes(), walk(), test_deploy_flags_are_attached_to_the_right_subverb(), test_provider_only_flag_table_is_backed_by_the_real_parser()

### Community 338 - "default_name"
Cohesion: 0.20
Nodes (7): project_name(), default_name(), prefix_max_len(), timeout_scheduler_role_name(), test_default_name_prefix_original_concat(), test_project_name_follows_prefix(), test_timeout_scheduler_role_name_and_the_prefix_limit_it_sets()

### Community 341 - "_fake_gherkai"
Cohesion: 0.13
Nodes (11): _fake_gherkai(), _paths(), test_a_failed_request_with_a_table_name_that_is_not_a_string_still_appears_in_the_text_report(), fake_main(), test_a_report_path_taken_while_the_command_runs_is_not_overwritten(), test_a_report_that_cannot_be_written_changes_nothing_and_does_not_stop_the_other(), test_an_existing_report_file_is_removed_before_the_command_runs(), test_main_returns_the_command_result_and_writes_both_reports_without_touching_stdout_or_stderr() (+3 more)

### Community 342 - "Fargate/ECS RunTask 执行后端"
Cohesion: 0.50
Nodes (4): AgentCore Runtime（被否的执行面选项）, 批处理 workload shape 判据, Fargate/ECS RunTask 执行后端, 翻盘条件：workload 变长驻服务

### Community 343 - "test_the_pump_returns_after_stopping_the_worker_when_the_exit_record_cannot_be_written_either"
Cohesion: 0.20
Nodes (4): _FullEventLog, test_the_pump_returns_after_stopping_the_worker_when_the_exit_record_cannot_be_written_either(), _pump(), _WriteRecordingEventLog

### Community 344 - "test_reconcile.py"
Cohesion: 0.16
Nodes (9): _CountingEventLog, _initial(), _meta(), _SpyRunStore, test_all_done_after_the_deadline_ends_by_the_terminal_write(), test_no_writes_and_no_event_reads_in_a_round_that_cannot_read_the_run_state(), test_past_stop_start_with_a_running_job_continues(), test_tick_on_an_ended_run_reads_existing_terminal() (+1 more)

### Community 345 - "on"
Cohesion: 0.40
Nodes (5): on, pull_request, push, workflow_dispatch, branches

### Community 346 - "逐条"
Cohesion: 0.25
Nodes (8): 小结, 注释-2（code，S）, 注释-5（code，M）, 注释-8（mixed，S）, 注释-9（mixed，S）, 线索没有覆盖的改动点, 逐条, 随实装改写的 code 注释（指针已处理，行为描述待改）

### Community 347 - "fixture"
Cohesion: 0.15
Nodes (5): fake_ecs(), _host_independent_filesystem_type(), recorded_schedules(), _RecordingScheduler, timeout_built()

### Community 348 - "codex_review.py"
Cohesion: 0.26
Nodes (6): codex_args(), _fail(), _is_the_brief(), main(), missing_marks(), with_appendix()

### Community 350 - "_FakeDdbClient"
Cohesion: 0.07
Nodes (26): _aws_client_error(), _ErrDdb, _FakeDdbClient, _FakeEcsClient, _FakeLambdaClient, _preflight_cap(), test_preflight_all_present_returns_none(), test_preflight_cluster_in_another_non_active_state_says_its_status() (+18 more)

### Community 351 - "job_to_json"
Cohesion: 0.18
Nodes (7): _device_request_to_json(), job_to_json(), _target_to_json(), test_job_lines_golden_matches_fixture_shared_with_midscene(), test_job_to_json_assertion_votes_passthrough(), test_job_to_json_device_shapes_and_key_sets(), test_job_to_json_key_set_is_fixed_and_carries_schema_version()

### Community 352 - "test_report_dir_utf8.py"
Cohesion: 0.21
Nodes (5): report_dir_not_utf8(), ReportDirNotUtf8, test_a_path_with_a_non_utf8_byte_is_refused_and_hanzi_are_not(), test_the_check_only_looks_at_the_string(), test_the_length_check_and_this_one_do_not_raise_on_each_other()

### Community 353 - "S3 Key Mirrors Local Run Tree"
Cohesion: 0.50
Nodes (4): S3 Key Mirrors Local Run Tree, S3ReportStore (no artifact copy, href==ref), Upload Whole Artifact Directory (type-agnostic), S3ReportStore

### Community 354 - "输出契约：流式 JSON Lines 事件流"
Cohesion: 0.33
Nodes (6): 输出契约：流式 JSON Lines 事件流, reportRefs 不透明产物引用, status 三态 passed/failed/error（wire 只传三态）, step_skipped 独立事件（scope 内短路）, 三通道分离传输（EVENTS_FD / stdout / stderr）, 事件三级 started/done 对齐

### Community 356 - "ecs_task_timing.py"
Cohesion: 0.29
Nodes (7): capture(), _delta_s(), _describe(), _ecs(), _iso(), main(), _print_human()

### Community 358 - "test_commit_lost_to_another_advancer_ends_without_a_result"
Cohesion: 0.20
Nodes (4): _OrderRecordingRunStore, test_commit_lost_to_another_advancer_ends_without_a_result(), commit_job_states(), test_verdicts_are_saved_before_the_terminal_write()

### Community 360 - "test_interrupt_process.py"
Cohesion: 0.24
Nodes (3): _spawn_and_wait_ready(), test_worker_cooperative_stop_on_signal(), test_worker_runs_until_signaled()

### Community 361 - "_settle"
Cohesion: 0.06
Nodes (34): test_status_wait_interrupted_after_settling_gives_the_resolved_report_dir(), _create(), _row(), _settle(), _signal_inside_end_run(), _staging(), _state(), test_a_real_sigint_just_before_the_output_still_prints_what_was_done() (+26 more)

### Community 362 - "RunMeta"
Cohesion: 0.05
Nodes (47): test_target_rejections_flag_timeout_over_session_limit(), test_validate_definition_rejects_plan_form_device_job_before_writing(), cloud(), item(), jobs_key(), run(), _job(), test_reconcile_entry_reads_its_input_from_stdin_and_reports_a_tunnel_failure() (+39 more)

### Community 364 - "main"
Cohesion: 0.02
Nodes (86): main(), _patch_skew(), test_local_report_dir_named_like_a_reserved_prefix_is_a_path_and_not_checked(), test_run_help_describes_only_the_local_backend(), test_run_help_is_available_with_cloud_backend_on_the_command_line(), test_run_without_a_feature_on_the_local_backend_is_reported_by_argument_parsing(), test_status_cloud_artifacts_follow_the_prefix_and_report_dir(), test_status_cloud_exits_2_when_the_definition_header_read_hits_an_aws_error() (+78 more)

### Community 365 - "_arm_run_timers"
Cohesion: 0.14
Nodes (7): _arm_run_timers(), _at_instant(), _input_text(), _job_timeout_input(), _next_whole_minute(), _run_timer_input(), _run_timer_times()

### Community 367 - "决策"
Cohesion: 0.06
Nodes (29): 10. 区域、项目与权限, 11. 安全：端点脱敏与数据保留, 12. 命令的真实上界与结果未知, 14. 前提：国内消费级应用的线上包会自行退出, 1. 一个 scope 一个远程访问会话，scenario 之间不复位, 2. 时间预算：会话预算从创建起算，获取预算从 worker 开始准备设备起算，job 墙钟沿用 0034, 3. 设备解析、创建与孤儿防护, 5. 收尾顺序、终结四阶段与退出码 (+21 more)

### Community 368 - "_state"
Cohesion: 0.08
Nodes (20): WatchEnd, _BlockedStore, _Clock, _ClockedWait, _state(), _Store, test_hold_closes_the_session_when_polling_is_interrupted(), test_watch_does_not_take_an_interrupt_for_a_read_failure() (+12 more)

### Community 369 - "_ClientError"
Cohesion: 0.07
Nodes (11): _botocore_like(), _Cfn, _ClientError, _DeviceFarmStub, df(), _Ssm, test_guard_unexpected_read_error_exits_2_not_traceback(), boom() (+3 more)

### Community 371 - "_make_devicefarm_client"
Cohesion: 0.18
Nodes (5): _make_devicefarm_client(), df(), _isolated_aws_env(), ssm(), test_client_region_is_device_farm_region_regardless_of_backend_region()

### Community 372 - "逐条"
Cohesion: 0.18
Nodes (10): _wait_notice_key(), 补-10（mixed，S）, 补-3（mixed，S）, 补-4（adr，S）, 补-5（mixed，M）, 补-6（mixed，M）, 补-7（mixed，S）, 补-8（mixed，M） (+2 more)

### Community 373 - "test_both_reports_come_from_the_same_snapshot_even_when_a_request_completes_after_the_command_returns"
Cohesion: 0.25
Nodes (5): ddb(), test_both_reports_come_from_the_same_snapshot_even_when_a_request_completes_after_the_command_returns(), fake_main(), hold(), unwritable_dir()

### Community 374 - ".settle"
Cohesion: 0.25
Nodes (3): settle_run(), test_cloud_settle_runs_interrupted_after_a_settle_prints_it_and_exits_130(), test_cloud_status_wait_interrupted_during_its_settle_says_it_settled_with_a_cloud_command()

### Community 375 - "./deterministic.steps.mjs"
Cohesion: 0.07
Nodes (21): ADR-0053, ADDRESS_PATTERN, DeviceNavigate, ADR-0020, ADR-0022, ADR-0036, ADR-0037, ADR-0048 (+13 more)

### Community 376 - "_named"
Cohesion: 0.22
Nodes (5): _named(), _prefixed_literals(), test_ecs_stopped_rule_matches_only_this_cluster_and_targets_only_the_exit_observer(), test_prefix_at_length_limit_synthesizes_and_every_prefixed_name_fits(), test_prefix_switches_whole_set()

### Community 378 - "_wire_capture"
Cohesion: 0.29
Nodes (5): fake_main(), _seed(), test_a_caller_that_asks_for_consumed_capacity_keeps_its_own_setting_and_response(), test_adds_the_parameter_records_each_request_and_leaves_the_response_as_the_caller_expects(), _wire_capture()

### Community 379 - "逐条"
Cohesion: 0.22
Nodes (9): 小结, 测-10（test，M）, 测-11（test，L）, 测-12（test，M）, 测-2（test，M）, 测-8（test，S）, 测试, 线索没有覆盖的改动点 (+1 more)

### Community 381 - "test_a_record_failure_that_comes_with_an_interrupt_ends_as_the_failure"
Cohesion: 0.29
Nodes (3): _signal_after_listing(), list_runs(), test_a_record_failure_that_comes_with_an_interrupt_ends_as_the_failure()

### Community 382 - "list_open_sessions"
Cohesion: 0.25
Nodes (7): list_open_sessions(), OpenSession, _session(), test_list_open_sessions_access_denied_is_classified(), test_list_open_sessions_drops_completed_and_keeps_queued_states(), test_list_open_sessions_empty_project(), test_list_open_sessions_other_errors_propagate()

### Community 384 - "test_cloud_settle_runs_installs_the_interrupt_handler_before_any_cloud_read"
Cohesion: 0.29
Nodes (4): _installed(), _interrupt_during(), test_cloud_settle_runs_installs_the_interrupt_handler_before_any_cloud_read(), test_cloud_status_wait_installs_the_interrupt_handler_before_any_cloud_read()

### Community 385 - "signal"
Cohesion: 0.07
Nodes (16): _advance_store_failure_notice(), _advance_submitted(), _cmd_reconcile(), _cmd_status(), _cmd_status_body(), _cmd_tunnel_watch(), _ignore_interrupts_from_here(), _restore_default_termination_signals() (+8 more)

### Community 386 - "_raise_classified"
Cohesion: 0.15
Nodes (6): AmbiguousProject, DeviceFarmAccessDenied, _error_code(), is_access_denied(), _project_exists(), _raise_classified()

### Community 387 - ".attempt"
Cohesion: 0.47
Nodes (3): Lifecycle, probeFacts(), valueOf()

### Community 388 - "_Backend"
Cohesion: 0.13
Nodes (14): _Backend, _end_as_error(), _gate(), _gate_definition(), _GateResult, _Moment, _on_deadline(), _on_overdue() (+6 more)

### Community 389 - "WebdriverCtx"
Cohesion: 0.33
Nodes (3): 2. handler 上下文：七个字段与一条不变量, WebdriverApp, WebdriverCtx

### Community 390 - "register"
Cohesion: 0.33
Nodes (6): closedSet(), deterministic(), normalizeHandlers(), normalizeKeywords(), register(), registerBuiltin()

### Community 391 - "diffAgainstFixture"
Cohesion: 0.60
Nodes (5): diffAgainstFixture(), flatten(), formOf(), isCapabilityUnavailable(), unavailableCaseCheck()

### Community 392 - "test_replan_keeps_what_the_first_pass_committed"
Cohesion: 0.25
Nodes (5): launch(), test_replan_counts_the_jobs_claimed_earlier_in_the_round(), launch(), test_replan_keeps_what_the_first_pass_committed(), launch()

### Community 393 - "gherkai_cli/__main__.py"
Cohesion: 0.03
Nodes (61): _available_step_targets(), _aws_identity(), _build_run_meta(), _build_selector(), _scenario_hit(), select(), _check_report_dir_boundary(), _check_tunnel_prerequisites() (+53 more)

### Community 394 - "_RunsNotDone"
Cohesion: 0.13
Nodes (7): on_record(), _log_backend_settle(), _overdue_minutes(), _run_timer_text(), _RunTimersNotArmed, _SchedulesNotConfigured, backend()

### Community 395 - "test_without_the_lock_a_name_that_no_longer_points_to_the_opened_directory_is_left_alone"
Cohesion: 0.32
Nodes (6): test_a_rejected_staging_descriptor_removes_the_staging_directory(), by_directory(), test_without_the_lock_a_name_that_no_longer_points_to_the_opened_directory_is_left_alone(), by_directory(), flock(), swap_name()

### Community 396 - "ADR 0023: Nova Act acting 锁 Python"
Cohesion: 0.32
Nodes (8): 双语言裂缝（物理约束）, ADR 0006: 形态 A——两个子工程、无编排器, 薄 worker 子进程（一次调用=一个 scope=一个 job）, 两个引擎都作为子进程 worker、核心语言自由选 Python, Nova Act REST API = 客户端驱动的工具调用循环, ADR 0023: Nova Act acting 锁 Python, Python nova-act SDK 的 Playwright/CDP 客户端循环, 全 TS 核心路径（被证伪关闭）

### Community 397 - "fixture"
Cohesion: 0.25
Nodes (4): fresh_caps_cache(), fresh_nova_timeout(), midscene_env_cmd(), novaact_env_cmd()

### Community 399 - ".execute"
Cohesion: 0.25
Nodes (3): CommandGuard, DeviceWarmup, executionFailure()

### Community 401 - "test_precheck.py"
Cohesion: 0.11
Nodes (15): _num(), precheck_job(), precheck_schema(), precheck_target(), _spaced(), supported_label(), target_label(), test_desktop_job_passes_and_missing_target_is_a_version_mismatch() (+7 more)

### Community 403 - "ScenarioStarted"
Cohesion: 0.05
Nodes (38): format_event(), test_explain_json_for_jobs_ended_while_running_is_documented(), test_format_event_omits_scope_id(), test_format_event_single_vote_hides_tally(), test_format_event_step_done_with_votes_and_cost(), test_progress_line_prefix_is_the_job_handed_over_not_the_event_scope_id(), Cost, ScenarioStarted (+30 more)

### Community 404 - "TickOutcome"
Cohesion: 0.16
Nodes (12): TickOutcome, _done_events(), _iso(), test_a_freed_slot_is_used_in_the_same_round(), test_a_job_claimed_after_the_read_is_not_committed_this_round(), _other_advancer_claims_and_b_finishes(), test_a_job_that_ends_first_is_committed_in_its_own_round_and_the_run_stays_open(), test_job_without_a_readable_claim_time_is_not_committed_this_round() (+4 more)

### Community 405 - "test_the_runs_to_settle_leave_out_listed_runs_that_read_back_finished"
Cohesion: 0.29
Nodes (3): _ListedStore, test_the_runs_to_settle_leave_out_listed_runs_that_read_back_finished(), row()

### Community 406 - "_stopped_by_its_own_claim"
Cohesion: 0.33
Nodes (3): _item_at_failed_condition(), _stopped_by_its_own_claim(), _was_resent()

### Community 409 - "_resource_label"
Cohesion: 0.33
Nodes (3): _logical_base(), _resource_label(), test_explicit_denies_are_only_on_the_task_roles_and_the_advancers_and_never_block_reading()

### Community 411 - "patch-package 补丁 @cucumber+cucumber+13.0.0"
Cohesion: 0.40
Nodes (5): 默认 AI 判断的裸 When/Then step, 补丁的保守回退策略, patch-package 补丁 @cucumber+cucumber+13.0.0, 精确 pin cucumber 13.0.0 的版本约束, B1 退役清单（cucumber 入口 + 补丁 + bdd conftest）

### Community 412 - "load_named_details"
Cohesion: 0.05
Nodes (25): NamedDetailMissing, JobOutcome, load_named_details(), run_duration_ms(), generate_report_from_record(), _job_outcome_to_dict(), _CountingStore, _jr() (+17 more)

### Community 413 - "cloud"
Cohesion: 0.29
Nodes (3): cloud(), target(), one()

### Community 415 - "词表与退役词"
Cohesion: 0.40
Nodes (5): 小结, 线索没有覆盖的改动点, 词表-1（mixed，M）, 词表与退役词, 逐条

### Community 416 - "error-text.mts"
Cohesion: 0.29
Nodes (6): errorText(), ADR-0042, oneLineError(), W_EDGES, W_ONLY, W_RUN

### Community 417 - "test_ddb_capacity.py"
Cohesion: 0.08
Nodes (10): _report_lines(), test_a_gsi_query_with_total_reports_its_units_as_unsplit_not_as_the_table(), test_a_malformed_request_still_gets_the_sdk_validation_error(), test_a_request_whose_response_has_no_consumed_capacity_is_marked_and_not_counted_as_zero(), test_a_response_with_some_index_detail_but_no_table_entry_reports_the_rest_as_unsplit(), test_a_write_with_total_that_also_writes_an_index_reports_its_units_as_unsplit(), test_requests_from_other_threads_and_separately_built_sessions_are_recorded(), test_the_pipe_setups_really_exercise_the_failure_paths() (+2 more)

### Community 418 - "read_project_arn"
Cohesion: 0.33
Nodes (4): read_project_arn(), test_read_project_arn_missing_parameter_is_none(), test_read_project_arn_other_errors_propagate(), test_read_project_arn_returns_stored_value()

### Community 423 - "FeatureContractError"
Cohesion: 0.08
Nodes (19): FeatureContractError, _index_ast_lines(), record(), record_children(), _map_argument(), parse_feature(), ParsedScenario, _scenario_line_and_example_line() (+11 more)

### Community 425 - "行为文档（随所改行为的实装批同一提交改）"
Cohesion: 0.40
Nodes (4): 小结, 线索没有覆盖的改动点, 行为文档（随所改行为的实装批同一提交改）, process_lock_holder()

### Community 427 - "test_list_workers_json_keys_match_contract_doc"
Cohesion: 0.29
Nodes (4): _documented_keys(), _sections(), test_list_workers_json_keys_match_contract_doc(), leaf_keys()

### Community 429 - "FakeContainer"
Cohesion: 0.04
Nodes (46): _at(), CountingEcs, _failing_mapping_put(), FakeContainer, _out(), _push(), _retire_now(), Spy (+38 more)

### Community 431 - "评分子代理提示词模板"
Cohesion: 0.67
Nodes (4): gherkai agent skill 包, evals.json（评测集与 fixture 索引）, 评分子代理提示词模板, skills/ 目录说明

### Community 432 - "ADR 0043: 随 CLI 发行的 agent skill"
Cohesion: 0.06
Nodes (38): 机制四：CAS(pending→running) 控严格并发, events 表（append-only 真值日志）, 退出观察者（ECS STOPPED → task_exited）, job timeout（两层声明 → definition 载体 → 三路 enforce）, kicker Lambda（冷启动推进器）, plan_next（纯决策：该启哪些 pending、是否 finalize）, project（纯归约：events + baseline → RunState）, status --wait 接力推进 (+30 more)

### Community 436 - "_RecordingResultStore"
Cohesion: 0.16
Nodes (6): _FailsOnSecondSave, _RecordingResultStore, test_a_round_that_cannot_save_a_verdict_starts_no_job(), test_a_save_failure_in_the_redo_pass_keeps_what_the_first_pass_wrote(), save_job_result(), test_later_verdict_write_failure_leaves_the_run_uncommitted()

### Community 439 - "staging_names"
Cohesion: 0.15
Nodes (7): is_run_name(), is_staging_name(), staging_names(), test_every_generated_staging_name_has_the_recognized_shape(), test_is_run_name(), test_is_staging_name_accepts_only_the_generated_shape(), test_staging_names_lists_only_the_shape_and_reads_a_missing_root_as_empty()

### Community 446 - "状态取法与结束写（core 与两个 RunStore adapter）"
Cohesion: 0.67
Nodes (3): 状态取法与结束写（core 与两个 RunStore adapter）, 线索没有覆盖的改动点, 逐条

### Community 454 - "输入契约：一个 scope 的 Job（展开后的有序 step）"
Cohesion: 0.50
Nodes (4): assertionVotes 投票次数, {id, name} 双标识, 输入契约：一个 scope 的 Job（展开后的有序 step）, votes 只记 tally 不记 per-vote 序列

### Community 456 - "cli/tests/conftest.py"
Cohesion: 0.10
Nodes (11): ClosingLockHolder, _empty_aws_file(), _host_independent_filesystem_type(), lock_holder(), _no_project_config_from_the_environment(), _no_real_aws_credentials(), _no_real_tunnel_sdk(), _presentation_is_environment_independent() (+3 more)

### Community 459 - "_StubBackend"
Cohesion: 0.06
Nodes (18): _StateStub, _stub_advance_host(), _stub_kicker_steps(), _StubBackend, test_a_failed_error_ending_is_logged_and_fails_the_record(), test_a_failure_in_a_run_timer_invocation_fails_the_invocation(), test_a_report_the_overdue_timer_cannot_write_is_logged_with_its_category(), test_advance_branches_on_tick_outcome() (+10 more)

### Community 461 - "surface.mts"
Cohesion: 0.05
Nodes (38): AcquireResult, AddressReading, CLASSIFICATION_KEY, ControlItem, Controls, ControlsMissing, DeviceSurfaceModule, FINALIZING_ACT_MESSAGE (+30 more)

### Community 462 - "收尾"
Cohesion: 0.67
Nodes (3): 小结, 收尾, 线索没有覆盖的改动点

### Community 463 - "test_cli_json_contract.py"
Cohesion: 0.07
Nodes (26): _assert_check_names_documented(), _assert_documented(), _assert_list_runs_value_types(), _device_selections(), _documented_keys(), _mk(), _plan_form(), _run_top_level_row() (+18 more)

### Community 466 - "toClassification"
Cohesion: 0.67
Nodes (3): attachClassification(), readClassification(), toClassification()

### Community 497 - "推进权与状态投影：实装线索逐条对到 code 的摸底"
Cohesion: 0.13
Nodes (15): 删除过程文档之前找到、ADR 里还没有的内容, 判定明细点名与落库写序, 小结, 小结, 小结, 小结, 报告, 推进权与状态投影：实装线索逐条对到 code 的摸底 (+7 more)

### Community 508 - "test_retired_at_of_the_replaced_revision_is_read_after_the_mapping_write"
Cohesion: 0.19
Nodes (4): Clock, before_put(), test_retired_at_of_the_replaced_revision_is_read_after_the_mapping_write(), after_put()

### Community 569 - "cli.py"
Cohesion: 0.04
Nodes (24): cdk_command(), check_cdk(), check_node(), classify_vpc_state(), _error_code(), _has_aws_credentials(), _is_credential_error(), _make_cfn_client() (+16 more)

### Community 614 - "ADR 0024: worker–core 协议"
Cohesion: 0.09
Nodes (104): cli/DEVELOPMENT.md, cli 包 contributor 文档, gherkai 命令行发行包入口页, agent skill (gherkai skill), 无状态批量运行 (stateless batch execution), core 包 contributor 文档, core 测试说明（单测 + 集成测试）, gherkai-deploy-aws contributor 手册 (+96 more)

## Ambiguous Edges - Review These
- `终止契约（core 请求 worker 优雅停止）` → `step 顺序 = 书写顺序，keyword 只决定派发`  [AMBIGUOUS]
  docs/adr/0025-plan-module-feature-to-jobs.md · relation: references
- `Cloud Backend Upgrade Windows Diagram` → `Cloud Delivery Identity Diagram`  [AMBIGUOUS]
  docs/diagrams/cloud-backend-upgrade-windows.svg · relation: conceptually_related_to
- `Cloud Delivery Identity Diagram` → `Execution Cloud Cascade Diagram`  [AMBIGUOUS]
  docs/diagrams/execution-cloud-cascade.svg · relation: conceptually_related_to
- `Configuration Env Inheritance Diagram` → `Getting Started Component Ownership Diagram`  [AMBIGUOUS]
  docs/diagrams/getting-started-component-ownership.svg · relation: conceptually_related_to
- `五层职责切分（用例/产品/执行/浏览器/被测应用）` → `本机应用测试隧道拓扑图`  [AMBIGUOUS]
  docs/diagrams/local-app-testing-tunnel-topology.svg · relation: conceptually_related_to
- `五层职责切分（用例/产品/执行/浏览器/被测应用）` → `README 运行时拓扑图`  [AMBIGUOUS]
  docs/diagrams/readme-runtime-topology.svg · relation: conceptually_related_to
- `架构总览：五层结构、一次 run 的生命周期、包与发行物` → `scenario 到 job 图`  [AMBIGUOUS]
  docs/diagrams/writing-features-scenario-to-job.svg · relation: conceptually_related_to
- `执行与推进模型导览（run/submit × local/cloud）` → `run 执行图`  [AMBIGUOUS]
  docs/diagrams/run-execution.svg · relation: references

## Knowledge Gaps
- **494 isolated node(s):** `DeviceWarmup`, `AdapterRegistry`, `AppiumConnector`, `CapabilityProbe`, `DeviceFinalizer` (+489 more)
  These have ≤1 connection - possible missing edges or undocumented components. (Counts symbols only; 7730 node(s) total have ≤1 connection when file, concept and rationale nodes are included.)
- **136 thin communities (<3 nodes) omitted from report** — run `graphify query` to explore isolated nodes.

## Suggested Questions
_Questions this graph is uniquely positioned to answer:_

- **Why does `Midscene 引擎开发笔记（contributor）` connect `ADR 0024: worker–core 协议` to `bin.mts`, `决策`, `User Guide 入口`, `ADR 0044: 引擎模型选择与覆盖`, `CONTRIBUTING（contributor 入口）`?**
  _High betweenness centrality (0.166) - this node is a cross-community bridge._
- **Are the 457 inferred relationships involving `Status` (e.g. with `_cmd_list_runs()` and `TerminalStore`) actually correct?**
  _`Status` has 457 INFERRED edges - model-reasoned connections that need verification._
- **What connects `DeviceWarmup`, `AdapterRegistry`, `AppiumConnector` to the rest of the system?**
  _494 weakly-connected nodes found - possible documentation gaps or missing edges._
- **Should `guard.mts` be split into smaller, more focused modules?**
  _Cohesion score 0.0539906103286385 - nodes in this community are weakly interconnected._
- **Why does `core 包 contributor 文档` connect `ADR 0024: worker–core 协议` to `User Guide 入口`, `model.py`, `core/tests/test_redact.py`, `test_stores.py`, `test_persist.py`, `plan`, `use_color`, `CONTRIBUTING（contributor 入口）`?**
  _High betweenness centrality (0.058) - this node is a cross-community bridge._

### Low-confidence Hints
_AMBIGUOUS edges — the extractor was unsure. Verify before acting on these._

- **What is the exact relationship between `终止契约（core 请求 worker 优雅停止）` and `step 顺序 = 书写顺序，keyword 只决定派发`?**
  _Edge tagged AMBIGUOUS (relation: references) - confidence is low._
- **What is the exact relationship between `Cloud Backend Upgrade Windows Diagram` and `Cloud Delivery Identity Diagram`?**
  _Edge tagged AMBIGUOUS (relation: conceptually_related_to) - confidence is low._