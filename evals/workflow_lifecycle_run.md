# A05、A07 逐轮核验记录

2026-12-31，在 Linux、Python 3.12.14、DuckDB 1.1.3 上运行。基础版本为 `a6394dac7dac9ad0e9d1fe6cd8f2bc17f936191c`。依赖来自 `backend/requirements.txt`，复现步骤见[运行说明](workflow_lifecycle.md)。

**本次仅做受控回放，提供商请求 0 次。** 真实上传、会话、契约校验、DuckDB、Plotly 数据生成、历史和 CSV 下载均在本地执行。模型决策由脚本提供。未做浏览器目视验收或真实模型复跑，原[黄金集记录](analyst_workflow_gold_v1/README.md)中的首轮真实模型完整业务通过数仍为 0/8。

## 受控回放

```sh
python -X utf8 scripts/score_analyst_workflow.py --replay validation-v1 --require-pass
```

| 轮次 | 交付核验 | 表内合计（元） | 成功调用查询次数 | 其中重复 | 应用重试 |
| --- | --- | --- | ---: | ---: | ---: |
| A05 T1 | 2 月总计，利润缺必要输入 | 商品 590，退款 50，退款后 540 | 3 | 1 | 0 |
| A05 T2 | 分地区列出三项金额 | 商品 590，退款 50，退款后 540 | 2 | 1 | 0 |
| A07 T1 | 2 月地区比较 | 商品 590 | 3 | 1 | 0 |
| A07 T2 | 改看 1 月，保留商品口径 | 商品 715 | 2 | 1 | 0 |
| A07 T3 | 保留 1 月和地区，图改用退款后金额 | 商品 715，退款 50，退款后 665 | 2 | 1 | 0 |

5 轮自动检查均通过，两项任务的最终分和生命周期分均为 100。两项任务的末轮、最后适用检查和全程自动达标数均为 2/2。业务成功率留空。每轮同一版本的最终查询都在 `router` 和 `execute_sql` 各成功调用一次。共观察到 12 次成功调用，其中 5 次重复，应用重试 0 次。评测保留这些调用，尚未优化产品执行路径。

独立用 CSV 和十进制定点算术按订单归集商品与已结退款，再按地区汇总。1 月华东的 O01 有两条明细，商品为 2 × 100 + 50 = 250，已结退款为 30 + 20 = 50。直接把明细与退款相连会重复计数。1 月华东、华北、华南退款后分别为 200、225、240 元。2 月 O08 的 25 元仍待结算，不得扣除。核对以全表逐行为准，合计仅供快速阅读。

## 负对照

```sh
python -X utf8 -m pytest -q backend/tests/test_workflow_lifecycle.py -k stale_middle_chart
```

对回放副本中的 A07，仅将第二轮的图替换成第一轮图，同步副本的图表文件和历史快照。第二轮表格仍正确，第三轮图表恢复。原始回放不变。用 `--run` 对副本单评 A07 并启用 `--require-pass`，得到退出码 1。

| 轮次 | 有效检查通过 | 分数 | 变化 |
| --- | ---: | ---: | --- |
| T1 | 10/10 | 100 | 2 月表和图正确 |
| T2 | 9/10 | 90 | 1 月替代 2 月，旧图触发 `chart` 回归 |
| T3 | 10/10 | 100 | 已结退款后金额替代商品展示指标，`chart` 恢复 |

14 项不同要求的最后适用检查全部通过，最终分 100。图表项曾经失守，生命周期分为 50，其余 13 项各 100，平均 **96.4286**。末轮和最后适用检查都达标，全程未达标。此对照只验证评分器能识别早期错误。

## 基线与复查

```sh
python -X utf8 scripts/build_analyst_workflow_gold.py --check
python -X utf8 scripts/run_analyst_workflow_eval.py --check --name baseline
python -X utf8 -m pytest -q backend/tests/test_analyst_workflow_gold.py backend/tests/test_workflow_eval_runner.py backend/tests/test_business_contract_binding.py backend/tests/test_multiturn_quality.py backend/tests/test_scope_journey.py backend/tests/test_workflow_lifecycle.py
python -X utf8 -m pytest -q --tb=short
```

首次运行时词表下载返回 403。使用公开发行包中的相同词表，按 Python `tiktoken` 内置 SHA-256 验证后缓存，在基线和改动版使用相同环境。原相关测试不含新增文件，缓存就绪后为 27 通过、1 失败。失败项为 `test_frozen_pack_and_actual_csv_are_consistent`。仅恢复原清单所需的检出换行约定后，原始校验入口通过，覆盖 8 个任务、20 条消息、21 组参考事实。未改写冻结答案、清单或生成脚本。

本次相关测试 58 通过，含新增 30 项。完整后端基线为 1003 通过、35 失败、15 跳过，改动后为 1034 通过、34 失败、15 跳过。按 pytest 测试名比较，无新增失败。全量仍未通过，已见内存会话后端缺少历史读取方法、重试次数不符、缺少图形文件、其他测试包哈希差异以及 Linux 下的 Windows 密钥存储限制。原有多轮测试单独运行通过，在全量套件中仍受会话后端状态影响。

<details>
<summary>本次全量运行仍失败的 34 项</summary>

~~~text
backend/tests/test_agent_retry_flow.py::test_validation_failure_stops_with_feedback_at_budget[SELECT customer FROM orders WHERE price < 0]
backend/tests/test_agent_retry_flow.py::test_validation_failure_stops_with_feedback_at_budget[SELECT customer, NULL AS decline_rank FROM orders]
backend/tests/test_agent_retry_flow.py::test_execution_failure_is_counted_once_per_attempt
backend/tests/test_agent_retry_flow.py::test_missing_data_stops_at_budget
backend/tests/test_agent_retry_flow.py::test_correction_keeps_metric_context
backend/tests/test_analysis_pipeline.py::test_catalog_definition_does_not_swallow_a_table_overview
backend/tests/test_analyst_calibration.py::test_all_approved_scenarios_have_a_method_without_copying_olist_answers
backend/tests/test_api.py::test_ask_accepts_json_body_and_returns_full_response
backend/tests/test_boards.py::test_nested_investigation_sources_use_exact_paths_for_boards_and_complete_results
backend/tests/test_calculation_contract.py::test_router_repairs_only_the_invalid_plan_once_and_preserves_the_request[True]
backend/tests/test_calculation_contract.py::test_router_repairs_only_the_invalid_plan_once_and_preserves_the_request[False]
backend/tests/test_chart_gold_v2.py::test_new_reference_is_frozen_and_does_not_change_v1
backend/tests/test_cleaning_assistant.py::test_cleaning_graph_has_no_sql_and_memory_keeps_only_proposed_state
backend/tests/test_cleaning_assistant.py::test_graph_keeps_the_actual_cleaning_receipt_in_the_api_response
backend/tests/test_database_settings.py::test_database_password_encrypted_and_bound_to_exact_connection
backend/tests/test_grouped_clarification.py::test_grouped_confirmation_resumes_real_sql_with_only_the_analysts_choices
backend/tests/test_live_gold_eval.py::test_supplementary_gold_is_frozen_and_uses_new_inputs
backend/tests/test_local_api.py::test_python_receipt_survives_response_restart_and_context[False]
backend/tests/test_local_api.py::test_python_receipt_survives_response_restart_and_context[True]
backend/tests/test_local_api.py::test_declared_calculation_and_constraint_receipts_survive_restart
backend/tests/test_local_api.py::test_local_query_uses_real_graph_and_saves_answer
backend/tests/test_local_api.py::test_data_overview_saves_real_partial_previews_without_inventing_a_sql_run
backend/tests/test_local_api.py::test_model_settings_cannot_change_during_another_tabs_running_task
backend/tests/test_local_api.py::test_thinking_mode_save_read_cache_switch_and_connection_test_agree
backend/tests/test_local_api.py::test_empty_query_delivery_and_coverage_survive_history_restart
backend/tests/test_local_api.py::test_pseudo_tool_reply_is_not_saved_as_a_successful_business_answer
backend/tests/test_multiturn_quality.py::test_followups_keep_scope_both_metrics_and_stop_at_missing_costs
backend/tests/test_product_workflow.py::test_cancel_after_cleaning_preserves_receipt_and_skips_board
backend/tests/test_product_workflow.py::test_selected_board_can_be_updated_from_chat_without_changing_the_attachment_snapshot
backend/tests/test_task_api.py::test_task_real_graph_evidence_survives_restart
backend/tests/test_task_api.py::test_cancel_in_actual_graph_prevents_sql_execution_and_data_changes
backend/tests/test_task_api.py::test_thinking_change_is_blocked_until_inflight_task_finishes_cancelling
backend/tests/test_task_api.py::test_ordinary_question_can_use_the_bounded_investigation_and_report
backend/tests/test_workbench_api.py::test_cleaning_four_operations_query_and_undo_form_one_versioned_journey
~~~

</details>
