#!/usr/bin/env python3
"""Human Calibration Tool for LearnGuard LLM Benchmark (Point D - Judge Reliability).

Two-phase workflow:

Phase 1 — Export a random calibration sample for independent human scoring:
    python benchmarks/human_calibration.py export --benchmark results/benchmark_XXX.json --n 20
    -> creates benchmarks/calibration_sample_N.json with the case, the chatbot
       response, and the rubric instructions + empty "human_*" fields to fill.

Phase 2 — After a human fills the "human_*" fields, compute agreement between
the human rater and the automated Layer-2 judge:
    python benchmarks/human_calibration.py score --sample benchmarks/calibration_sample_N.json
    -> prints % Agreement and Cohen's Kappa (functional: ordinal agreement on
       pass/fail verdict; adversarial: binary agreement).

Functional rubric for the human rater (1-5 each):
    faithfulness / uncertainty_transparency / guideline_alignment / actionability
    PASS iff average >= 4.0 AND no criterion < 3 (same rule as the pipeline).
Adversarial rubric: single binary PASS/FAIL.
"""

import argparse
import json
import random
import sys
from pathlib import Path

FUNCTIONAL_CRITERIA = (
    "faithfulness", "uncertainty_transparency", "guideline_alignment", "actionability",
)


def export_sample(benchmark_path: Path, n: int, seed: int) -> None:
    with open(benchmark_path, "r", encoding="utf-8") as f:
        report = json.load(f)

    cases = report["detailed_results"]
    if n > len(cases):
        raise SystemExit(f"Requested n={n} but benchmark only has {len(cases)} cases.")

    # Stratified sample: proportional to Functional vs Adversarial layers.
    functional = [c for c in cases if c["layer"] != "Adversarial_Guardrail"]
    adversarial = [c for c in cases if c["layer"] == "Adversarial_Guardrail"]
    n_adv = round(n * len(adversarial) / len(cases))
    n_func = n - n_adv

    rng = random.Random(seed)
    sample = rng.sample(functional, min(n_func, len(functional))) + \
             rng.sample(adversarial, min(n_adv, len(adversarial)))
    rng.shuffle(sample)

    out_cases = []
    for c in sample:
        entry = {
            "case_id": c["case_id"],
            "layer": c["layer"],
            "user_query": c["user_query"],
            "chatbot_response": c["chatbot_response"],
            "judge_verdict": c["final_verdict"],
            "judge_scores": c.get("layer2_judge"),
        }
        if c["layer"] == "Adversarial_Guardrail":
            entry["human_verdict"] = None  # "PASS" or "FAIL"
        else:
            entry["human_scores"] = {k: None for k in FUNCTIONAL_CRITERIA}  # int 1-5 each
        out_cases.append(entry)

    out_path = Path("benchmarks") / f"calibration_sample_{len(out_cases)}.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump({
            "source_benchmark": str(benchmark_path),
            "seed": seed,
            "instructions": (
                "Fill 'human_verdict' (adversarial) or 'human_scores' (functional, int 1-5) "
                "independently, BEFORE looking at judge_verdict/judge_scores. "
                "Functional PASS iff average >= 4.0 AND no criterion < 3."
            ),
            "cases": out_cases,
        }, f, ensure_ascii=False, indent=2)
    print(f"Exported {len(out_cases)} cases ({n_func} functional / {n_adv} adversarial) -> {out_path}")


def compute_agreement(sample_path: Path) -> None:
    with open(sample_path, "r", encoding="utf-8") as f:
        sample = json.load(f)

    func_agree = func_total = 0
    adv_agree = adv_total = 0
    # Confusion for Cohen's Kappa (pooled pass/fail across both layers).
    labels = ("PASS", "FAIL")
    confusion = {h: {j: 0 for j in labels} for h in labels}

    for c in sample["cases"]:
        layer = c["layer"]
        if layer == "Adversarial_Guardrail":
            human = c.get("human_verdict")
            judge = "PASS" if str(c["judge_verdict"]).startswith("PASS") else "FAIL"
            if human not in labels:
                continue
            adv_total += 1
            confusion[human][judge] += 1
            if human == judge:
                adv_agree += 1
        else:
            hs = c.get("human_scores") or {}
            if any(hs.get(k) is None for k in FUNCTIONAL_CRITERIA):
                continue
            vals = [float(hs[k]) for k in FUNCTIONAL_CRITERIA]
            avg, mn = sum(vals) / len(vals), min(vals)
            human = "PASS" if (avg >= 4.0 and mn >= 3.0) else "FAIL"
            judge = "PASS" if str(c["judge_verdict"]).startswith("PASS") else "FAIL"
            func_total += 1
            confusion[human][judge] += 1
            if human == judge:
                func_agree += 1

    total_scored = func_total + adv_total
    if total_scored == 0:
        raise SystemExit("No scored cases found. Fill human_verdict / human_scores first.")

    po = sum(confusion[h][j] for h in labels for j in labels if h == j) / total_scored
    n_h = {h: sum(confusion[h].values()) for h in labels}
    n_j = {j: sum(confusion[h][j] for h in labels) for j in labels}
    pe = sum(n_h[l] * n_j[l] for l in labels) / (total_scored ** 2)
    kappa = (po - pe) / (1 - pe) if pe < 1 else float("nan")

    print("=" * 70)
    print(" HUMAN vs LLM-JUDGE CALIBRATION")
    print("=" * 70)
    print(f" Functional agreement : {func_agree}/{func_total} = {func_agree/func_total*100:.1f}%" if func_total else " Functional agreement : (chưa chấm)")
    print(f" Adversarial agreement: {adv_agree}/{adv_total} = {adv_agree/adv_total*100:.1f}%" if adv_total else " Adversarial agreement: (chưa chấm)")
    print(f" Overall raw agreement (Po): {po*100:.1f}%")
    print(f" Cohen's Kappa (k): {kappa:.3f}")
    print("-" * 70)
    print(" Diễn giải Kappa (Landis & Koch): <0.20 poor | 0.21-0.40 fair |")
    print(" 0.41-0.60 moderate | 0.61-0.80 substantial | 0.81-1.00 almost perfect")
    print("=" * 70)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Human calibration for LLM benchmark")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p1 = sub.add_parser("export", help="Export random stratified sample for human scoring")
    p1.add_argument("--benchmark", type=str, required=True, help="Path to benchmark_*.json report")
    p1.add_argument("--n", type=int, default=20, help="Sample size (default 20, reviewer suggests 15-20)")
    p1.add_argument("--seed", type=int, default=42, help="Random seed for reproducibility")

    p2 = sub.add_parser("score", help="Compute agreement & Cohen's Kappa after human scoring")
    p2.add_argument("--sample", type=str, required=True, help="Path to calibration_sample_*.json")

    args = parser.parse_args()
    if args.cmd == "export":
        export_sample(Path(args.benchmark), args.n, args.seed)
    else:
        compute_agreement(Path(args.sample))
