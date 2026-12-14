#!/usr/bin/env python3
"""
M3.4 prototype — verification, de-duplication, and DETERMINISTIC counting on ONE
elevation.

Phase A of the elevation roadmap. Standalone; consumes M3.3 output
(m3_3_<dir>_result.json: classified openings) + the elevation crop. Emits a
validated inventory + counts for MANUAL eval — it does not score.

Design (per the agreed plan):
- FAST WHEN CLEAN: all validation checks run in Python first (instant). The LLM is
  only invoked for targeted re-inspection when a check finds something suspicious,
  so a clean elevation returns fast with ZERO LLM calls.
- Checks (priority order): duplicate removal, detection-completeness (grid gaps),
  classification consistency (sandwiched type changes), repeated-pattern / count
  regularity, then targeted visual re-inspection only for the flagged regions.
- Counting is DETERMINISTIC: Python tallies the final validated instance records;
  the LLM never estimates totals. Every count is traceable to instance_ids.
- Unresolved/ambiguous openings are preserved separately, never force-assigned.

Outputs into the session debug dir:
  m3_4_<dir>_result.json      validated instances + anomalies + traceable counts
  m3_4_<dir>_validation.png   overlay colored by verification status

Usage (from backend/):
  python scripts/m3_4_validation_counting.py --direction west --page 10
  python scripts/m3_4_validation_counting.py --no-reinspect   # skip LLM escalation
"""
from __future__ import annotations

import argparse
import base64
import dataclasses
import io
import json
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Dict, List, Optional

from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, Field

BACKEND_ROOT = Path(__file__).resolve().parents[5]  # .../Xynect/backend
PROJECT_ROOT = BACKEND_ROOT.parent                    # .../Xynect

from app.services.extraction.pdf.config import PDFExtractionConfig  # noqa: E402
from app.services.extraction.pdf.cost_tracker import CostTracker  # noqa: E402
from app.services.extraction.pdf.llm_client import LangChainLLMClient  # noqa: E402
from app.services.extraction.pdf.elevation_m3._common import stage_tracker  # noqa: E402
from app.services.extraction.pdf.elevation_m3.m3_2_opening_detection import (  # noqa: E402
    load_catalog_dims_ft,  # shared dim parsing
)

DEFAULT_SESSION = "329c4b8d-98a5-4635-9c89-d79865900fa8"
DUP_IOU = 0.6          # overlap above which two boxes are the same physical assembly
COLUMN_GAP = 0.035     # x-gap (normalized) separating distinct vertical columns
COVERAGE_FOR_EXPECTED = 0.6  # a column present on >= this fraction of floors is "expected" on all
SIZE_MISMATCH_TOL = 0.25  # drawn-vs-schedule size deviation that flags an opening for review


# ── Geometry ─────────────────────────────────────────────────────────────────
def cx(b):
    return (b[0] + b[2]) / 2


def cy(b):
    return (b[1] + b[3]) / 2


def iou(a, b):
    ix0, iy0, ix1, iy1 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    iw, ih = max(0.0, ix1 - ix0), max(0.0, iy1 - iy0)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    aa = (a[2] - a[0]) * (a[3] - a[1])
    ab = (b[2] - b[0]) * (b[3] - b[1])
    return inter / (aa + ab - inter)


def assign_columns(openings: List[dict]) -> None:
    """Gap-based 1D clustering of x-centers → opening['col'] index (left→right)."""
    order = sorted(openings, key=lambda o: cx(o["bbox"]))
    col = 0
    prev = None
    for o in order:
        c = cx(o["bbox"])
        if prev is not None and (c - prev) > COLUMN_GAP:
            col += 1
        o["col"] = col
        prev = c


def floor_order(openings: List[dict]) -> List[str]:
    """Floor names ordered top→bottom by median y-center of their openings."""
    ys: Dict[str, List[float]] = defaultdict(list)
    for o in openings:
        ys[o["floor"]].append(cy(o["bbox"]))
    return sorted(ys, key=lambda f: sum(ys[f]) / len(ys[f]))


# ── Targeted re-inspection (LLM, only on anomalies) ───────────────────────────
class Reinspection(BaseModel):
    finding: str = Field(description="confirmed | refuted | corrected")
    corrected_type: Optional[str] = Field(default=None, description="corrected schedule type if finding=corrected")
    explanation: str = ""
    confidence: float = 0.0


def reinspect(client, structured, crop_png: Path, bbox, question: str, pad=0.03) -> Reinspection:
    im = Image.open(crop_png).convert("RGB")
    W, H = im.size
    x0 = max(0, int((bbox[0] - pad) * W)); y0 = max(0, int((bbox[1] - pad) * H))
    x1 = min(W, int((bbox[2] + pad) * W)); y1 = min(H, int((bbox[3] + pad) * H))
    sub = im.crop((x0, y0, x1, y1))
    buf = io.BytesIO(); sub.save(buf, format="PNG")
    uri = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    prompt = (
        "You are re-inspecting a small cropped region of a building elevation to "
        "resolve a specific validation question. Answer strictly from what is "
        "visible.\n\nQUESTION: " + question + "\n\n"
        "finding='confirmed' if the concern is real, 'refuted' if not, 'corrected' "
        "if a different schedule type is actually shown (then set corrected_type)."
    )
    return client.invoke_multimodal(structured, prompt, [uri], label="reinspect")


# ── Overlay ──────────────────────────────────────────────────────────────────
def _font(size: int):
    try:
        return ImageFont.load_default(size=size)
    except Exception:
        return ImageFont.load_default()


STATUS_COLOR = {
    "verified": (20, 160, 60),
    "needs_review": (220, 140, 0),
    "unresolved": (220, 30, 30),
    "duplicate_removed": (140, 140, 140),
}


def draw_validation_overlay(crop_png: Path, out_png: Path, instances: List[dict]) -> None:
    im = Image.open(crop_png).convert("RGB")
    W, H = im.size
    draw = ImageDraw.Draw(im, "RGBA")
    lw = max(2, W // 650)
    font = _font(max(13, W // 110))
    for o in instances:
        c = STATUS_COLOR.get(o["verification_status"], (220, 30, 30))
        x0, y0, x1, y1 = o["bbox"][0] * W, o["bbox"][1] * H, o["bbox"][2] * W, o["bbox"][3] * H
        draw.rectangle([x0, y0, x1, y1], outline=c + (255,), width=lw)
        draw.text((x0 + 2, y0 + 2), o["assigned_type"] or "?", fill=c, font=font)
    im.save(out_png)


def draw_truescale_overlay(crop_png: Path, out_png: Path, instances: List[dict],
                           true_dims: dict, pxft_x: float, pxft_y: float) -> None:
    """Every detected opening drawn at its TRUE physical size (schedule dims for
    known types, estimated for new ones) — so a balcony-occluded opening still
    shows a full-size rectangle. Horizontally centered on the detection; anchored
    vertically to the real structural line it hangs from: a window's head (top) is
    a shared lintel line per floor, a door's threshold (bottom) sits on the floor.
    Centering on the detected centroid instead would push a full-size box above the
    head of a short/mis-sized detection. Blue = schedule, orange = estimated, gray
    = size unknown."""
    im = Image.open(crop_png).convert("RGB")
    W, H = im.size
    draw = ImageDraw.Draw(im, "RGBA")
    lw = max(2, W // 650)
    font = _font(max(13, W // 110))
    for o in instances:
        if o["verification_status"] == "duplicate_removed":
            continue
        t = o.get("assigned_type")
        info = true_dims.get(t)
        bx0, by0, bx1, by1 = o["bbox"]
        cx = (bx0 + bx1) / 2
        if info and info["width_ft"] and info["height_ft"] and pxft_x and pxft_y:
            hw = (info["width_ft"] * pxft_x) / W / 2
            th = (info["height_ft"] * pxft_y) / H  # full true height (normalized)
            if info["source"] != "schedule":
                color = (220, 110, 0)       # estimated (new tag, e.g. G2)
            elif o.get("size_review"):
                color = (200, 40, 40)       # known tag, but drawn size disagrees -> review
            else:
                color = (30, 120, 220)      # schedule size, consistent
            label = f"{t} {info['width_ft']}x{info['height_ft']}"
            # doors stand on the threshold (detected bottom); windows hang from the
            # head (detected top) — the lintel line shared across the floor.
            if info.get("kind") == "door":
                ny1, ny0 = by1, by1 - th
            else:
                ny0, ny1 = by0, by0 + th
        else:
            # no true size available — fall back to the detected box, gray
            hw = (bx1 - bx0) / 2
            ny0, ny1 = by0, by1
            color = (140, 140, 140)
            label = f"{t or '?'} (no size)"
        x0, y0 = (cx - hw) * W, ny0 * H
        x1, y1 = (cx + hw) * W, ny1 * H
        draw.rectangle([x0, y0, x1, y1], outline=color + (255,), width=lw)
        draw.text((x0 + 2, y0 + 2), label, fill=color, font=font)
    im.save(out_png)


# ── Main ─────────────────────────────────────────────────────────────────────
def main(argv=None, *, cost_tracker: Optional[CostTracker] = None) -> dict:
    """CLI entry, also called in-process by elevation_m3.pipeline.

    cost_tracker: optional parent tracker; every LLM call is mirrored into it.
    """
    ap = argparse.ArgumentParser(description="M3.4 validation + deterministic counting")
    ap.add_argument("--session", default=DEFAULT_SESSION)
    ap.add_argument("--page", type=int, default=10)
    ap.add_argument("--direction", default="west")
    ap.add_argument("--model", default="gpt-6.1-terra")
    ap.add_argument("--effort", default="high")
    ap.add_argument("--no-reinspect", action="store_true",
                    help="skip LLM escalation even if anomalies are found")
    ap.add_argument("--outdir", default=None,
                    help="where to read/write stage artifacts (default: the session debug dir)")
    ap.add_argument("--debug-dir", default=None,
                    help="session debug dir holding M2 crops + extraction_result.json "
                         "(default: storage/extraction_debug/<session>)")
    args = ap.parse_args(argv)

    debug_dir = (Path(args.debug_dir) if args.debug_dir
                 else BACKEND_ROOT / "storage" / "extraction_debug" / args.session)
    out_dir = Path(args.outdir) if args.outdir else debug_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    crop_png = debug_dir / f"elevation_page_{args.page:03d}_{args.direction}.png"
    m33_path = out_dir / f"m3_3_{args.direction}_result.json"
    if not m33_path.exists():
        m33_path = debug_dir / f"m3_3_{args.direction}_result.json"
    m32_path = out_dir / f"m3_2_{args.direction}_result.json"
    if not m32_path.exists():
        m32_path = debug_dir / f"m3_2_{args.direction}_result.json"
    result_path = debug_dir / "extraction_result.json"
    for p in (crop_png, m33_path):
        if not p.exists():
            raise SystemExit(f"Missing input: {p} (run m3_3_classification.py first)")

    instances = [dict(o) for o in json.loads(m33_path.read_text())["openings"]]

    # ── True-size geometry inputs: calibration (M3.2) + schedule/estimated dims ──
    m32 = json.loads(m32_path.read_text()) if m32_path.exists() else {}
    calib = m32.get("calibration", {})
    pxft_x, pxft_y = calib.get("px_per_ft_x"), calib.get("px_per_ft_y")
    sched_dims = load_catalog_dims_ft(result_path) if result_path.exists() else {}
    true_dims: dict = {}
    for tag, (wft, hft, kind) in sched_dims.items():
        true_dims[tag] = {"width_ft": wft, "height_ft": hft, "source": "schedule", "kind": kind}
    for e in m32.get("discovered_elements", []):  # new tags (e.g. G2) -> estimated
        true_dims[e["tag"]] = {"width_ft": e.get("width_est_ft"),
                               "height_ft": e.get("height_est_ft"), "source": "estimated",
                               "kind": e.get("kind")}
    for o in instances:
        o["verification_status"] = "verified"
        o["issues"] = []
    assign_columns(instances)
    floors = floor_order(instances)
    floor_idx = {f: i for i, f in enumerate(floors)}

    anomalies: List[dict] = []

    # ── 1. Duplicate removal (IoU + same grid cell) ───────────────────────────
    # Duplicate = two boxes that PHYSICALLY OVERLAP (IoU). We intentionally do NOT
    # treat "same floor+column" as a duplicate: side-by-side openings (e.g. paired
    # balcony doors) share a column but are distinct assemblies and must both count.
    kept: List[dict] = []
    for o in sorted(instances, key=lambda d: -d.get("confidence", 0)):
        dup_of = next((k for k in kept if iou(o["bbox"], k["bbox"]) > DUP_IOU), None)
        if dup_of is not None:
            o["verification_status"] = "duplicate_removed"
            o["issues"].append(f"duplicate of {dup_of['instance_id']}")
            anomalies.append({"type": "duplicate", "instance_id": o["instance_id"],
                              "detail": f"overlaps {dup_of['instance_id']}", "severity": "resolved"})
        else:
            kept.append(o)
    live = [o for o in instances if o["verification_status"] != "duplicate_removed"]

    # grid: (floor_idx, col) -> LIST of openings (a cell may hold >1, e.g. paired doors)
    grid: Dict[tuple, List[dict]] = defaultdict(list)
    for o in live:
        grid[(floor_idx[o["floor"]], o["col"])].append(o)
    n_cols = (max((o["col"] for o in live), default=-1)) + 1

    # ── 2. Detection completeness (column present on most floors, missing on one)
    for col in range(n_cols):
        present = [fi for fi in range(len(floors)) if grid.get((fi, col))]
        if not present:
            continue
        coverage = len(present) / len(floors)
        if coverage >= COVERAGE_FOR_EXPECTED:
            for fi in range(min(present), max(present) + 1):
                if not grid.get((fi, col)):
                    anomalies.append({"type": "possible_missed_detection",
                                      "floor": floors[fi], "col": col, "severity": "suspicious",
                                      "detail": f"column {col} present on {len(present)}/{len(floors)} "
                                                f"floors but missing on {floors[fi]}"})

    # ── 3. Classification consistency: sandwiched type change in a column ──────
    # Only evaluated for UNAMBIGUOUS single-opening cells; cells holding a pair are
    # skipped (type sequence is not well-defined there) to avoid false escalations.
    for col in range(n_cols):
        seq = [(fi, grid[(fi, col)]) for fi in range(len(floors)) if grid.get((fi, col))]
        for i in range(1, len(seq) - 1):
            _, prev = seq[i - 1]; fi, cur = seq[i]; _, nxt = seq[i + 1]
            if not (len(prev) == len(cur) == len(nxt) == 1):
                continue  # skip paired/ambiguous cells
            t0, t1, t2 = prev[0]["assigned_type"], cur[0]["assigned_type"], nxt[0]["assigned_type"]
            if t1 != t0 and t0 == t2 and t0 is not None:
                cur[0]["verification_status"] = "needs_review"
                cur[0]["issues"].append(f"type {t1} differs from {t0} above & below in same column")
                anomalies.append({"type": "classification_inconsistency", "floor": cur[0]["floor"],
                                  "col": col, "instance_id": cur[0]["instance_id"], "severity": "suspicious",
                                  "detail": f"{t1} sandwiched between {t0}", "bbox": cur[0]["bbox"]})
        # benign note: bottom/top-row type change (e.g. ground-floor storefront)
        types = [o["assigned_type"] for _, cell in seq for o in cell]
        if len(set(t for t in types if t)) > 1 and not any(
                a["type"] == "classification_inconsistency" and a["col"] == col for a in anomalies):
            anomalies.append({"type": "column_type_variation_note", "col": col, "severity": "note",
                              "detail": f"column {col} types top→bottom: {types}"})

    # ── 4. Count regularity across opening-floors ─────────────────────────────
    per_floor_count = Counter(o["floor"] for o in live)
    opening_floors = [f for f in floors if per_floor_count[f] > 0]
    if opening_floors:
        counts = [per_floor_count[f] for f in opening_floors]
        mode = Counter(counts).most_common(1)[0][0]
        for f in opening_floors:
            if per_floor_count[f] != mode:
                anomalies.append({"type": "irregular_floor_count", "floor": f, "severity": "suspicious",
                                  "detail": f"{per_floor_count[f]} openings vs modal {mode}"})

    # ── 5. Targeted re-inspection (LLM) — only for suspicious anomalies ────────
    suspicious = [a for a in anomalies if a["severity"] == "suspicious"]
    reinspections: List[dict] = []
    cost_total = {"cost_usd": 0.0, "input_tokens": 0, "cached_input_tokens": 0,
                  "output_tokens": 0, "reasoning_tokens": 0, "duration_s": 0.0}
    if suspicious and not args.no_reinspect:
        config = dataclasses.replace(PDFExtractionConfig.from_settings(), llm_model=args.model)
        cost = stage_tracker(args.session, args.model, cost_tracker)
        client = LangChainLLMClient(config, reasoning_effort=args.effort,
                                    stage="m3_4_reinspection", cost_tracker=cost)
        structured = client.with_structured_output(Reinspection)
        print(f"[m3.4] {len(suspicious)} suspicious region(s) -> targeted re-inspection")
        for a in suspicious:
            if a["type"] == "possible_missed_detection":
                col_boxes = [o["bbox"] for o in live if o["col"] == a["col"]]
                ref = col_boxes[0]
                fi = floor_idx[a["floor"]]
                band_ys = [cy(o["bbox"]) for o in live if floor_idx[o["floor"]] == fi]
                yc = sum(band_ys) / len(band_ys) if band_ys else 0.5
                h = ref[3] - ref[1]
                bbox = [ref[0], yc - h / 2, ref[2], yc + h / 2]
                q = f"Is there a window or door opening at this location (column {a['col']}, {a['floor']})?"
            elif a["type"] == "classification_inconsistency":
                bbox = a["bbox"]
                q = (f"This opening was classified as a type that differs from the identical-looking "
                     f"openings directly above and below it in the same column. Is its schedule type "
                     f"actually different, or the same as its neighbors?")
            else:
                # not individually localizable to a single crop (e.g. irregular_floor_count)
                continue
            r = reinspect(client, structured, crop_png, bbox, q)
            reinspections.append({"anomaly": a, "finding": r.finding,
                                  "corrected_type": r.corrected_type, "explanation": r.explanation})
        cost_total = cost.to_dict()["totals"]
    elif suspicious:
        print(f"[m3.4] {len(suspicious)} suspicious region(s) found; re-inspection skipped (--no-reinspect)")
    else:
        print("[m3.4] clean: no suspicious anomalies -> FAST PATH (0 LLM calls)")

    # mark unresolved classifications (preserved, never force-assigned)
    for o in live:
        if o["classification_method"] in ("unknown", "ambiguous") or o["assigned_type"] is None:
            o["verification_status"] = "unresolved"

    # ── 5b. Size cross-check: counted, but the DRAWN opening disagrees in size.
    # Two flavors, separated so a systematic schedule error doesn't bury real
    # outliers:
    #   • TYPE-level systematic — a whole tag drawn consistently off-schedule (e.g.
    #     W2 scheduled 6x7 but drawn ~4x7 on every instance) -> ONE flag for the type.
    #   • INSTANCE-level outlier — one opening that differs from its OWN type's norm
    #     (e.g. a short top-floor window among full-height peers) -> per-instance flag.
    # Everything stays COUNTED; flags are for later UI review, no LLM escalation.
    # Estimated new-tag sizes are skipped (derived from the drawing, so they match).
    with Image.open(crop_png) as _im:
        W_img, H_img = _im.size

    def _drawn_ft(o):
        return ((o["bbox"][2] - o["bbox"][0]) * W_img / pxft_x,
                (o["bbox"][3] - o["bbox"][1]) * H_img / pxft_y)

    size_flagged: List[dict] = []       # per-instance outliers
    type_size_flags: List[dict] = []    # systematic per-type mismatches
    for o in live:
        o["size_review"] = False

    by_type: Dict[str, List[dict]] = defaultdict(list)
    if pxft_x and pxft_y:
        for o in live:
            info = true_dims.get(o.get("assigned_type"))
            if (info and info.get("source") == "schedule" and info.get("width_ft")
                    and info.get("height_ft") and o["verification_status"] != "unresolved"):
                by_type[o["assigned_type"]].append(o)

    for t, group in by_type.items():
        ew, eh = true_dims[t]["width_ft"], true_dims[t]["height_ft"]
        dims = [_drawn_ft(o) for o in group]
        if len(group) >= 3:
            # enough peers to define the type's own drawn norm (robust median)
            ref_w = statistics.median(d[0] for d in dims)
            ref_h = statistics.median(d[1] for d in dims)
            sys_w = abs(ref_w - ew) / ew >= SIZE_MISMATCH_TOL
            sys_h = abs(ref_h - eh) / eh >= SIZE_MISMATCH_TOL
            if sys_w or sys_h:
                type_size_flags.append({
                    "tag": t, "instances": len(group),
                    "drawn_median_ft": [round(ref_w, 2), round(ref_h, 2)],
                    "schedule_ft": [ew, eh],
                    "dimension": "both" if sys_w and sys_h else ("width" if sys_w else "height")})
            ref_label = f"{t} norm ~{ref_w:.1f}x{ref_h:.1f}"
        else:
            # too few peers to trust a norm -> compare each directly to the schedule
            ref_w, ref_h = ew, eh
            ref_label = f"schedule {ew}x{eh}"
        for o, (dw, dh) in zip(group, dims):
            dev = max(abs(dw - ref_w) / ref_w if ref_w else 0.0,
                      abs(dh - ref_h) / ref_h if ref_h else 0.0)
            if dev >= SIZE_MISMATCH_TOL:
                o["size_review"] = True
                o["issues"].append(f"size outlier: drawn ~{dw:.1f}x{dh:.1f} ft vs {ref_label} ft")
                size_flagged.append({"instance_id": o["instance_id"], "tag": t, "floor": o["floor"],
                                     "drawn_ft": [round(dw, 2), round(dh, 2)],
                                     "compared_to": ref_label, "schedule_ft": [ew, eh],
                                     "max_deviation": round(dev, 2)})

    for tf in type_size_flags:
        anomalies.append({"type": "type_size_mismatch", "tag": tf["tag"], "severity": "note",
                          "detail": f"{tf['tag']} drawn median {tf['drawn_median_ft'][0]}x"
                                    f"{tf['drawn_median_ft'][1]} vs schedule {tf['schedule_ft'][0]}x"
                                    f"{tf['schedule_ft'][1]} ft across {tf['instances']} instances "
                                    f"({tf['dimension']})"})
    for s in size_flagged:
        anomalies.append({"type": "size_outlier", "instance_id": s["instance_id"],
                          "floor": s["floor"], "severity": "note",
                          "detail": f"{s['tag']} drawn ~{s['drawn_ft'][0]}x{s['drawn_ft'][1]} ft "
                                    f"vs {s['compared_to']} ft (counted, flagged)"})

    # ── 6. Deterministic counting (Python) ────────────────────────────────────
    counted = [o for o in live if o["verification_status"] in ("verified", "needs_review")
               and o["assigned_type"]]
    counts_by_type: Dict[str, dict] = {}
    for o in counted:
        t = o["assigned_type"]
        counts_by_type.setdefault(t, {"count": 0, "instance_ids": []})
        counts_by_type[t]["count"] += 1
        counts_by_type[t]["instance_ids"].append(o["instance_id"])
    counts_by_floor_type: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for o in counted:
        counts_by_floor_type[o["floor"]][o["assigned_type"]] += 1
    unresolved = [o["instance_id"] for o in live if o["verification_status"] == "unresolved"]

    out = {
        "session_id": args.session, "page": args.page, "direction": args.direction,
        "total_detected": len(instances),
        "duplicates_removed": sum(1 for o in instances if o["verification_status"] == "duplicate_removed"),
        "validated_openings": len(live),
        "counted_openings": len(counted),
        "unresolved_openings": unresolved,
        "counts_by_type": counts_by_type,
        "counts_by_floor_type": {f: dict(v) for f, v in counts_by_floor_type.items()},
        "type_size_flags": type_size_flags,
        "size_flagged": size_flagged,
        "anomalies": anomalies,
        "reinspections": reinspections,
        "fast_path": not bool(suspicious),
        "llm_calls": len(reinspections),
        "llm_cost_usd": cost_total["cost_usd"],
        "llm_time_s": cost_total.get("duration_s", 0.0),
        "calibration": calib,
        "true_dims_used": true_dims,
        "discovered_elements": m32.get("discovered_elements", []),
        "instances": instances,
    }
    out_json = out_dir / f"m3_4_{args.direction}_result.json"
    out_json.write_text(json.dumps(out, indent=2))
    out_png = out_dir / f"m3_4_{args.direction}_validation.png"
    draw_validation_overlay(crop_png, out_png, instances)
    truescale_png = out_dir / f"m3_4_{args.direction}_truescale.png"
    draw_truescale_overlay(crop_png, truescale_png, instances, true_dims, pxft_x, pxft_y)

    # ── Summary ───────────────────────────────────────────────────────────────
    sev = Counter(a["severity"] for a in anomalies)
    print(f"[m3.4] detected={out['total_detected']} dups_removed={out['duplicates_removed']} "
          f"validated={out['validated_openings']} counted={out['counted_openings']}")
    print(f"[m3.4] anomalies: {dict(sev)} | fast_path={out['fast_path']} "
          f"llm_calls={out['llm_calls']} cost=${out['llm_cost_usd']:.6f}")
    print("[m3.4] FINAL COUNTS (deterministic, traceable):")
    for t, v in sorted(counts_by_type.items()):
        print(f"   {t:5} = {v['count']}")
    if unresolved:
        print(f"[m3.4] unresolved (kept separate): {unresolved}")
    if type_size_flags:
        print(f"[m3.4] TYPE SIZE MISMATCH (systematic, whole tag off-schedule): {len(type_size_flags)}")
        for tf in type_size_flags:
            print(f"   {tf['tag']:5} drawn median {tf['drawn_median_ft'][0]}x{tf['drawn_median_ft'][1]} "
                  f"vs schedule {tf['schedule_ft'][0]}x{tf['schedule_ft'][1]} ft "
                  f"x{tf['instances']} ({tf['dimension']})")
    if size_flagged:
        print(f"[m3.4] SIZE OUTLIERS (counted, instance differs from its type): {len(size_flagged)}")
        for s in size_flagged:
            print(f"   {s['instance_id']} {s['tag']} drawn {s['drawn_ft'][0]}x{s['drawn_ft'][1]} "
                  f"vs {s['compared_to']} ft (dev {s['max_deviation']})")
    for a in anomalies:
        if a["severity"] != "note":
            print(f"   [{a['severity']}] {a['type']} {a.get('detail','')}")
    if true_dims:
        print(f"[m3.4] px/ft calibration: x={calib.get('px_per_ft_x')} y={calib.get('px_per_ft_y')} "
              f"(eff.DPI x-check={calib.get('effective_dpi_crosscheck')})")
    if out["discovered_elements"]:
        for e in out["discovered_elements"]:
            print(f"[m3.4] NEW ELEMENT {e['tag']} -> est {e.get('width_est_ft')}x"
                  f"{e.get('height_est_ft')} ft (not in schedule, flagged)")
    print(f"[written] {out_json}")
    print(f"[written] {out_png}")
    print(f"[written] {truescale_png}")
    return out


if __name__ == "__main__":
    main()
