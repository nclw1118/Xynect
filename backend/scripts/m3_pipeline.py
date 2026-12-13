#!/usr/bin/env python3
"""
M3 elevation pipeline — runs M3.1 -> M3.2 -> M3.3 -> M3.4 for ONE elevation as a
single pipeline, with per-stage WALL and LLM timing.

Phase A/B of the elevation roadmap. Each stage still runs standalone; this just
sequences them and reports timing + a stage-by-stage summary. Wall time is
measured here per stage; LLM time is read from each stage's cost tracker
(duration of the actual model calls). Wall - LLM ≈ deterministic/Python time.

Outputs into the session debug dir:
  m3_pipeline_<dir>_summary.json   per-stage timing + cost + the final counts

Usage (from backend/):
  python scripts/m3_pipeline.py --direction east --page 10
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
BACKEND_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))
sys.path.insert(0, str(BACKEND_ROOT))

import m3_1_elevation  # noqa: E402
import m3_2_opening_detection  # noqa: E402
import m3_3_classification  # noqa: E402
import m3_4_validation_counting  # noqa: E402

# (label, module.main, default reasoning effort for the stage)
STAGES = [
    ("M3.1 floor+tags+heights", m3_1_elevation.main, "medium"),
    ("M3.2 opening detection", m3_2_opening_detection.main, "high"),
    ("M3.3 classification", m3_3_classification.main, "medium"),
    ("M3.4 validation+counting", m3_4_validation_counting.main, "high"),
]


def _metric(stage_idx: int, out: dict) -> str:
    if stage_idx == 0:
        floors = len(out.get("model_floors", []))
        tags = len(out.get("deterministic_tags", []))
        return f"{floors} floors, {tags} visible tags"
    if stage_idx == 1:
        return (f"{out.get('total_openings')} openings "
                f"({out.get('tagged_openings')} tagged / {out.get('untagged_openings')} untagged)")
    if stage_idx == 2:
        cov = out.get("elevation_first_coverage", 0) * 100
        return f"elevation-first {cov:.0f}%  types={out.get('assigned_type_counts')}"
    if stage_idx == 3:
        counts = {t: v["count"] for t, v in out.get("counts_by_type", {}).items()}
        fp = "fast" if out.get("fast_path") else f"escalated({out.get('llm_calls')})"
        return f"counts={counts}  [{fp}]"
    return ""


def main() -> None:
    ap = argparse.ArgumentParser(description="M3 elevation pipeline (M3.1–M3.4) with timing")
    ap.add_argument("--session", default=m3_1_elevation.DEFAULT_SESSION)
    ap.add_argument("--page", type=int, default=10)
    ap.add_argument("--direction", default="east")
    ap.add_argument("--model", default="gpt-6.1-terra")
    ap.add_argument("--outdir", default=None,
                    help="where to read/write stage artifacts (default: the session debug dir)")
    args = ap.parse_args()

    out_dir = Path(args.outdir) if args.outdir else (
        BACKEND_ROOT / "storage" / "extraction_debug" / args.session)
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"\n===== M3 PIPELINE :: {args.direction.upper()} elevation (page {args.page}) "
          f":: model={args.model} =====\n")

    rows = []
    pipeline_t0 = time.perf_counter()
    for idx, (label, fn, effort) in enumerate(STAGES):
        argv = ["--session", args.session, "--page", str(args.page),
                "--direction", args.direction, "--model", args.model, "--effort", effort,
                "--outdir", str(out_dir)]
        print(f"\n----- {label} (effort={effort}) -----")
        t0 = time.perf_counter()
        out = fn(argv)
        wall = time.perf_counter() - t0
        llm = float(out.get("llm_time_s", 0.0))
        rows.append({
            "stage": label, "effort": effort,
            "wall_s": round(wall, 3),
            "llm_s": round(llm, 3),
            "python_s": round(max(wall - llm, 0.0), 3),
            "llm_cost_usd": round(float(out.get("llm_cost_usd", 0.0)), 6),
            "metric": _metric(idx, out),
        })
    pipeline_wall = time.perf_counter() - pipeline_t0

    # final counts come from the M3.4 stage output file
    m34 = json.loads((out_dir / f"m3_4_{args.direction}_result.json").read_text())
    final_counts = {t: v["count"] for t, v in m34.get("counts_by_type", {}).items()}

    summary = {
        "session_id": args.session, "page": args.page, "direction": args.direction,
        "model": args.model,
        "pipeline_wall_s": round(pipeline_wall, 3),
        "total_llm_s": round(sum(r["llm_s"] for r in rows), 3),
        "total_python_s": round(sum(r["python_s"] for r in rows), 3),
        "total_cost_usd": round(sum(r["llm_cost_usd"] for r in rows), 6),
        "final_counts": final_counts,
        "stages": rows,
    }
    out_json = out_dir / f"m3_pipeline_{args.direction}_summary.json"
    out_json.write_text(json.dumps(summary, indent=2))

    # ── Stage-by-stage table ───────────────────────────────────────────────────
    print(f"\n===== PIPELINE SUMMARY :: {args.direction.upper()} =====")
    hdr = f"{'stage':<26}{'wall(s)':>9}{'llm(s)':>9}{'py(s)':>8}{'cost$':>10}  result"
    print(hdr); print("-" * (len(hdr) + 8))
    for r in rows:
        print(f"{r['stage']:<26}{r['wall_s']:>9.2f}{r['llm_s']:>9.2f}{r['python_s']:>8.2f}"
              f"{r['llm_cost_usd']:>10.5f}  {r['metric']}")
    print("-" * (len(hdr) + 8))
    print(f"{'TOTAL':<26}{summary['pipeline_wall_s']:>9.2f}{summary['total_llm_s']:>9.2f}"
          f"{summary['total_python_s']:>8.2f}{summary['total_cost_usd']:>10.5f}  "
          f"final counts = {final_counts}")
    print(f"\n[written] {out_json}\n")


if __name__ == "__main__":
    main()
