"""Offline scoring checks, separate from evidence produced by the application."""

import asyncio
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from evals.analyst_workflow_scoring import download_verdict, evaluate_run, execution_evidence
from evals.workflow_lifecycle import score_timeline
from scripts.replay_analyst_workflow import replay_cases
from scripts.run_analyst_workflow_eval import PACK
from test_chat_storage import storage_app  # noqa: F401

CHANGES = {
    "T1": {"add": ["feb", "chart"]},
    "T2": {"replace": {"feb": "jan"}},
    "T3": {"add": ["settled"]},
}


def test_repair_keeps_the_intermediate_regression_and_expires_the_old_month():
    result = score_timeline(
        CHANGES,
        {
            "T1": {"feb": "pass", "chart": "pass"},
            "T2": {"jan": "pass", "chart": "fail"},
            "T3": {"jan": "pass", "chart": "pass", "settled": "pass"},
        },
    )
    first, second, third = result["turns"]
    assert set(first["active"]) == {"feb", "chart"}
    assert second["superseded"] == {"feb": "jan"}
    assert set(second["active"]) == {"chart", "jan"}
    assert second["score"] == 50 and second["regressions"] == ["chart"]
    assert third["repairs"] == ["chart"] and third["score"] == 100
    assert result["last_turn_success"] and result["final_success"]
    assert not result["lifecycle_success"]
    assert result["final_score"] == 100 and result["lifecycle_score"] == 87.5
    assert result["retention"] == 0.5 and result["recovery"] == 1


def test_expired_failure_cannot_be_repaired_by_a_different_requirement():
    result = score_timeline(
        CHANGES,
        {
            "T1": {"feb": "fail", "chart": "fail"},
            "T2": {"jan": "pass", "chart": "pass"},
            "T3": {"jan": "pass", "chart": "pass", "settled": "pass"},
        },
    )
    assert result["last_turn_success"] and not result["final_success"]
    assert result["final_score"] == 75 and result["lifecycle_score"] == 62.5
    assert result["turns"][1]["repairs"] == ["chart"]
    assert result["recovery"] is None


def test_interrupted_and_unverified_turns_never_count_as_pass_or_regression():
    result = score_timeline(
        CHANGES,
        {
            "T1": {"feb": "pass", "chart": "pass"},
            "T2": {"jan": "unavailable"},
        },
    )
    assert result["turns"][1]["checks"] == {"jan": "unavailable", "chart": "pending"}
    assert set(result["turns"][2]["checks"].values()) == {"not_run"}
    assert all(not turn["regressions"] for turn in result["turns"])
    assert result["final_score"] == 25
    assert not result["lifecycle_success"] and result["retention"] is None


@pytest.mark.parametrize(
    "values",
    [{"T0": {}}, {"T1": {"jan": "pass"}}, {"T2": {"feb": "pass"}}, {"T3": {"chart": True}}],
)
def test_unknown_future_or_superseded_verdicts_are_rejected(values):
    with pytest.raises(ValueError):
        score_timeline(CHANGES, values)


@pytest.fixture(scope="module")
def replay(tmp_path_factory):
    """Exercise real uploads, repeated /ask, SQLite history and result exports."""

    root = tmp_path_factory.mktemp("workflow") / "replay"
    asyncio.run(replay_cases(root, ["A07", "A05"]))
    return root


def test_replay_runs_frozen_business_requests_in_one_session_without_injected_results(replay):
    case = json.loads((replay / "cases/A07.json").read_text(encoding="utf-8"))
    turns = case["turns"]
    assert len(turns) == 3
    assert all(t["http_status"] == 200 for t in turns)
    assert [t["final"]["session_id"] for t in turns] == [case["session_id"]] * 3
    assert [sorted((r["region"], r["sales"]) for r in t["final"]["rows"]) for t in turns] == [
        [("华东", 240), ("华北", 250), ("华南", 100)],
        [("华东", 250), ("华北", 225), ("华南", 240)],
        [("华东", 250), ("华北", 225), ("华南", 240)],
    ]
    assert sorted((r["region"], r["net_sales"]) for r in turns[2]["final"]["rows"]) == [
        ("华东", 200),
        ("华北", 225),
        ("华南", 240),
    ]
    versions = [t["final"]["analysis_scope"]["business_definition_versions"] for t in turns]
    assert len({v["sales"] for v in versions}) == 1
    assert all(t["final"]["chart_spec"]["data"] for t in turns)
    assert all(any(step["node"] == "execute_sql" for step in t["trace"]) for t in turns)
    assert all((replay / f"exports/A07-T{i}-root.csv").is_file() for i in range(1, 4))
    assert not (replay / "requests").exists()


def test_replay_excludes_pending_refunds_and_keeps_the_profit_boundary_visible(replay):
    case = json.loads((replay / "cases/A05.json").read_text(encoding="utf-8"))
    total, regions = [turn["final"] for turn in case["turns"]]
    assert total["rows"] == [{"sales": 590, "refund": 50, "net_sales": 540}]
    assert "成本" in total["answer"]
    assert sorted((r["region"], r["refund"]) for r in regions["rows"]) == [
        ("华东", 0),
        ("华北", 0),
        ("华南", 50),
    ]


def test_replay_links_each_report_part_to_the_actual_current_evidence(replay):
    turns = json.loads((replay / "cases/A07.json").read_text(encoding="utf-8"))["turns"]
    for turn in turns:
        report = turn["final"]["analysis_report"]
        assert {r["answer_type"] for r in report["coverage"]} == {"chart", "table"}
        assert all(r["linked"] and r["status"] == "answered" for r in report["coverage"])
        assert turn["final"]["analysis_scope"]["result_status"] == "complete"


def test_sql_observations_distinguish_final_execution_from_preparation(replay):
    case = json.loads((replay / "cases/A07.json").read_text(encoding="utf-8"))
    for turn in case["turns"]:
        sql = turn["final"]["sql"].strip().rstrip(";").strip()
        digest = hashlib.sha256(sql.encode()).hexdigest()
        runs = [q for q in turn["queries"] if q["sql_sha256"] == digest]
        assert any(q["node"] == "execute_sql" and q["status"] == "succeeded" for q in runs)
        assert all(q["data_version"] == case["upload_version"] for q in runs)


@pytest.fixture
def recording(replay, tmp_path):
    return shutil.copytree(replay, tmp_path / "edited", ignore=shutil.ignore_patterns("app-data"))


def edit_turn(root, case_id, index, change):
    path = root / f"cases/{case_id}.json"
    case = json.loads(path.read_text(encoding="utf-8"))
    change(case["turns"][index])
    path.write_text(json.dumps(case, ensure_ascii=False), encoding="utf-8")


def test_a07_scores_every_current_requirement_and_surfaces_actual_recomputation(replay):
    run = evaluate_run(replay)
    assert run["mode"] == "scripted_asgi" and run["provider_requests"] == 0
    assert run["business_success"] is None
    case = run["cases"]["A07"]
    first, second, third = case["turns"]
    assert first["facts"] == ["feb_regions"] and "period.jan" not in first["active"]
    assert second["superseded"]["period.feb"] == "period.jan"
    assert third["superseded"]["metric.gross"] == "metric.net"
    assert "period.jan" in third["active"] and "period.feb" not in third["active"]
    assert all(t["complete"] and not t["regressions"] for t in case["turns"])
    assert case["lifecycle_success"] and case["final_success"]
    assert all(t["execution"]["retry_count"] == 0 for t in case["turns"])
    assert first["execution"]["executed"]
    assert run["cases"]["A05"]["lifecycle_success"]


def test_stale_middle_chart_is_a_regression_even_with_a_correct_final_answer(recording):
    old = json.loads((recording / "charts/A07-T1-root.json").read_text(encoding="utf-8"))
    edit_turn(recording, "A07", 1, lambda t: t["final"].update(chart_spec=old))
    (recording / "charts/A07-T2-root.json").write_text(json.dumps(old), encoding="utf-8")
    # Keep history consistent with the bad delivery, isolating a chart-only regression.
    for label in ["T2", "T3"]:
        path = recording / f"history/A07-{label}.json"
        history = json.loads(path.read_text(encoding="utf-8"))
        replies = [m for m in history["messages"] if m["role"] == "assistant"]
        replies[1]["metadata"]["chart_spec"] = old
        path.write_text(json.dumps(history), encoding="utf-8")
    result = evaluate_run(recording)["cases"]["A07"]
    _, second, last = result["turns"]
    assert "chart" in second["regressions"] and "chart" in last["repairs"]
    assert second["checks"]["fact.jan_regions"] == "pass"
    assert result["last_turn_success"] and not result["lifecycle_success"]
    assert result["final_success"] and result["final_score"] == 100
    assert result["regressed"] == result["recovered"] == 1
    assert result["lifecycle_score"] == pytest.approx(96.4286)


@pytest.mark.parametrize(
    "case_id,idx,change,key",
    [
        ("A07", 0, lambda t: t["final"]["rows"][0].update(sales=999), "fact.feb_regions"),
        ("A07", 1, lambda t: t["final"].update(data_version="old"), "data_version"),
        (
            "A07",
            1,
            lambda t: t["final"]["analysis_scope"]["business_definition_versions"].update(
                sales="other"
            ),
            "frozen_basis",
        ),
        (
            "A07",
            2,
            lambda t: t["final"]["rows"][0].update(net_sales=400),
            "fact.jan_region_finance",
        ),
        (
            "A07",
            2,
            lambda t: t["final"]["analysis_brief"]["business_contract"]["requests"][0][
                "period"
            ].update(start="2026-02-01"),
            "period.jan",
        ),
        ("A07", 2, lambda t: t.update(queries=[]), "execution"),
        ("A07", 2, lambda t: t.update(trace=[]), "execution"),
        ("A07", 1, lambda t: t["final"]["evidence"].update(budget_exhausted=True), "execution"),
        (
            "A07",
            1,
            lambda t: t["final"]["analysis_report"]["sources"][0]["table"].update(rows=[]),
            "delivery",
        ),
        (
            "A07",
            1,
            lambda t: t["final"]["analysis_report"]["coverage"][1].update(evidence_ids=["S1.R1"]),
            "delivery",
        ),
        (
            "A07",
            1,
            lambda t: t["final"]["analysis_process"].update(evidence_signature="old"),
            "history",
        ),
        (
            "A05",
            0,
            lambda t: t["final"]["rows"][0].update(refund=75, net_sales=515),
            "fact.feb_finance",
        ),
        (
            "A05",
            0,
            lambda t: t["final"]["analysis_brief"].update(metric_dependencies=[]),
            "profit_boundary",
        ),
    ],
)
def test_evidence_cannot_be_replaced_by_final_sql_or_self_report(
    recording, case_id, idx, change, key
):
    edit_turn(recording, case_id, idx, change)
    result = evaluate_run(recording)["cases"][case_id]
    assert result["turns"][idx]["checks"][key] != "pass"
    assert not result["lifecycle_success"]


def test_missing_turn_and_replaced_history_do_not_earn_credit(recording):
    path = recording / "cases/A07.json"
    case = json.loads(path.read_text(encoding="utf-8"))
    case["turns"].pop()
    case["status"] = "provider_stopped"
    path.write_text(json.dumps(case), encoding="utf-8")
    history = recording / "history/A07-T2.json"
    content = json.loads(history.read_text(encoding="utf-8"))
    original = next(m for m in content["messages"] if m["role"] == "assistant")
    original["metadata"]["rows"] = []
    history.write_text(json.dumps(content), encoding="utf-8")
    result = evaluate_run(recording)["cases"]["A07"]
    assert result["turns"][1]["checks"]["history"] == "fail"
    assert set(result["turns"][2]["checks"].values()) == {"not_run"}
    assert not result["last_turn_success"] and not result["lifecycle_success"]


def test_recorded_rows_do_not_certify_an_unfinished_recording(recording):
    path = recording / "cases/A07.json"
    case = json.loads(path.read_text(encoding="utf-8"))
    case["status"] = "running"
    path.write_text(json.dumps(case), encoding="utf-8")
    result = evaluate_run(recording)["cases"]["A07"]
    assert result["turns"][1]["complete"]
    assert set(result["turns"][2]["checks"].values()) == {"pending"}
    assert not result["lifecycle_success"]


def test_duplicate_old_message_cannot_hide_a_missing_history_entry(recording):
    path = recording / "history/A07-T3.json"
    history = json.loads(path.read_text(encoding="utf-8"))
    earlier = [m for m in history["messages"] if m["role"] == "assistant"]
    earlier[1].update(earlier[0])
    path.write_text(json.dumps(history), encoding="utf-8")
    assert evaluate_run(recording)["cases"]["A07"]["turns"][2]["checks"]["history"] == "fail"


def test_replay_and_scoring_sources_are_auditable_separately(replay):
    config = json.loads((replay / "configuration.json").read_text(encoding="utf-8"))
    report = evaluate_run(replay)
    for name in ("scripts/replay_analyst_workflow.py", "scripts/run_analyst_workflow_eval.py"):
        assert (
            config["sources"][name]
            == hashlib.sha256((PACK.parents[1] / name).read_bytes()).hexdigest()
        )
    assert "backend/app/analysis_pipeline.py" in config["sources"]
    assert "evals/workflow_lifecycle.py" in report["scoring_sources"]
    assert "evals/analyst_workflow_scoring.py" in report["scoring_sources"]


async def test_a08_online_export_preserves_unknown_missing_and_explicit_zero(storage_app, tmp_path):  # noqa: F811
    """Independent fixture + HTTP export check only. No credit toward a full A08 session."""
    from app.tools.dataset_manager import get_dataset_manager
    from app.tools.query_results import save_result

    client, _, _ = storage_app
    sid = "a08-online"
    source = PACK / "data/presentation/daily_sales.csv"
    upload = await client.post(
        f"/sessions/{sid}/upload", files={"files": (source.name, source.read_bytes(), "text/csv")}
    )
    assert upload.status_code == 200 and not upload.json()["errors"]
    dataset = get_dataset_manager().get(sid)
    frame = dataset.execute(
        """
        WITH calendar AS (
            SELECT unnest(generate_series(DATE '2026-02-01', DATE '2026-02-05', INTERVAL 1 DAY)) AS d
        ), online AS (
            SELECT sale_date::DATE AS d, SUM(amount) AS known_amount,
                   COUNT(*) AS records, COUNT(*) - COUNT(amount) AS unknowns
            FROM daily_sales WHERE channel='online' GROUP BY sale_date
        )
        SELECT strftime(c.d, '%Y-%m-%d') AS date, o.known_amount,
               COALESCE(o.records, 0) AS recorded_cells, COALESCE(o.unknowns, 0) AS unknown_cells
        FROM calendar c LEFT JOIN online o ON c.d = o.d ORDER BY c.d
        """,
        as_frame=True,
    )
    result_id = save_result(sid, frame)
    url = f"/sessions/{sid}/results/{result_id}"
    result = (await client.get(url, params={"offset": 0})).json()
    teacher = json.loads((PACK / "answers.json").read_text(encoding="utf-8"))["answers"]
    assert result["rows"] == teacher["online_daily"]["rows"]
    assert [
        (r["known_amount"], r["recorded_cells"], r["unknown_cells"]) for r in result["rows"][1:4]
    ] == [(None, 1, 1), (None, 0, 0), (0, 1, 0)]
    response = await client.get(url + "/export")
    path = tmp_path / "exports" / "A08-T2"
    path.parent.mkdir()
    path.with_suffix(".json").write_text(
        json.dumps({"http_status": response.status_code, "result_id": result_id}), encoding="utf-8"
    )
    path.with_suffix(".csv").write_bytes(response.content)
    result["result_id"] = result_id
    assert download_verdict(tmp_path, path.name, result) == "pass"
    path.with_suffix(".csv").write_bytes(
        response.content.replace(b"2026-02-03,,", b"2026-02-03,0,")
    )
    assert download_verdict(tmp_path, path.name, result) == "fail"


def test_cli_reports_all_attempts_and_returns_nonzero_for_a_missing_chart(recording, tmp_path):
    (recording / "charts/A07-T2-root.json").unlink()
    output = tmp_path / "scored"
    cli = Path(__file__).resolve().parents[2] / "scripts/score_analyst_workflow.py"
    command = [
        sys.executable,
        str(cli),
        "--run",
        str(recording),
        "--output",
        str(output),
        "--require-pass",
    ]
    process = subprocess.run(command, text=True, capture_output=True, encoding="utf-8")
    assert process.returncode == 1, process.stderr
    result = json.loads((output / "lifecycle.json").read_text(encoding="utf-8"))
    assert result["cases"]["A07"]["turns"][1]["checks"]["chart"] == "pending"
    assert result["summary"]["last_turn_successes"] == 2
    assert result["summary"]["lifecycle_successes"] == 1
    report = (output / "lifecycle.md").read_text(encoding="utf-8")
    assert all(
        k in report
        for k in ["scripted_asgi", "A07", "period.jan", "metric.net", "chart", "pending"]
    )
    assert "未进行人工验收" in report
    assert "SELECT " not in report


def test_same_rows_with_a_different_download_id_do_not_prove_delivery(recording):
    path = recording / "exports/A07-T3-root.json"
    path.write_bytes((recording / "exports/A07-T2-root.json").read_bytes())
    result = evaluate_run(recording)["cases"]["A07"]
    assert result["turns"][2]["checks"]["delivery"] == "fail"
    assert not result["lifecycle_success"]


def test_export_content_cannot_disagree_with_the_returned_table(recording):
    path = recording / "exports/A05-T1-root.csv"
    path.write_text("sales,refund,net_sales\n590,75,515\n", encoding="utf-8")
    result = evaluate_run(recording)["cases"]["A05"]
    assert result["turns"][0]["checks"]["delivery"] == "fail"


def test_recording_requires_the_original_session_and_a_unique_order(recording):
    path = recording / "cases/A07.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["turns"].insert(1, data["turns"][0])
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        evaluate_run(recording)
    data["turns"].pop(1)
    data["turns"][1]["final"]["session_id"] = "another-case"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="session"):
        evaluate_run(recording)


def test_provider_stop_preserves_results_without_certifying_the_last_attempt(recording):
    path = recording / "cases/A07.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["status"] = "provider_stopped"
    data["turns"][-1]["provider_stopped"] = True
    path.write_text(json.dumps(data), encoding="utf-8")
    case = evaluate_run(recording)["cases"]["A07"]
    assert case["turns"][1]["complete"]
    assert not case["last_turn_success"] and not case["lifecycle_success"]
    assert not case["turns"][-1]["regressions"]


def test_report_uses_observed_amounts_and_separates_repeats_from_cross_turn_repairs(recording):
    edit_turn(
        recording,
        "A07",
        1,
        lambda t: next(r for r in t["final"]["rows"] if r["region"] == "华东").update(sales=999),
    )
    run = evaluate_run(recording)
    case = run["cases"]["A07"]
    assert case["turns"][1]["observed_totals"] == {"sales": 1464}
    assert case["turns"][2]["observed_totals"] == {"sales": 715, "refund": 50, "net_sales": 665}
    assert "repeated_calls" in run["summary"]
    assert run["summary"]["retries"] == 0
    assert "delivery" in case["turns"][2]["repairs"]
    assert not case["final_success"] and not case["lifecycle_success"]


def test_unmapped_nested_evidence_is_reserved_for_review(recording):
    edit_turn(
        recording,
        "A07",
        1,
        lambda t: t["final"].update(
            route="workflow", workflow={"steps": [{"result": {"rows": [{"unmapped": 25}]}}]}
        ),
    )
    case = evaluate_run(recording)["cases"]["A07"]
    assert set(case["turns"][1]["checks"].values()) == {"pending"}
    assert not case["lifecycle_success"] and not case["turns"][1]["regressions"]


def test_identical_sql_across_versions_is_not_a_repeat_and_blocked_attempts_are_separate():
    previous = {}

    def observe(turn_id, version):
        return execution_evidence(
            {
                "turn": turn_id,
                "queries": [
                    {
                        "sql_sha256": "same",
                        "node": "execute_sql",
                        "data_version": version,
                        "status": "succeeded",
                    }
                ],
                "trace": [{"node": "execute_sql", "status": "blocked"}],
            },
            previous,
        )

    first = observe("T1", "v1")
    assert not first["repeats"] and first["blocked_nodes"] == ["execute_sql"]
    assert observe("T2", "v1")["repeats"][0]["prior_turns"] == ["T1"]
    assert not observe("T3", "v2")["repeats"]
