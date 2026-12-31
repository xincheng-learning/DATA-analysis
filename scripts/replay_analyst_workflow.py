"""Controlled model decisions for offline ASGI regression. Never used by the live runner."""

import hashlib
import json
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from scripts.run_analyst_workflow_eval import PACK, prompt_for, record_case, save, source_hashes

REPLAY_CASES = ("A05", "A07")


def commerce_decision(case_id, index, question, briefing):
    """Script only the model's semantic choices. SQL, approval and rows come from the app."""
    from app.agent.router import RouteDecision

    entity = {
        "table": "orders",
        "keys": ["order_id"],
        "date_field": "order_date",
        "filters": [{"field": "status", "op": "eq", "value": "completed"}],
    }
    sales = {
        "id": "sales",
        "label": "商品销售额",
        "unit": "元",
        "op": "sum_product",
        "entity": entity,
        "fact_table": "items",
        "fact_keys": ["order_id"],
        "left_field": "quantity",
        "right_field": "unit_price",
        "confirmation_quote": briefing,
    }
    refund = {
        "id": "refund",
        "label": "已结退款",
        "unit": "元",
        "op": "sum",
        "entity": entity,
        "fact_table": "refunds",
        "fact_keys": ["order_id"],
        "field": "amount",
        "filters": [{"field": "status", "op": "eq", "value": "settled"}],
        "absence": "zero",
        "confirmation_quote": briefing,
    }
    net = {
        "id": "net_sales",
        "label": "退款后金额",
        "unit": "元",
        "op": "subtract",
        "numerator": "sales",
        "denominator": "refund",
        "confirmation_quote": briefing,
    }
    chart = case_id == "A07"
    january = chart and index > 0
    finance = not chart or index == 2
    definitions = [sales] if index == 0 else []
    if finance and (index == 0 or chart):
        definitions.extend([refund, net])
    metrics = ["sales", "refund", "net_sales"] if finance else ["sales"]
    request = {
        "id": "amounts",
        "metrics": [{"metric_id": key, "column": key} for key in metrics],
        "group_by": [{"field": "region", "column": "region"}] if chart or index else [],
        "period": {"start": "2026-01-01", "end": "2026-02-01"}
        if january
        else {"start": "2026-02-01", "end": "2026-03-01"},
    }
    parts = [
        {
            "requirement": "本轮金额表",
            "criterion": {
                "answer_type": "table",
                "metric_request_id": "amounts",
                "request_quote": question,
            },
        }
    ]
    if chart:
        # The table reconciles all three amounts. The final chart compares only net amounts.
        parts.append(
            {
                "requirement": "地区比较图",
                "criterion": {
                    "answer_type": "chart",
                    "result_stage": "amounts",
                    "request_quote": question,
                    "result_columns": ["region", "net_sales" if finance else "sales"],
                },
            }
        )
    if not chart and index == 0:
        parts.append(
            {
                "requirement": "净利润能否算",
                "criterion": {
                    "answer_type": "feasibility",
                    "metric_ids": ["profit"],
                    "request_quote": "净利润能否算",
                },
            }
        )
    return RouteDecision(
        route="viz" if chart else "sql",
        reason="按已确认的原订单口径计算",
        analysis_brief={
            "goal": question,
            "parts": parts,
            "revision_quote": question if index else "",
            "metric_requests": [request],
            "metric_definitions": definitions,
        },
    )


def report_decision(messages):
    """Use evidence IDs returned by this run, without supplying numbers or SQL."""
    from app.analysis_report import ReportPlan

    cards = json.loads(messages[-1].content)["evidence"]
    ids = [card["id"] for card in cards if card["kind"] == "row"]
    charts = [card["id"] for card in cards if card["kind"] == "chart_artifact"]
    return ReportPlan(
        findings=[{"text": "按当前条件列示地区金额。", "evidence_ids": ids}],
        coverage=[
            {
                "requirement_index": i,
                "status": "answered" if refs else "unanswered",
                "evidence_ids": refs,
            }
            for i, refs in enumerate([ids, charts])
        ],
    )


async def replay_cases(output: Path, selected=REPLAY_CASES):
    from app import analysis_report, main, session
    from app.agent import nodes, router
    from app.config import settings
    from app.tools import dataset_manager, viz

    if not selected or set(selected) - set(REPLAY_CASES) or len(selected) != len(set(selected)):
        raise ValueError("Supported offline cases: A05, A07")
    cases = json.loads((PACK / "cases.json").read_text(encoding="utf-8"))["cases"]
    output.mkdir(parents=True, exist_ok=False)
    save(
        output / "configuration.json",
        {
            "mode": "scripted_asgi",
            "live_model_called": False,
            "provider_requests": 0,
            "pack_sha256": hashlib.sha256((PACK / "manifest.json").read_bytes()).hexdigest(),
            "sources": source_hashes(Path(__file__).resolve()),
            "cases": list(selected),
            "scope": "Scripted router, chart choices and report language. Real upload, /ask, history and CSV.",
        },
    )
    # Keep provider configuration and user sessions out of the controlled replay.
    data = output / "app-data"
    manager = dataset_manager.DatasetManager()
    store = session.SessionStore(backend=session.SQLiteBackend(data / "datapilot.sqlite3"))
    with ExitStack() as stack:
        stack.callback(manager.close_all)
        stack.enter_context(
            patch.multiple(
                settings,
                app_mode="local",
                local_data_dir=data,
                session_backend="sqlite",
                llm_api_key=None,
                llm_base_url=None,
                llm_model=None,
                cors_allowed_origins="http://localhost:8000",
            )
        )
        stack.enter_context(patch.object(main.limiter, "enabled", False))
        stack.enter_context(patch.object(session, "_store", store))
        stack.enter_context(patch.object(dataset_manager, "_manager", manager))
        stack.enter_context(patch.object(main, "get_chat_llm", return_value=object()))
        stack.enter_context(
            patch.object(nodes, "_get_llm", side_effect=AssertionError("Unexpected free SQL"))
        )
        stack.enter_context(
            patch.object(
                httpx.HTTPTransport, "handle_request", side_effect=AssertionError("No provider")
            )
        )
        stack.enter_context(
            patch.object(
                analysis_report,
                "get_structured_llm",
                return_value=SimpleNamespace(invoke=report_decision),
            )
        )
        transport = httpx.ASGITransport(app=main.app, client=("127.0.0.1", 12345))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://localhost:8000"
        ) as client:
            for case in cases:
                if case["id"] not in selected:
                    continue
                with scripted_models(case, router, viz):
                    await record_case(client, case, "offline-" + case["id"].lower(), output)


def scripted_models(case, router, viz):
    """A decision is disclosed only when the router receives that exact current prompt."""

    def route(messages):
        question = messages[-1].content.rsplit("Current question: ", 1)[-1]
        index = next(i for i in range(len(case["turns"])) if prompt_for(case, i) == question)
        return commerce_decision(
            case["id"], index, case["turns"][index]["message"], case["public_input"]["briefing"]
        )

    def chart(messages):
        net = "net_sales" in messages[-1].content
        return viz.ChartSpec(
            chart_type="bar",
            x_column="region",
            y_column="net_sales" if net else "sales",
            title="退款后金额" if net else "商品销售额",
            x_label="地区",
            y_label="金额（元）",
        )

    stack = ExitStack()
    stack.enter_context(
        patch.object(router, "_get_router_llm", return_value=SimpleNamespace(invoke=route))
    )
    stack.enter_context(
        patch.object(viz, "_get_chart_llm", return_value=SimpleNamespace(invoke=chart))
    )
    return stack
