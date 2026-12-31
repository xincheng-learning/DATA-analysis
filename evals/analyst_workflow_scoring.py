"""Read-only verification of analyst workflow recordings. Never execute recorded SQL."""

from __future__ import annotations

import csv
import hashlib
import json
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from pathlib import Path
from statistics import mean

from evals.gold_dataset import compare_rows
from evals.workflow_lifecycle import score_timeline
from scripts.run_analyst_workflow_eval import PACK, ROOT, prompt_for

# Only the deltas are authored. The current table is checked against the original
# per-turn facts, separately from retained requirements like version and grain.
COMMON = ("data_version", "frozen_basis", "execution", "history", "delivery")
SCHEDULES = {
    "A07": {
        "T1": {
            "add": [*COMMON, "period.feb", "by_region", "metric.gross", "chart", "fact.feb_regions"]
        },
        "T2": {"replace": {"period.feb": "period.jan", "fact.feb_regions": "fact.jan_regions"}},
        "T3": {
            "replace": {"metric.gross": "metric.net", "fact.jan_regions": "fact.jan_region_finance"}
        },
    },
    "A05": {
        "T1": {
            "add": [*COMMON, "period.feb", "metric.finance", "profit_boundary", "fact.feb_finance"]
        },
        "T2": {
            "replace": {
                "fact.feb_finance": "fact.feb_region_finance",
                "profit_boundary": "continue_without_costs",
            },
            "add": ["by_region"],
        },
    },
}
PERIODS = {
    "period.feb": {"start": "2026-02-01", "end": "2026-03-01"},
    "period.jan": {"start": "2026-01-01", "end": "2026-02-01"},
}


def read(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def digest(value):
    return sha(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    )


def verdict(ok):
    return "pass" if ok else "fail"


def execution_evidence(record, previous_queries):
    """Count successful invocations, not SQL proposals, failed attempts or blocked retries."""
    final = record.get("final") or {}
    groups = defaultdict(list)
    for entry in record.get("queries", []):
        if entry["status"] == "succeeded":
            groups[entry["data_version"], entry["sql_sha256"]].append(entry["node"])
    repeats = []
    for key, nodes in groups.items():
        if len(nodes) > 1 or key in previous_queries:
            repeats.append(
                {
                    "data_version": key[0],
                    "sql_sha256": key[1],
                    "nodes": nodes,
                    "prior_turns": list(previous_queries.get(key, [])),
                }
            )
        previous_queries.setdefault(key, []).append(record["turn"])
    statement = (final.get("sql") or "").strip().rstrip(";").strip()
    sql_hash = sha(statement.encode()) if statement else None
    evidence = final.get("evidence") or {}
    trace = record.get("trace", [])
    traced = (
        trace == evidence.get("trace")
        and not evidence.get("budget_exhausted")
        and any(
            step.get("node") == "execute_sql"
            and step.get("status") == "succeeded"
            and step.get("sql") == final.get("sql")
            and step.get("row_count") == final.get("row_count")
            for step in trace
        )
    )
    return {
        "sql_sha256": sql_hash,
        "executed": traced
        and "execute_sql" in groups.get((final.get("data_version"), sql_hash), []),
        "succeeded_calls": sum(map(len, groups.values())) if "queries" in record else None,
        "repeats": repeats,
        "retry_count": final.get("retry_count"),
        "failed_nodes": [s["node"] for s in record.get("trace", []) if s["status"] == "failed"],
        "blocked_nodes": [s["node"] for s in record.get("trace", []) if s["status"] == "blocked"],
    }


def download_verdict(root, label, result):
    """Bind the HTTP download to the same result ID, columns, row count and cells."""
    export = root / "exports" / label
    receipt = read(export.with_suffix(".json"))
    if not receipt:
        return "pending"
    if receipt.get("http_status") != 200 or receipt.get("result_id") != result.get("result_id"):
        return "fail"
    path = export.with_suffix(".csv")
    if not path.is_file():
        return "pending"
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        columns = result.get("columns", [])
        if not columns or columns != reader.fieldnames or len(set(columns)) != len(columns):
            return "fail"
        rows = result.get("rows", [])
        if len(rows) != result.get("row_count"):
            return "pending"
        for row in rows:
            cells = next(reader, {})
            if cells.keys() != row.keys():
                return "fail"
            for key, value in row.items():
                cell = cells[key]
                if isinstance(value, int | float) and not isinstance(value, bool):
                    try:
                        if cell is None or Decimal(cell) != Decimal(str(value)):
                            return "fail"
                    except InvalidOperation:
                        return "fail"
                elif cell != ("" if value is None else value):
                    return "fail"
        return verdict(next(reader, None) is None)


def history_verdict(root, label, index, final, previous):
    """Verify both the just-saved result and the unchanged identities of older messages."""
    current = read(root / "history" / f"{label}.json")
    if not current:
        return "pending"
    messages = [m for m in current.get("messages", []) if m["role"] == "assistant"]
    ids = [m["id"] for m in messages]
    if (
        len(messages) != index + 1
        or len(set(ids)) != len(ids)
        or ids[:-1] != list(previous)
        or current.get("session_id") != final.get("session_id")
        or len(current["messages"]) < 2
        or current["messages"][-2].get("role") != "user"
        or current["messages"][-2].get("content") != final.get("question")
    ):
        return "fail"
    fields = (
        "result_id",
        "columns",
        "rows",
        "data_version",
        "analysis_scope",
        "chart_spec",
        "sql",
        "analysis_process",
        "analysis_report",
    )
    for message in messages:
        meta = message.get("metadata") or {}
        state = (meta.get("analysis_scope_state") or {}).get("status")
        latest = message is messages[-1]
        reference = final if latest else previous.get(message["id"])
        if not reference or state != ("current" if latest else "historical_scope"):
            return "fail"
        if any(meta.get(key) != reference.get(key) for key in fields):
            return "fail"
    return "pass"


def valid_report(final, required):
    """Check the table a reviewer sees and resolve coverage against current evidence cards."""
    report = final.get("analysis_report") or {}
    process = final.get("analysis_process") or {}
    sources = report.get("sources") or []
    table = sources[0].get("table") or {} if len(sources) == 1 else {}
    cards = {card["id"]: card for card in report.get("evidence", [])}
    if not (
        process.get("evidence_status") == "available"
        and process.get("evidence_signature")
        and process.get("brief") == report.get("brief") == final.get("analysis_brief")
        and table.get("rows") == final.get("rows")
        and table.get("columns") == final.get("columns")
        and table.get("total_rows") == final.get("row_count")
        and len(cards) == len(report.get("evidence", []))
    ):
        return False
    linked = set()
    for item in report.get("coverage", []):
        kind = item["answer_type"]
        if kind not in required or item["status"] != "answered" or not item.get("linked"):
            continue
        refs = [cards.get(key, {}) for key in item.get("evidence_ids", [])]
        target = "chart_artifact" if kind == "chart" else "row"
        if all(card.get("data_version") == final.get("data_version") for card in refs) and any(
            card.get("kind") == target for card in refs
        ):
            linked.add(kind)
    return required <= linked


def valid_source(final, upload_version, hashes):
    sources = final.get("data_sources", [])
    versions = {s["table_name"]: s.get("data_version") for s in sources}
    scope = final.get("analysis_scope") or {}
    process = final.get("analysis_process") or {}
    preparation = process.get("preparation") or {}
    basis = preparation.get("execution_basis") or {}
    return (
        upload_version
        and len(sources) == len(versions) == len(hashes)
        and {s["filename"]: s["source"]["raw_sha256"] for s in sources} == hashes
        and all(versions.values())
        and sha(json.dumps(sorted(versions.items())).encode()) == upload_version
        and upload_version
        == final.get("data_version")
        == scope.get("data_version")
        == preparation.get("data_version")
        == basis.get("data_version")
        and process.get("sources")
        and all(s.get("data_version") == upload_version for s in process["sources"])
        and scope.get("table_versions")
        and set(scope["table_versions"])
        == {s["source"] for s in scope.get("calculation_stages", []) if s["source"] in versions}
        and all(versions.get(k) == v for k, v in scope["table_versions"].items())
    )


def status_filter(filters, value):
    return (
        len(filters) == 1
        and filters[0]["field"].split(".")[-1] == "status"
        and (filters[0]["op"], filters[0]["value"]) == ("eq", value)
    )


def metric_roles(definitions):
    """Map aliases by confirmed field semantics. Never select a column by its values."""
    roles = {}
    for key, definition in definitions.items():
        entity = definition.get("entity") or {}
        if not (
            entity.get("table") == "orders"
            and entity.get("keys") == ["order_id"]
            and entity.get("date_field") == "order_date"
            and status_filter(entity["filters"], "completed")
            and definition.get("unknowns") == "require_complete"
            and (definition.get("fact_keys") or entity["keys"]) == ["order_id"]
        ):
            continue
        if (
            definition["op"] == "sum_product"
            and definition["fact_table"] == "items"
            and {definition["left_field"], definition["right_field"]} == {"quantity", "unit_price"}
            and not definition["filters"]
        ):
            roles[key] = "sales"
        elif (
            definition["op"] == "sum"
            and definition["fact_table"] == "refunds"
            and definition["field"] == "amount"
            and status_filter(definition["filters"], "settled")
            and definition["absence"] == "zero"
        ):
            roles[key] = "refund"
    for key, definition in definitions.items():
        if (
            definition["op"] == "subtract"
            and roles.get(definition["numerator"]) == "sales"
            and roles.get(definition["denominator"]) == "refund"
        ):
            roles[key] = "net_sales"
    return roles


def contract_evidence(record, initial, briefing):
    final = record["final"]
    brief = final.get("analysis_brief") or {}
    contract = brief.get("business_contract") or {}
    scope = final.get("analysis_scope") or {}
    registry = record.get("definition_registry") or {}
    versions = contract.get("definition_versions") or {}
    definitions = {k: registry.get("versions", {}).get(v, {}) for k, v in versions.items()}
    requests = contract.get("requests") or []
    request = requests[0] if len(requests) == 1 else {}
    plan = brief.get("calculation_plan") or {}
    basis = ((final.get("analysis_process") or {}).get("preparation") or {}).get(
        "execution_basis"
    ) or {}
    valid = (
        versions
        and versions == scope.get("business_definition_versions")
        and digest(contract) == brief.get("business_contract_hash")
        and sha(json.dumps(plan, sort_keys=True, ensure_ascii=False).encode())
        == basis.get("plan_sha256")
        and plan.get("stages") == scope.get("calculation_stages")
        and [digest(stage) for stage in plan.get("stages", [])] == contract.get("stage_hashes")
        and all(versions.get(k) == v for k, v in initial.items())
        and all(
            digest(d) == versions[k] == registry.get("active", {}).get(k)
            and d.get("id") == k
            and d.get("confirmation_quote")
            and d["confirmation_quote"] in briefing
            for k, d in definitions.items()
        )
    )
    roles = metric_roles(definitions) if valid else {}
    columns = {
        m["column"]: roles[m["metric_id"]]
        for m in request.get("metrics", [])
        if m["metric_id"] in roles
    }
    if request.get("group_by"):
        columns.update({g["column"]: g["field"] for g in request["group_by"]})
    return request, columns, verdict(valid and "sales" in roles.values()) if registry else "pending"


def chart_verdict(root, label, final, expected, metric, columns):
    """Match labelled points, including horizontal bars, independently of row order."""
    spec = final.get("chart_spec")
    if not spec or final.get("chart_error"):
        return "fail"
    saved = read(root / "charts" / f"{label}-root.json")
    if not saved:
        return "pending"
    if saved != spec:
        return "fail"
    traces = spec.get("data", [])
    if len(traces) != 1:
        return "pending"  # A multi-series chart requires reviewer mapping.
    trace = traces[0]
    if trace.get("type") not in {"scatter", "bar", "pie"}:
        return "pending"
    x, y = ("labels", "values") if trace["type"] == "pie" else ("x", "y")
    if trace.get("orientation") == "h":
        x, y = y, x
    if not trace.get(x) or len(trace[x]) != len(trace.get(y, [])):
        return "fail"
    drawn = (trace.get("meta") or {}).get("metric_column")
    if drawn and columns.get(drawn, drawn) != metric:
        return "fail"
    actual = [{"region": k, metric: v} for k, v in zip(trace[x], trace[y], strict=True)]
    target = [{"region": row["region"], metric: row[metric]} for row in expected["rows"]]
    return verdict(compare_rows(actual, target, **expected["comparison"]))


def check_commerce(root, case, index, data, record, active, answers, previous, execution):
    turn = case["turns"][index]
    label = f"{case['id']}-{turn['id']}"
    final = record["final"]
    (fact,) = turn["expected_fact_ids"]
    expected = answers[fact]
    initial = (data["turns"][0].get("final") or {}).get("analysis_scope") or {}
    request, columns, frozen = contract_evidence(
        record, initial.get("business_definition_versions", {}), case["public_input"]["briefing"]
    )
    scope = final.get("analysis_scope") or {}
    actual = final.get("rows") or []
    prior_ids = {(t.get("final") or {}).get("result_id") for t in data["turns"][:index]}
    checks = {c["id"]: c["status"] for c in final.get("checks", [])}
    linked = (final.get("analysis_report") or {}).get("coverage") or []
    required = {"table", "chart"} if "chart" in active else {"table"}
    valid_execution = (
        execution["executed"]
        and final.get("result_id")
        and final["result_id"] not in prior_ids
        and not any(
            final.get(k)
            for k in ("error", "result_error", "validation_failure", "output_limit_reached")
        )
        and all(
            checks.get(k) == "passed"
            for k in ("compiled_execution", "business_definition", "source_integrity")
        )
        and "failed" not in checks.values()
    )
    result = {
        "execution": verdict(valid_execution) if "queries" in record else "pending",
        "frozen_basis": frozen,
        "data_version": verdict(valid_source(final, data["upload_version"], data["file_sha256"]))
        if data.get("upload_version") and data.get("file_sha256")
        else "pending",
        "history": history_verdict(root, label, index, final, previous),
        "delivery": verdict(
            scope.get("result_status") == "complete" and valid_report(final, required)
        ),
        f"fact.{fact}": verdict(
            final.get("row_count") == len(actual)
            and compare_rows(actual, expected["rows"], column_map=columns, **expected["comparison"])
        ),
    }
    if result["delivery"] == "pass":
        result["delivery"] = download_verdict(root, label + "-root", final)
    for key in active:
        if key in PERIODS:
            result[key] = verdict(request.get("period") == PERIODS[key])
        if key.startswith("metric."):
            metrics = {columns.get(m["column"]) for m in request.get("metrics", [])}
            required_metrics = (
                {"sales"} if key == "metric.gross" else {"sales", "refund", "net_sales"}
            )
            result[key] = (
                verdict(not request.get("filters") and metrics == required_metrics)
                if frozen == "pass"
                else "pending"
            )
    if "by_region" in active:
        result["by_region"] = verdict(
            [g["field"] for g in request.get("group_by", [])] == ["region"]
        )
    if "chart" in active:
        metric = "net_sales" if "metric.net" in active else "sales"
        result["chart"] = chart_verdict(root, label, final, expected, metric, columns)
    if "profit_boundary" in active:
        needs_input = any(
            d["metric_id"] == "profit" and d["status"] == "needs_input" and d["missing"]
            for d in (final.get("analysis_brief") or {}).get("metric_dependencies", [])
        )
        result["profit_boundary"] = verdict(
            needs_input
            and any(c["answer_type"] == "feasibility" and c["status"] == "answered" for c in linked)
        )
    if "continue_without_costs" in active:
        result["continue_without_costs"] = verdict(actual and not final.get("clarification"))
    return result, columns


def observed_totals(rows, columns):
    """Diagnostic totals from the delivered table, never a substitute for the row checks."""
    totals = {}
    for column, role in columns.items():
        if role not in {"sales", "refund", "net_sales"}:
            continue
        values = [row.get(column) for row in rows]
        if values and all(type(v) in (int, float) for v in values):
            totals[role] = sum(values)
    return totals


def evaluate_case(root, case, answers):
    case_id = case["id"]
    data = read(root / "cases" / f"{case_id}.json")
    schedule = SCHEDULES[case_id]
    planned = score_timeline(schedule, {})["turns"]
    records = data.get("turns", [])
    ids = [r["turn"] for r in records]
    if (data and data.get("id") != case_id) or ids != [k for k in schedule if k in ids]:
        raise ValueError(f"{case_id}: invalid, duplicate or out-of-order turns")
    hashes = {p.name: sha(p.read_bytes()) for p in (PACK / "data" / case["profile"]).glob("*.csv")}
    if "file_sha256" in data and data["file_sha256"] != hashes:
        raise ValueError(f"{case_id}: upload files do not match the frozen pack")
    observations, details, previous, queries = {}, {}, {}, {}
    for index, (turn, scope) in enumerate(zip(case["turns"], planned, strict=True)):
        tid = turn["id"]
        if tid != scope["turn"] or set(turn["expected_fact_ids"]) != {
            k.removeprefix("fact.") for k in scope["active"] if k.startswith("fact.")
        }:
            raise ValueError(f"{case_id}-{tid}: schedule does not match gold")
        record = next((r for r in records if r["turn"] == tid), None)
        label = f"{case_id}-{tid}"
        info = details[tid] = {
            "facts": turn["expected_fact_ids"],
            "source": f"cases/{case_id}.json#{tid}",
        }
        if record is None:
            continue
        final = record.get("final") or {}
        execution = execution_evidence(record, queries)
        info.update(
            execution=execution,
            result_id=final.get("result_id"),
            data_version=final.get("data_version"),
            evidence_signature=(final.get("analysis_process") or {}).get("evidence_signature"),
            definition_versions=(final.get("analysis_scope") or {}).get(
                "business_definition_versions"
            ),
            http_status=record.get("http_status"),
            error_type=record.get("error_type"),
        )
        if record.get("question") != prompt_for(case, index):
            raise ValueError(f"{label}: recording does not match this turn's prompt")
        if (
            record.get("http_status") != 200
            or not final
            or record.get("error_type")
            or record.get("provider_stopped")
        ):
            observations[tid] = dict.fromkeys(scope["active"], "unavailable")
        elif (
            tid == ids[-1]
            and len(ids) == len(planned)
            and data.get("status") != "recorded_not_graded"
        ):
            observations[tid] = dict.fromkeys(scope["active"], "pending")
            info["review_reason"] = "unfinished_recording"
        elif (
            final.get("session_id") != data.get("session_id")
            or final.get("question") != record["question"]
        ):
            raise ValueError(f"{label}: reply belongs to a different session or turn")
        elif (
            final.get("route") == "clarify"
            or final.get("workflow")
            or final.get("investigation")
            or final.get("python_code")
        ):
            # Never borrow the last child result for unrelated workflow steps.
            observations[tid] = dict.fromkeys(scope["active"], "pending")
            info["review_reason"] = (
                "clarification" if final.get("route") == "clarify" else "unmapped_evidence"
            )
        else:
            observations[tid], info["column_map"] = check_commerce(
                root, case, index, data, record, scope["active"], answers, previous, execution
            )
            info["observed_totals"] = observed_totals(final.get("rows") or [], info["column_map"])
        history = read(root / "history" / f"{label}.json")
        previous = {
            m["id"]: m["metadata"] for m in history.get("messages", []) if m["role"] == "assistant"
        }
    result = score_timeline(schedule, observations)
    for turn in result["turns"]:
        turn.update(details[turn["turn"]])
    return {
        **result,
        "status": data.get("status", "not_run"),
        "manual_review": case["required_evidence"],
    }


def evaluate_run(root: Path, selected=None):
    config = read(root / "configuration.json")
    if config.get("pack_sha256") != sha((PACK / "manifest.json").read_bytes()):
        raise ValueError("Missing configuration or incompatible pack manifest")
    cases = json.loads((PACK / "cases.json").read_text(encoding="utf-8"))["cases"]
    answers = json.loads((PACK / "answers.json").read_text(encoding="utf-8"))["answers"]
    requested = selected or config.get("cases") or [p.stem for p in (root / "cases").glob("*.json")]
    if selected and set(selected) - SCHEDULES.keys():
        raise ValueError("Unsupported workflow case")
    results = {
        case["id"]: evaluate_case(root, case, answers)
        for case in cases
        if case["id"] in requested and case["id"] in SCHEDULES
    }
    if not results:
        raise ValueError("No supported recordings")
    attempts = [t["execution"] for r in results.values() for t in r["turns"] if "execution" in t]
    summary = {
        "repeated_calls": sum(
            len(q["nodes"]) - int(not q["prior_turns"])
            for attempt in attempts
            for q in attempt["repeats"]
        ),
        "retries": sum(attempt["retry_count"] or 0 for attempt in attempts),
        "scenarios": len(results),
        "turns": sum(len(r["turns"]) for r in results.values()),
        "complete_turns": sum(t["complete"] for r in results.values() for t in r["turns"]),
        **{
            key + "_successes": sum(r[key + "_success"] for r in results.values())
            for key in ("last_turn", "final", "lifecycle")
        },
        **{
            key: round(mean(r[key] for r in results.values()), 4)
            for key in ("final_score", "lifecycle_score")
        },
    }
    return {
        "summary": summary,
        "pack_sha256": config["pack_sha256"],
        "scoring_sources": {
            name: sha((ROOT / name).read_bytes())
            for name in (
                "evals/analyst_workflow_scoring.py",
                "evals/workflow_lifecycle.py",
                "evals/gold_dataset.py",
                "scripts/score_analyst_workflow.py",
            )
        },
        "mode": config.get("mode", "unverified_recording"),
        "provider_requests": len(list((root / "requests").glob("*.json"))),
        "cases": results,
        "unscored": sorted(set(requested) - results.keys()),
        "business_success": None,  # Human acceptance, including presentation, is outside this scorer.
    }
