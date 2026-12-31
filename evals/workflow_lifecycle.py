"""Score frozen disclosure schedules, independently of any model's own checklist."""

from collections import defaultdict
from statistics import mean

VERDICTS = {"pass", "fail", "pending", "unavailable", "not_run"}


def score_timeline(changes: dict, observations: dict) -> dict:
    """Fold turn deltas in script order. A replacement always gets a fresh identity."""
    if not changes or observations.keys() - changes.keys():
        raise ValueError("Empty schedule or unexpected turn")
    active = {}
    histories = defaultdict(list)
    last_observed = {}
    turns = []
    eligible, regressed = set(), set()
    for turn_id, change in changes.items():
        replaced = change.get("replace", {})
        introduced = [*change.get("add", []), *replaced.values()]
        if replaced.keys() - active.keys() or any(key in histories for key in introduced):
            raise ValueError(f"{turn_id}: inactive replacement or reused requirement")
        for old in replaced:
            del active[old]
        if len(set(introduced)) != len(introduced) or not (active or introduced):
            raise ValueError(f"{turn_id}: duplicate or empty scope")
        active.update(dict.fromkeys(introduced))
        supplied = observations.get(turn_id, {})
        if supplied.keys() - active.keys() or any(v not in VERDICTS for v in supplied.values()):
            raise ValueError(f"{turn_id}: unexpected requirement or verdict")
        missing = "pending" if turn_id in observations else "not_run"
        checks = {key: supplied.get(key, missing) for key in active}
        regressions, repairs = [], []
        for key, verdict in checks.items():
            histories[key].append((turn_id, verdict))
            if verdict not in {"pass", "fail"}:
                continue  # Environment failures are not semantic regressions or repairs.
            if last_observed.get(key) == "pass":
                eligible.add(key)
                if verdict == "fail":
                    regressions.append(key)
                    regressed.add(key)
            elif last_observed.get(key) == "fail" and verdict == "pass":
                repairs.append(key)
            last_observed[key] = verdict
        passed = sum(v == "pass" for v in checks.values())
        turns.append(
            {
                "turn": turn_id,
                "active": list(active),
                "introduced": introduced,
                "superseded": dict(replaced),
                "checks": checks,
                "regressions": regressions,
                "repairs": repairs,
                "score": round(100 * passed / len(active), 4),
                "complete": passed == len(active),
            }
        )

    # Equal weight per requirement. Keep the last applicable check even after expiry.
    requirements = {}
    for key, history in histories.items():
        last_turn, verdict = history[-1]
        prior_misses = sum(v != "pass" for _, v in history[:-1])
        final = 100 if verdict == "pass" else 0
        requirements[key] = {
            "last_turn": last_turn,
            "verdict": verdict,
            "prior_misses": prior_misses,
            "final": final,
            "lifecycle": final / (1 + prior_misses),
        }
    recovered = {key for key in regressed if requirements[key]["verdict"] == "pass"}
    return {
        "turns": turns,
        "requirements": requirements,
        "final_score": round(mean(r["final"] for r in requirements.values()), 4),
        "lifecycle_score": round(mean(r["lifecycle"] for r in requirements.values()), 4),
        "last_turn_success": turns[-1]["complete"],
        "final_success": all(r["verdict"] == "pass" for r in requirements.values()),
        "lifecycle_success": all(t["complete"] for t in turns),
        "eligible": len(eligible),
        "regressed": len(regressed),
        "recovered": len(recovered),
        "retention": 1 - len(regressed) / len(eligible) if eligible else None,
        "recovery": len(recovered) / len(regressed) if regressed else None,
    }
