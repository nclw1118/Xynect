#!/usr/bin/env python3
"""
M3 elevation pipeline CLI — runs M3.1 -> M3.2 -> M3.3 -> M3.4 for ONE elevation
on an existing session's debug artifacts, with per-stage WALL and LLM timing.

The stage code lives in app/services/extraction/pdf/elevation_m3/ (the same code
PDFExtractionService runs when PDF_ELEVATION_M3_ENABLED=true). Each stage can
also be run alone, e.g.:
  python -m app.services.extraction.pdf.elevation_m3.m3_2_opening_detection --direction east

Outputs into --outdir (default: the session debug dir):
  m3_<stage>_<dir>_result.json / overlays, m3_pipeline_<dir>_summary.json

Usage (from backend/):
  python scripts/m3_pipeline.py --direction east --page 10
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_ROOT))

from app.services.extraction.pdf.elevation_m3 import m3_1_elevation  # noqa: E402
from app.services.extraction.pdf.elevation_m3.pipeline import run_region  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser(description="M3 elevation pipeline (M3.1–M3.4) with timing")
    ap.add_argument("--session", default=m3_1_elevation.DEFAULT_SESSION)
    ap.add_argument("--page", type=int, default=10)
    ap.add_argument("--direction", default="east")
    ap.add_argument("--model", default="gpt-6.1-terra")
    ap.add_argument("--pdf", default=None, help="source PDF (default: storage/uploads/<session>/TEST PDF.pdf)")
    ap.add_argument("--debug-dir", default=None,
                    help="session debug dir with M2 crops (default: storage/extraction_debug/<session>)")
    ap.add_argument("--outdir", default=None,
                    help="where to read/write stage artifacts (default: the session debug dir)")
    args = ap.parse_args()

    debug_dir = Path(args.debug_dir) if args.debug_dir else (
        BACKEND_ROOT / "storage" / "extraction_debug" / args.session)
    out_dir = Path(args.outdir) if args.outdir else debug_dir

    print(f"\n===== M3 PIPELINE :: {args.direction.upper()} elevation (page {args.page}) "
          f":: model={args.model} =====\n")
    summary = run_region(
        session_id=args.session, page=args.page, direction=args.direction,
        debug_dir=debug_dir, out_dir=out_dir, model=args.model,
        pdf_path=Path(args.pdf) if args.pdf else None,
    )

    # ── Stage-by-stage table ───────────────────────────────────────────────────
    rows = summary["stages"]
    print(f"\n===== PIPELINE SUMMARY :: {args.direction.upper()} =====")
    hdr = f"{'stage':<26}{'wall(s)':>9}{'llm(s)':>9}{'py(s)':>8}{'cost$':>10}  result"
    print(hdr); print("-" * (len(hdr) + 8))
    for r in rows:
        print(f"{r['stage']:<26}{r['wall_s']:>9.2f}{r['llm_s']:>9.2f}{r['python_s']:>8.2f}"
              f"{r['llm_cost_usd']:>10.5f}  {r['metric']}")
    print("-" * (len(hdr) + 8))
    print(f"{'TOTAL':<26}{summary['pipeline_wall_s']:>9.2f}{summary['total_llm_s']:>9.2f}"
          f"{summary['total_python_s']:>8.2f}{summary['total_cost_usd']:>10.5f}  "
          f"final counts = {summary['final_counts']}")
    print(f"\n[written] {out_dir / f'm3_pipeline_{args.direction}_summary.json'}\n")


if __name__ == "__main__":
    main()
