"""Aggregate a capability-audit run into results/<run_id>/SUMMARY.md.

Usage:
  python3 report.py                  # latest run_id under results/
  python3 report.py --run-id 20260823T120000Z
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parent
RESULTS_DIR = EVAL_DIR / "results"

TIER_NAMES = {1: "Basis", 2: "Moderat", 3: "Komplex", 4: "Adversarial"}


def _latest_run_id() -> str:
    runs = sorted(
        p.name for p in RESULTS_DIR.iterdir()
        if p.is_dir() and any(p.glob("*.json"))
    )
    if not runs:
        raise SystemExit(f"No runs found under {RESULTS_DIR}")
    return runs[-1]


def _score_bucket(score: float) -> str:
    if score >= 0.9:
        return "PASS"
    if score >= 0.5:
        return "PARTIAL"
    return "FAIL"


def build_summary(run_id: str) -> str:
    run_dir = RESULTS_DIR / run_id
    records = []
    for f in sorted(run_dir.glob("*.json")):
        records.append(json.loads(f.read_text(encoding="utf-8")))
    records.sort(key=lambda r: (r["tier"], r["task_id"]))

    lines = [f"# Capability Audit — {run_id}", ""]

    by_tier: dict[int, list] = {}
    for r in records:
        by_tier.setdefault(r["tier"], []).append(r)

    total = len(records)
    passed = sum(1 for r in records if _score_bucket(r["score"]) == "PASS")
    partial = sum(1 for r in records if _score_bucket(r["score"]) == "PARTIAL")
    failed = sum(1 for r in records if _score_bucket(r["score"]) == "FAIL")
    lines += [
        f"**{total} Tasks** — {passed} PASS / {partial} PARTIAL / {failed} FAIL",
        "",
    ]

    for tier in sorted(by_tier):
        tier_recs = by_tier[tier]
        lines.append(f"## Tier {tier} — {TIER_NAMES.get(tier, '?')}")
        lines.append("")
        lines.append("| Task | Capability | Score | Verdict | Turns | Wall (s) | Fehler |")
        lines.append("|---|---|---|---|---|---|---|")
        for r in tier_recs:
            verdict = _score_bucket(r["score"])
            err = (r.get("error") or r.get("grader_error") or "").replace("|", "/")[:60]
            lines.append(
                f"| {r['task_id']} | {r['capability']} | {r['score']:.2f} | "
                f"{verdict} | {r.get('api_turns','?')} | {r.get('wall_s','?')} | {err} |"
            )
        lines.append("")

    lines.append("## Details (finale Antworten)")
    lines.append("")
    for r in records:
        lines.append(f"### {r['task_id']} ({_score_bucket(r['score'])}, score={r['score']:.2f})")
        lines.append(f"**Prompt:** {r.get('prompt','')}")
        lines.append("")
        resp = (r.get("final_response") or "").strip()
        lines.append("```")
        lines.append(resp[:2000] if resp else "(leer)")
        lines.append("```")
        lines.append("")

    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-id", default="")
    args = ap.parse_args()
    run_id = args.run_id or _latest_run_id()
    summary = build_summary(run_id)
    out_path = RESULTS_DIR / run_id / "SUMMARY.md"
    out_path.write_text(summary, encoding="utf-8")
    print(f"wrote {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
