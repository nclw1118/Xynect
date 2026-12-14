"""M3 elevation pipeline: M3.1 -> M3.2 -> M3.3 -> M3.4 per elevation region.

Two entry points:
  run_region()        one elevation, raises on failure (CLI: scripts/m3_pipeline.py)
  run_elevation_m3()  every valid M2 region of a session; never raises (service)

Stages exchange data through their result JSONs in `out_dir`, exactly as the
standalone prototypes did, so the debug artifacts stay inspectable per stage.
"""
from __future__ import annotations

import json
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.services.extraction.pdf.cost_tracker import CostTracker
from app.services.extraction.pdf.elevation_m3 import (
    m3_1_elevation,
    m3_2_opening_detection,
    m3_3_classification,
    m3_4_validation_counting,
)
from app.services.extraction.pdf._helpers import log_debug, log_section

# (label, module.main, default reasoning effort for the stage)
STAGES = [
    ("M3.1 floor+tags+heights", m3_1_elevation.main, "medium"),
    ("M3.2 opening detection", m3_2_opening_detection.main, "high"),
    ("M3.3 classification", m3_3_classification.main, "medium"),
    ("M3.4 validation+counting", m3_4_validation_counting.main, "high"),
]

M3_SUBDIR = "elevation_m3"
M3_SUMMARY_FILE = "elevation_m3.json"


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


def run_region(
    *,
    session_id: str,
    page: int,
    direction: str,
    debug_dir: Path,
    out_dir: Path,
    model: str,
    pdf_doc=None,
    pdf_path: Optional[Path] = None,
    cost_tracker: Optional[CostTracker] = None,
) -> Dict[str, Any]:
    """Run M3.1–M3.4 on one elevation crop. Raises on failure.

    `direction` is the crop suffix M2 used (elevation_page_<page>_<direction>.png).
    Returns the per-stage timing summary (also written to
    out_dir/m3_pipeline_<direction>_summary.json).
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    rows: List[dict] = []
    stage_outputs: List[dict] = []
    pipeline_t0 = time.perf_counter()
    for idx, (label, fn, effort) in enumerate(STAGES):
        argv = ["--session", session_id, "--page", str(page), "--direction", direction,
                "--model", model, "--effort", effort,
                "--outdir", str(out_dir), "--debug-dir", str(debug_dir)]
        kwargs: Dict[str, Any] = {"cost_tracker": cost_tracker}
        if fn is m3_1_elevation.main:
            if pdf_path is not None:
                argv += ["--pdf", str(pdf_path)]
            kwargs["pdf_doc"] = pdf_doc
        t0 = time.perf_counter()
        out = fn(argv, **kwargs)
        wall = time.perf_counter() - t0
        llm = float(out.get("llm_time_s", 0.0))
        stage_outputs.append(out)
        rows.append({
            "stage": label, "effort": effort,
            "wall_s": round(wall, 3),
            "llm_s": round(llm, 3),
            "python_s": round(max(wall - llm, 0.0), 3),
            "llm_cost_usd": round(float(out.get("llm_cost_usd", 0.0)), 6),
            "metric": _metric(idx, out),
        })
    pipeline_wall = time.perf_counter() - pipeline_t0

    m31, m34 = stage_outputs[0], stage_outputs[3]
    summary = {
        "session_id": session_id, "page": page, "direction": direction,
        "model": model,
        "pipeline_wall_s": round(pipeline_wall, 3),
        "total_llm_s": round(sum(r["llm_s"] for r in rows), 3),
        "total_python_s": round(sum(r["python_s"] for r in rows), 3),
        "total_cost_usd": round(sum(r["llm_cost_usd"] for r in rows), 6),
        "final_counts": {t: v["count"] for t, v in m34.get("counts_by_type", {}).items()},
        "counts_by_floor_type": m34.get("counts_by_floor_type", {}),
        "unresolved_openings": len(m34.get("unresolved_openings", [])),
        "discovered_new_tags": m31.get("discovered_new_tags", []),
        "discovered_elements": m34.get("discovered_elements", []),
        "type_size_flags": m34.get("type_size_flags", []),
        "size_flagged": len(m34.get("size_flagged", [])),
        "calibration": m34.get("calibration", {}),
        "stages": rows,
    }
    (out_dir / f"m3_pipeline_{direction}_summary.json").write_text(json.dumps(summary, indent=2))
    return summary


def run_elevation_m3(
    *,
    session_id: str,
    doc,
    elevation_payload: Dict[str, Any],
    debug_dir: Path,
    model: str,
    cost_tracker: Optional[CostTracker] = None,
) -> Dict[str, Any]:
    """Run M3 on every valid M2 region. Never raises.

    Requires elevation_regions.json + extraction_result.json already in
    `debug_dir` (the stages read the schedule catalog from it). A failing region
    is recorded in `warnings` and the rest continue.
    """
    log_section("Elevation M3 (floors -> openings -> classification -> counting)")
    out_dir = debug_dir / M3_SUBDIR
    result: Dict[str, Any] = {
        "enabled": True,
        "output_dir": str(out_dir),
        "regions": [],
        "total_counts_by_type": {},
        "total_cost_usd": 0.0,
        "total_wall_s": 0.0,
        "warnings": [],
    }
    t0 = time.perf_counter()
    totals: Counter = Counter()
    for region in elevation_payload.get("regions", []):
        if not region.get("valid") or not region.get("png_path"):
            continue
        page = region.get("page_number")
        # M2 crop name is elevation_page_<ppp>_<direction>; the suffix is the
        # stage key (it disambiguates two regions with the same direction).
        stem = Path(region["png_path"]).stem
        prefix = f"elevation_page_{page:03d}_"
        direction = stem[len(prefix):] if stem.startswith(prefix) else (region.get("direction") or "")
        log_debug(f"[m3] page {page} {direction}: running M3.1–M3.4")
        try:
            summary = run_region(
                session_id=session_id, page=page, direction=direction,
                debug_dir=debug_dir, out_dir=out_dir, model=model,
                pdf_doc=doc, cost_tracker=cost_tracker,
            )
        except (Exception, SystemExit) as exc:  # stages raise SystemExit on missing inputs
            msg = f"M3 failed on page {page} {direction}: {type(exc).__name__}: {exc}"
            log_debug(f"[m3] {msg}")
            result["warnings"].append(msg)
            result["regions"].append({"page_number": page, "direction": direction,
                                      "status": "failed", "error": str(exc)})
            continue
        totals.update(summary["final_counts"])
        result["total_cost_usd"] += summary["total_cost_usd"]
        log_debug(
            f"[m3] page {page} {direction}: counts={summary['final_counts']} "
            f"unresolved={summary['unresolved_openings']} "
            f"type_size_flags={len(summary['type_size_flags'])} "
            f"size_outliers={summary['size_flagged']} "
            f"new_tags={summary['discovered_new_tags']} "
            f"wall={summary['pipeline_wall_s']:.1f}s cost=${summary['total_cost_usd']:.4f}"
        )
        result["regions"].append({"status": "ok", **summary})
    # Sum across elevations (each facade is a distinct set of openings).
    result["total_counts_by_type"] = dict(sorted(totals.items()))
    result["total_cost_usd"] = round(result["total_cost_usd"], 6)
    result["total_wall_s"] = round(time.perf_counter() - t0, 3)
    log_debug(f"[m3] total counts across elevations: {result['total_counts_by_type']} "
              f"in {result['total_wall_s']:.1f}s, ${result['total_cost_usd']:.4f}")
    return result
