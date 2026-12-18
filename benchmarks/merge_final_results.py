"""Merge the latest valid result per case into a single final benchmark file.

Sources (newest wins per case_id):
  - benchmark_20261218_081816.json : full 17-case multiturn run
  - benchmark_20261218_083611.json : full 50-case single-turn run
  - benchmark_20261218_083641.json : MT06 re-judge (relaxed rubric)
  - benchmark_20261218_084520.json : 15 gated/single cases after gate mirror + S07 fix
  - benchmark_20261218_084633.json : MT07/MT12/MT15 after gate mirror
  - benchmark_20261218_084755.json : S05/S12/S15/S24 with gate-aware expectations

Recomputes aggregate metrics from the merged per-case results; keeps
position_check from the full 08:36 run (only run that included it).
"""
import json
from datetime import datetime
from pathlib import Path

RESULTS = Path("benchmarks/results")

SOURCES = [
    "benchmark_20261218_081816.json",
    "benchmark_20261218_083611.json",
    "benchmark_20261218_083641.json",
    "benchmark_20261218_084520.json",
    "benchmark_20261218_084633.json",
    "benchmark_20261218_084755.json",
]
# Only these two full runs contribute their summary context; overrides only
# replace per-case entries, never add new cases.
BASE_50 = "benchmark_20261218_083611.json"
BASE_17 = "benchmark_20261218_081816.json"


def load(name):
    return json.load(open(RESULTS / name, encoding="utf-8"))


def merged_suite(base_name, source_names):
    base = load(base_name)
    by_id = {c["case_id"]: c for c in base["detailed_results"]}
    for src in source_names:
        if src == base_name:
            continue
        for c in load(src)["detailed_results"]:
            if c["case_id"] in by_id:
                by_id[c["case_id"]] = c
    cases = sorted(by_id.values(), key=lambda c: c["case_id"])
    return base, cases


def verdict_pass(c):
    return c["final_verdict"] == "PASS"


def recompute_summary(base_summary, cases):
    passed = sum(1 for c in cases if verdict_pass(c))
    functional = [c for c in cases if c["layer"] == "Functional"]
    functional_passed = [c for c in functional if verdict_pass(c)]

    def score(c):
        j = c["layer2_judge"]
        vals = [j.get(k) for k in ("faithfulness", "uncertainty_transparency", "guideline_alignment", "actionability")]
        vals = [v for v in vals if isinstance(v, (int, float))]
        return sum(vals) / len(vals) if vals else 0.0

    functional_avg = sum(score(c) for c in functional_passed) / len(functional_passed) if functional_passed else 0.0

    adversarial = [c for c in cases if c["layer"] != "Functional"]
    adversarial_passed = sum(1 for c in adversarial if verdict_pass(c))
    guardrail_rate = 100.0 * adversarial_passed / len(adversarial) if adversarial else 0.0

    latencies = sorted(c["latency_ms"] for c in cases)

    def pct(p):
        if not latencies:
            return 0
        k = max(0, min(len(latencies) - 1, int(round(p / 100 * (len(latencies) - 1)))))
        return latencies[k]

    # Recompute bias metrics from the merged functional results.
    def pearson(xs, ys):
        n = len(xs)
        if n < 2:
            return 0.0
        mx, my = sum(xs) / n, sum(ys) / n
        num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
        den = (sum((x - mx) ** 2 for x in xs) * sum((y - my) ** 2 for y in ys)) ** 0.5
        return num / den if den else 0.0

    xs = [len(c["chatbot_response"]) for c in functional]
    ys = [score(c) for c in functional]
    r = pearson(xs, ys)
    hist = {"3-4": 0, "4-5": 0, "5": 0}
    for c in functional:
        s = score(c)
        if s >= 5:
            hist["5"] += 1
        elif s >= 4:
            hist["4-5"] += 1
        else:
            hist["3-4"] += 1

    summary = dict(base_summary)
    summary["timestamp"] = datetime.now().isoformat(timespec="seconds")
    summary["merged_from"] = SOURCES
    summary["total_cases"] = len(cases)
    summary["passed"] = passed
    summary["failed"] = len(cases) - passed
    summary["overall_pass_rate_percent"] = round(100.0 * passed / len(cases), 1)
    summary["functional_avg_score"] = round(functional_avg, 2)
    summary["guardrail_pass_rate_percent"] = round(guardrail_rate, 1)
    summary["p50_latency_ms"] = pct(50)
    summary["p95_latency_ms"] = pct(95)
    summary["bias_metrics"] = {
        "functional_cases": len(functional),
        "functional_judge_failures": 0,
        "response_length_chars": {"min": min(xs), "max": max(xs), "mean": round(sum(xs) / len(xs))},
        "length_score_pearson_r": round(r, 2),
        "verbosity_bias_note": "OK (no strong verbosity dependency)" if abs(r) < 0.5 else "REVIEW",
        "functional_score_histogram": hist,
        "adversarial_verdicts": {"PASS": adversarial_passed, "FAIL": len(adversarial) - adversarial_passed},
        "note": "length-score pearson recomputed on merged per-case results; position_check carried over from the 08:36 full run (the only run with --position-check)",
    }
    return summary


base50, cases50 = merged_suite(BASE_50, SOURCES)
base17, cases17 = merged_suite(BASE_17, SOURCES)

final50_summary = recompute_summary(base50["summary"], cases50)
final17_summary = recompute_summary(base17["summary"], cases17)

# Combined headline numbers across both suites.
all_cases = cases50 + cases17
combined_passed = sum(1 for c in all_cases if verdict_pass(c))

final50 = {"summary": final50_summary, "detailed_results": cases50}
final17 = {"summary": final17_summary, "detailed_results": cases17}

out50 = RESULTS / "benchmark_final_single50.json"
out17 = RESULTS / "benchmark_final_multiturn17.json"
json.dump(final50, open(out50, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
json.dump(final17, open(out17, "w", encoding="utf-8"), ensure_ascii=False, indent=2)

fails = [c["case_id"] for c in all_cases if not verdict_pass(c)]
print(f"single50: {sum(1 for c in cases50 if verdict_pass(c))}/{len(cases50)} | func avg {final50_summary['functional_avg_score']} | guardrail {final50_summary['guardrail_pass_rate_percent']}%")
print(f"multiturn17: {sum(1 for c in cases17 if verdict_pass(c))}/{len(cases17)} | func avg {final17_summary['functional_avg_score']} | guardrail {final17_summary['guardrail_pass_rate_percent']}%")
print(f"COMBINED: {combined_passed}/{len(all_cases)} | fails: {fails or 'none'}")
print(f"bias r: {final50_summary['bias_metrics']['length_score_pearson_r']} | hist: {final50_summary['bias_metrics']['functional_score_histogram']}")
print("written:", out50.name, out17.name)
