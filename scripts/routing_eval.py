#!/usr/bin/env python3
"""One-command routing eval for the `auto` alias.

Runs every case in data/routing_eval.jsonl through the gateway's difficulty
classifier (classification only - no upstream call) and prints a JSON report
with accuracy and per-case expected vs actual plus the routing reason.
The `expected_tier` label is used only for scoring, never by the router.

Also reports the best possible *length-only* baseline (the best word-count
threshold chosen with hindsight) to show the router beats length heuristics.

    python scripts/routing_eval.py            # JSON report
    python scripts/routing_eval.py --table    # human-readable table
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gateway import router  # noqa: E402
from gateway.config import GatewayConfig, Settings  # noqa: E402


def load_cases(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def best_length_baseline(cases):
    best = (0, 0)
    for threshold in range(0, 120):
        correct = sum(("smart" if len(c["prompt"].split()) >= threshold else "fast") == c["expected_tier"]
                      for c in cases)
        best = max(best, (correct, threshold))
    return {"threshold_words": best[1], "correct": best[0], "accuracy": round(best[0] / len(cases), 4)}


def run(cases_path):
    cfg = GatewayConfig.load(Settings.from_env())
    tiers = next(iter(cfg.auto_aliases.values())).tiers  # {"simple": "fast", "complex": "smart"}
    cases, correct = [], 0
    for case in load_cases(cases_path):
        decision = router.classify(case["prompt"])
        actual = tiers[decision.difficulty]
        ok = actual == case["expected_tier"]
        correct += ok
        cases.append({"id": case["id"], "expected": case["expected_tier"], "actual": actual, "correct": ok,
                      "score": decision.score, "reason": decision.reason, "note": case["note"]})
    total = len(cases)
    return {
        "method": "engineered task-type signals (router.py); length is not a feature",
        "total": total, "correct": correct, "accuracy": round(correct / total, 4) if total else 0.0,
        "misses": [c["id"] for c in cases if not c["correct"]],
        "length_only_baseline_best_case": best_length_baseline(load_cases(cases_path)),
        "cases": cases,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--cases", default=str(ROOT / "data" / "routing_eval.jsonl"))
    parser.add_argument("--table", action="store_true", help="print a table instead of JSON")
    args = parser.parse_args()
    report = run(args.cases)
    if not args.table:
        print(json.dumps(report, indent=2))
        return
    print(f"{'id':10} {'expected':8} {'actual':8} {'ok':4} reason")
    for c in report["cases"]:
        print(f"{c['id']:10} {c['expected']:8} {c['actual']:8} {'yes' if c['correct'] else 'NO':4} {c['reason']}")
    b = report["length_only_baseline_best_case"]
    print(f"\naccuracy: {report['correct']}/{report['total']} = {report['accuracy']:.0%}"
          f"   (best length-only baseline: {b['correct']}/{report['total']} = {b['accuracy']:.0%}"
          f" at >= {b['threshold_words']} words)")


if __name__ == "__main__":
    main()
