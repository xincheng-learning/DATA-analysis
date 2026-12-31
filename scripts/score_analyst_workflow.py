"""Replay controlled /ask sessions or score recorded workflow artifacts without a provider."""

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from evals.analyst_workflow_scoring import SCHEDULES, evaluate_run  # noqa: E402
from scripts.build_analyst_workflow_gold import check  # noqa: E402


def markdown(report):
    labels = {"sales": "商品销售", "refund": "已结退款", "net_sales": "退款后金额"}
    summary = report["summary"]
    count = summary["scenarios"]
    lines = [
        "# 分析师工作流逐轮核验",
        "",
        f"来源 {report['mode']}，提供商请求记录 {report['provider_requests']} 条。本次评分未调用模型。",
        "未进行人工验收。下列成绩仅覆盖可自动核验的要求，不能认证图表可读性、文字结论或完整业务成功。",
        "",
        f"逐轮全部达标 {summary['complete_turns']}/{summary['turns']}，"
        f"末轮达标 {summary['last_turn_successes']}/{count}，"
        f"各要求最后适用时达标 {summary['final_successes']}/{count}，"
        f"全程达标 {summary['lifecycle_successes']}/{count}。",
        f"最终得分 {summary['final_score']}/100，生命周期得分 {summary['lifecycle_score']}/100。",
        f"已记录同版本重复查询 {summary['repeated_calls']} 次，应用重试 {summary['retries']} 次。",
    ]
    if report["mode"] == "scripted_asgi":
        lines.insert(3, "受控回放采用脚本化模型决策，实际执行上传、/ask、查询、历史读取和导出。")
    if report["unscored"]:
        lines.append("未评分的任务 " + "、".join(report["unscored"]))
    for name, case in report["cases"].items():
        lines.extend(
            [
                "",
                f"## {name} · {case['status']}",
                "",
                f"最终 {case['final_score']}，生命周期 {case['lifecycle_score']}。"
                f"可观察保持情况的要求 {case['eligible']} 项，曾回归 {case['regressed']} 项，"
                f"最后恢复 {case['recovered']} 项。",
                "",
                "| 轮次 | 分数 | 当前事实 | 被替换 → 新要求 | 未通过或未确认 | 回归 | 修复 |",
                "| --- | ---: | --- | --- | --- | --- | --- |",
            ]
        )
        for turn in case["turns"]:
            changes = [f"{k} → {v}" for k, v in turn["superseded"].items()]
            misses = [f"{k} ({v})" for k, v in turn["checks"].items() if v != "pass"]
            cells = [turn["facts"], changes, misses, turn["regressions"], turn["repairs"]]
            lines.append(
                f"| {turn['turn']} | {turn['score']} | "
                + " | ".join("、".join(cell) or "—" for cell in cells)
                + " |"
            )
        lines.append("")
        for turn in case["turns"]:
            execution = turn.get("execution", {})
            lines.append(f"- {turn['turn']} 有效要求 " + "、".join(turn["active"]))
            if turn.get("observed_totals"):
                amounts = [f"{labels[k]} {v:g} 元" for k, v in turn["observed_totals"].items()]
                lines.append("  - 实际返回表合计为" + "、".join(amounts) + "。")
            if execution:
                lines.append(
                    f"  - 查询成功调用 {execution['succeeded_calls']} 次，应用重试 {execution['retry_count']} 次。"
                    f"数据版本 {(turn.get('data_version') or '未知')[:12]}，"
                    f"结果 {(turn.get('result_id') or '缺失')[:12]}。"
                )
                for repeat in execution["repeats"]:
                    prior = (
                        "，之前出现于 " + "、".join(repeat["prior_turns"])
                        if repeat["prior_turns"]
                        else ""
                    )
                    lines.append(
                        f"  - 重复查询 {repeat['sql_sha256'][:12]}，"
                        + " → ".join(repeat["nodes"])
                        + prior
                        + "。"
                    )
        lines.extend(["", "待人工复核", "", *["- " + item for item in case["manual_review"]]])
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--replay", metavar="NAME", help="New offline run in evals/runs/analyst-workflow-v1"
    )
    source.add_argument(
        "--run", type=Path, help="Existing directory with configuration.json and cases/"
    )
    parser.add_argument("--cases", choices=sorted(SCHEDULES), nargs="+")
    parser.add_argument(
        "--output", type=Path, help="New report directory. Existing files are never overwritten."
    )
    parser.add_argument(
        "--require-pass", action="store_true", help="Exit 1 for incomplete automatic checks"
    )
    args = parser.parse_args()
    if args.output and args.output.exists():
        parser.error("Use a new output directory.")
    if not __debug__:
        parser.error("Run without -O so the frozen pack checks are active.")
    try:
        check()
        root = args.run
        if args.replay is not None:
            from scripts.replay_analyst_workflow import REPLAY_CASES, replay_cases

            if not re.fullmatch(r"[a-z0-9-]{1,25}", args.replay):
                parser.error("Use a short lowercase run name.")
            root = ROOT / "evals/runs/analyst-workflow-v1" / args.replay
            asyncio.run(replay_cases(root, args.cases or REPLAY_CASES))
            args.output = args.output or root / "report"
        report = evaluate_run(root, args.cases)
        text = markdown(report)
        if args.output:
            args.output.mkdir(parents=True, exist_ok=False)
            (args.output / "lifecycle.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                encoding="utf-8",
            )
            (args.output / "lifecycle.md").write_text(text, encoding="utf-8")
        print(text)
        if args.require_pass and (
            report["unscored"]
            or not all(case["lifecycle_success"] for case in report["cases"].values())
        ):
            return 1
        return 0
    except (OSError, ValueError, AssertionError, KeyError, TypeError) as error:
        parser.error(f"Cannot verify workflow artifacts: {error}")


if __name__ == "__main__":
    sys.exit(main())
