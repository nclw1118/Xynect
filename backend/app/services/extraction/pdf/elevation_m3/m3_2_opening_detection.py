#!/usr/bin/env python3
"""
M3.2 prototype — opening detection on ONE elevation (every window/door assembly,
tagged or not).

Phase A of the elevation roadmap. Standalone; consumes M3.1 output
(m3_1_<dir>_result.json: floor bands + deterministic tags) plus the elevation
crop PNG. Emits results for MANUAL eval — it does not score.

Design (matches the agreed plan):
- Detection is INDEPENDENT of tags: the model is asked to find every physical
  window/door assembly, so untagged openings are not overlooked.
- Per-floor-region: each has_openings band is cropped (with vertical margin) and
  detected separately — better bbox precision and avoids large-image instability.
- Tags are associated DETERMINISTICALLY afterwards (a tag whose center falls
  inside a detected box → that box is 'explicit'; boxes with none → 'untagged').
- Detections across the overlap margins are de-duplicated by IoU.

Outputs into the session debug dir:
  m3_2_<dir>_result.json   one record per detected opening (+ per-floor totals)
  m3_2_<dir>_overlay.png   numbered box around every detected assembly

Usage (from backend/):
  python scripts/m3_2_opening_detection.py --direction west --page 10
  python scripts/m3_2_opening_detection.py --effort high
"""
from __future__ import annotations

import argparse
import base64
import dataclasses
import json
import re
import statistics
import sys
from collections import Counter
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, Field

BACKEND_ROOT = Path(__file__).resolve().parents[5]  # .../Xynect/backend
PROJECT_ROOT = BACKEND_ROOT.parent                    # .../Xynect

from app.services.extraction.pdf.config import PDFExtractionConfig  # noqa: E402
from app.services.extraction.pdf.cost_tracker import CostTracker  # noqa: E402
from app.services.extraction.pdf.llm_client import LangChainLLMClient  # noqa: E402
from app.services.extraction.pdf.elevation_m3._common import stage_tracker  # noqa: E402

DEFAULT_SESSION = "329c4b8d-98a5-4635-9c89-d79865900fa8"
MARGIN_FRAC = 0.25   # vertical overlap margin added above/below each floor band
IOU_DEDUP = 0.5      # detections overlapping more than this across floors are merged


# ── Structured output ────────────────────────────────────────────────────────
class Opening(BaseModel):
    bbox: List[float] = Field(description="[x0,y0,x1,y1] normalized 0..1 within THIS floor-strip image.")
    object_category: str = Field(description="'window' or 'door' by appearance only (do not infer the tag/type).")
    confidence: float = 0.0
    needs_review: bool = Field(default=False, description="true if partially occluded, cut off, or ambiguous.")
    review_reason: str = ""


class FloorOpenings(BaseModel):
    openings: List[Opening]


# ── Prompt ───────────────────────────────────────────────────────────────────
def build_prompt(direction: str, floor_name: str, scale: str) -> str:
    return f"""
You are detecting physical window and door ASSEMBLIES in a horizontal strip of a
building elevation drawing (direction: {direction.upper()}, floor: {floor_name},
scale: {scale}). The strip may include small slivers of the floors above/below —
only detect assemblies that belong to THIS floor row.

Return ONE bounding box per COMPLETE assembly:
- Detect EVERY visible window and door opening, whether or not it carries a tag.
  Untagged openings matter exactly as much as tagged ones — do not skip them.
- One box per whole assembly. Do NOT split an assembly into separate panes,
  lites, mullions, sidelites, transoms, or balcony rails. A multi-pane window is
  ONE assembly. A balcony glass door is one assembly (the railing is NOT an opening).
- Classify object_category as 'window' or 'door' by appearance only. Do NOT infer
  tag names or schedule types (that is a later step).
- bbox is normalized 0..1 within THIS image.
- Set needs_review=true for anything partially occluded, cut off at the strip
  edge, or ambiguous, with a short review_reason.

Ignore: balcony railings, dimension lines/leaders, text labels, floor datum lines,
and anything that is not an actual window or door opening.
""".strip()


# ── Geometry helpers ─────────────────────────────────────────────────────────
def iou(a: List[float], b: List[float]) -> float:
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    ix0, iy0 = max(ax0, bx0), max(ay0, by0)
    ix1, iy1 = min(ax1, bx1), min(ay1, by1)
    iw, ih = max(0.0, ix1 - ix0), max(0.0, iy1 - iy0)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    area_a = max(0.0, ax1 - ax0) * max(0.0, ay1 - ay0)
    area_b = max(0.0, bx1 - bx0) * max(0.0, by1 - by0)
    return inter / (area_a + area_b - inter)


def center(b: List[float]) -> Tuple[float, float]:
    return (b[0] + b[2]) / 2, (b[1] + b[3]) / 2


def contains(box: List[float], pt: Tuple[float, float]) -> bool:
    return box[0] <= pt[0] <= box[2] and box[1] <= pt[1] <= box[3]


def floor_key(name: str) -> str:
    m = re.search(r"(\d+)(?:ST|ND|RD|TH)?_?FLOOR", name, re.I)
    if m:
        return f"{m.group(1)}f"
    return re.sub(r"[^a-z0-9]+", "", name.lower())[:6] or "x"


def band_for(bands: List[dict], y: float) -> dict | None:
    for b in bands:
        if b["y_top"] <= y <= b["y_bottom"]:
            return b
    return None


# ── Scale / dimensions ────────────────────────────────────────────────────────
def parse_feet(s: Optional[str]) -> Optional[float]:
    """Architectural dimension string -> feet. '6'-0\"' -> 6.0, '4'-8\"' -> 4.667."""
    if not s:
        return None
    m = re.search(r"(\d+)'\s*-?\s*(\d+)?", s)
    if m:
        return round(int(m.group(1)) + (int(m.group(2)) if m.group(2) else 0) / 12, 4)
    m = re.search(r"(\d+)\s*\"", s)  # inches only
    return round(int(m.group(1)) / 12, 4) if m else None


def load_catalog_dims_ft(result_path: Path) -> Dict[str, tuple]:
    """tag -> (width_ft, height_ft, kind) from the extracted schedule."""
    d = json.loads(result_path.read_text())
    out: Dict[str, tuple] = {}
    for kind, key in (("window", "extracted_window_rows"), ("door", "extracted_door_rows")):
        for r in d.get(key, []):
            if r.get("tag"):
                out[r["tag"]] = (parse_feet(r.get("width")), parse_feet(r.get("height")), kind)
    return out


def scale_paper_in_per_ft(scale_note: str) -> Optional[float]:
    """'3/32\" = 1'-0\"' -> 0.09375 paper-inches per foot; None if unparseable."""
    if not scale_note:
        return None
    m = re.search(r"(\d+)\s*/\s*(\d+)\s*\"?\s*=\s*1'", scale_note)
    if m:
        return int(m.group(1)) / int(m.group(2))
    m = re.search(r"(\d*\.?\d+)\s*\"?\s*=\s*1'", scale_note)
    return float(m.group(1)) if m else None


def calibrate_px_per_ft(openings, dims_ft, W, H):
    """px/ft from CLEAN (non-occluded) tagged openings with known schedule dims."""
    xs, ys = [], []
    for o in openings:
        d = dims_ft.get(o.get("visible_tag") or "")
        if not d or o.get("needs_review"):
            continue
        wft, hft, _ = d
        if wft:
            xs.append((o["bbox"][2] - o["bbox"][0]) * W / wft)
        if hft:
            ys.append((o["bbox"][3] - o["bbox"][1]) * H / hft)
    return (statistics.median(xs) if xs else None,
            statistics.median(ys) if ys else None, len(xs), len(ys))


def calibrate_px_per_ft_from_floors(bands, H):
    """px/ft from floor DATUM spacing: pixel gap between floor bands divided by their
    known foot difference. Needs no openings at all, so it works on sparse elevations
    (north/south) where there are too few clean tagged openings to self-calibrate.
    The scale note alone can't give px/ft (we'd also need the raster DPI); the floor
    lines carry a known feet-per-pixel that recovers it directly."""
    pts = []
    for b in bands:
        h = b.get("height_above_first_floor_ft")
        if h is None:
            continue
        yc = ((b["y_top"] + b["y_bottom"]) / 2) * H
        pts.append((h, yc))
    if len(pts) < 2:
        return None
    slopes = []
    for i in range(len(pts)):
        for j in range(i + 1, len(pts)):
            dh = pts[i][0] - pts[j][0]
            if abs(dh) >= 1e-6:
                slopes.append((pts[i][1] - pts[j][1]) / dh)
    return abs(statistics.median(slopes)) if slopes else None


def associate_tags_to_openings(openings, det_tags, bands, x_pad=0.012):
    """Link each deterministic text tag to the opening it labels, returning
    (n_matched, missed_tags).

    Floor-plan tags sit centered on the opening's column but are often drawn just
    BELOW (or above) the box — so strict containment drops them (e.g. east 7th-floor
    short windows whose box ends just above the tag). Instead match by: same floor
    band + tag-x within the opening's x-span + vertical nearness, then greedily
    assign closest-in-x first (one tag per opening). A tagged opening is thus counted
    with its real type instead of falling through to 'untagged' -> unresolved."""
    for o in openings:
        o["visible_tag"] = None
        o["tag_status"] = "untagged"
    pairs = []
    for t in det_tags:
        tx, ty = t["x"], t["y"]
        tband = band_for(bands, ty)
        for o in openings:
            ox0, oy0, ox1, oy1 = o["bbox"]
            oband = band_for(bands, (oy0 + oy1) / 2)
            same_band = tband is not None and oband is not None and tband["name"] == oband["name"]
            x_ok = (ox0 - x_pad) <= tx <= (ox1 + x_pad)
            bh = (oband["y_bottom"] - oband["y_top"]) if oband else 0.1
            y_ok = (oy0 - 0.5 * bh) <= ty <= (oy1 + 0.5 * bh)
            if same_band and x_ok and y_ok:
                pairs.append((abs(tx - (ox0 + ox1) / 2), t, o))
    pairs.sort(key=lambda p: p[0])
    used_t, used_o = set(), set()
    for _, t, o in pairs:
        if id(t) in used_t or id(o) in used_o:
            continue
        o["visible_tag"] = t["tag"]
        o["tag_status"] = "explicit"
        used_t.add(id(t))
        used_o.add(id(o))
    missed = [{"tag": t["tag"], "pos": [t["x"], t["y"]]}
              for t in det_tags if id(t) not in used_t]
    return len(used_t), missed


# ── Overlay ──────────────────────────────────────────────────────────────────
def _font(size: int):
    try:
        return ImageFont.load_default(size=size)
    except Exception:
        return ImageFont.load_default()


def draw_overlay(crop_png: Path, out_png: Path, detections: List[dict]) -> None:
    im = Image.open(crop_png).convert("RGB")
    W, H = im.size
    draw = ImageDraw.Draw(im, "RGBA")
    lw = max(2, W // 650)
    font = _font(max(13, W // 110))
    GREEN, ORANGE, YELLOW = (20, 160, 60), (220, 110, 0), (210, 170, 0)
    for d in detections:
        x0, y0, x1, y1 = (d["bbox"][0] * W, d["bbox"][1] * H, d["bbox"][2] * W, d["bbox"][3] * H)
        if d["needs_review"]:
            c = YELLOW
        elif d["tag_status"] == "explicit":
            c = GREEN
        else:
            c = ORANGE
        draw.rectangle([x0, y0, x1, y1], outline=c + (255,), width=lw)
        lbl = f"{d['n']}:{d['visible_tag']}" if d["visible_tag"] else f"{d['n']}:?"
        draw.text((x0 + 2, y0 + 2), lbl, fill=c, font=font)
    im.save(out_png)


# ── Main ─────────────────────────────────────────────────────────────────────
def main(argv=None, *, cost_tracker: Optional[CostTracker] = None) -> dict:
    """CLI entry, also called in-process by elevation_m3.pipeline.

    cost_tracker: optional parent tracker; every LLM call is mirrored into it.
    """
    ap = argparse.ArgumentParser(description="M3.2 opening detection prototype")
    ap.add_argument("--session", default=DEFAULT_SESSION)
    ap.add_argument("--page", type=int, default=10)
    ap.add_argument("--direction", default="west")
    ap.add_argument("--model", default="gpt-6.1-terra")
    ap.add_argument("--effort", default="high")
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
    m31_path = out_dir / f"m3_1_{args.direction}_result.json"
    if not m31_path.exists():
        m31_path = debug_dir / f"m3_1_{args.direction}_result.json"
    result_path = debug_dir / "extraction_result.json"
    for p in (crop_png, m31_path):
        if not p.exists():
            raise SystemExit(f"Missing input: {p} (run m3_1_elevation.py first)")

    m31 = json.loads(m31_path.read_text())
    bands = [b for b in m31["model_floors"]]
    open_bands = [b for b in bands if b.get("has_openings")]
    det_tags = m31.get("deterministic_tags", [])
    scale = m31.get("scale", "")
    discovered_new_tags = m31.get("discovered_new_tags", [])
    dims_ft = load_catalog_dims_ft(result_path) if result_path.exists() else {}

    im = Image.open(crop_png).convert("RGB")
    W, H = im.size

    config = dataclasses.replace(PDFExtractionConfig.from_settings(), llm_model=args.model)
    cost = stage_tracker(args.session, args.model, cost_tracker)
    client = LangChainLLMClient(config, reasoning_effort=args.effort,
                                stage="m3_2_opening_detection", cost_tracker=cost)
    structured = client.with_structured_output(FloorOpenings)

    print(f"[m3.2] {args.direction} p{args.page}: detecting over {len(open_bands)} "
          f"opening floors, model={args.model} effort={args.effort}")

    raw: List[dict] = []  # detections in elevation-normalized coords (pre-dedup)
    for b in open_bands:
        yt, yb = b["y_top"], b["y_bottom"]
        m = (yb - yt) * MARGIN_FRAC
        cy0, cy1 = max(0.0, yt - m), min(1.0, yb + m)
        strip = im.crop((0, int(cy0 * H), W, int(cy1 * H)))
        uri = "data:image/png;base64," + _png_uri(strip)
        prompt = build_prompt(args.direction, b["name"], scale)
        resp: FloorOpenings = client.invoke_multimodal(structured, prompt, [uri], label=b["name"])
        for o in resp.openings:
            # map strip-normalized bbox → elevation-normalized (x unchanged; full width)
            ex0, ex1 = o.bbox[0], o.bbox[2]
            ey0 = cy0 + o.bbox[1] * (cy1 - cy0)
            ey1 = cy0 + o.bbox[3] * (cy1 - cy0)
            raw.append({
                "bbox": [round(ex0, 4), round(ey0, 4), round(ex1, 4), round(ey1, 4)],
                "object_category": o.object_category,
                "confidence": o.confidence,
                "needs_review": o.needs_review,
                "review_reason": o.review_reason,
                "source_floor": b["name"],
            })
        print(f"   {b['name']:16} -> {len(resp.openings)} openings")

    # ── Dedup across floor-crop overlaps (IoU) ────────────────────────────────
    raw.sort(key=lambda d: (-d["confidence"], center(d["bbox"])[1]))
    kept: List[dict] = []
    for d in raw:
        if any(iou(d["bbox"], k["bbox"]) > IOU_DEDUP for k in kept):
            continue
        kept.append(d)

    # ── Assign floor by center ─────────────────────────────────────────────────
    for d in kept:
        cx, cy = center(d["bbox"])
        band = band_for(bands, cy) or {"name": "UNASSIGNED"}
        d["floor"] = band["name"]
    # deterministic tag association (column-proximity; tolerates a tag drawn just
    # below/above the opening box, so short openings keep their tag and get counted)
    assigned_tag_centers, missed_tags = associate_tags_to_openings(kept, det_tags, bands)

    # order top→bottom, left→right and assign instance ids + display numbers
    kept.sort(key=lambda d: (center(d["bbox"])[1], center(d["bbox"])[0]))
    per_floor_idx: Counter = Counter()
    for i, d in enumerate(kept, 1):
        d["n"] = i
        fk = floor_key(d["floor"])
        per_floor_idx[fk] += 1
        d["instance_id"] = f"{args.direction}_{fk}_{per_floor_idx[fk]:03d}"

    # ── Scale calibration + new-tag size estimation ───────────────────────────
    # PRIMARY = floor-datum spacing: deterministic, drawn from precise datum lines
    # with known foot heights, and robust even on sparse elevations. The drawing's
    # scale is isotropic, so one px/ft serves both axes. Opening-based calibration is
    # only a FALLBACK — it depends on detection box sizes, which are distorted for
    # occluded/elongated balcony windows (north gave a garbage vertical px/ft that way).
    pxft_op_x, pxft_op_y, n_x, n_y = calibrate_px_per_ft(kept, dims_ft, W, H)
    pxft_floor = calibrate_px_per_ft_from_floors(bands, H)
    if pxft_floor:
        pxft_x = pxft_y = pxft_floor
        calib_source = "floor_lines"
    else:
        pxft_x, pxft_y = pxft_op_x, pxft_op_y
        calib_source = "openings" if (n_x or n_y) else None
    paper_in_ft = scale_paper_in_per_ft(scale)
    eff_dpi = round(pxft_x / paper_in_ft, 1) if (pxft_x and paper_in_ft) else None

    # Estimate real size of each NEW tag (not in schedule) from its clean instances.
    discovered_elements = []
    for tag in discovered_new_tags:
        inst = [d for d in kept if d.get("visible_tag") == tag]
        clean = [d for d in inst if not d["needs_review"]] or inst
        ws = [(d["bbox"][2] - d["bbox"][0]) * W / pxft_x for d in clean] if pxft_x else []
        hs = [(d["bbox"][3] - d["bbox"][1]) * H / pxft_y for d in clean] if pxft_y else []
        cats = Counter(d["object_category"] for d in inst)
        discovered_elements.append({
            "tag": tag,
            "kind": cats.most_common(1)[0][0] if cats else "unknown",
            "in_schedule": False,
            "width_est_ft": round(statistics.median(ws), 2) if ws else None,
            "height_est_ft": round(statistics.median(hs), 2) if hs else None,
            "instances_total": len(inst),
            "clean_instances_used": len(clean),
            "source": "estimated_from_elevation",
            "confidence": round(min(1.0, len(clean) / 5), 2),
        })
    if discovered_elements:
        for e in discovered_elements:
            print(f"[m3.2] NEW ELEMENT {e['tag']} ({e['kind']}): est "
                  f"{e['width_est_ft']}ft x {e['height_est_ft']}ft "
                  f"from {e['clean_instances_used']} instance(s) -- NOT in schedule")

    # ── Per-floor summary ──────────────────────────────────────────────────────
    per_floor: Dict[str, Dict] = {}
    for d in kept:
        s = per_floor.setdefault(d["floor"], {"total": 0, "tagged": 0, "untagged": 0,
                                              "windows": 0, "doors": 0, "needs_review": 0})
        s["total"] += 1
        s["tagged" if d["tag_status"] == "explicit" else "untagged"] += 1
        s["windows" if d["object_category"] == "window" else "doors"] += 1
        s["needs_review"] += int(d["needs_review"])

    totals = cost.to_dict()["totals"]
    out = {
        "session_id": args.session, "page": args.page, "direction": args.direction,
        "model": args.model, "reasoning_effort": args.effort, "scale": scale,
        "total_openings": len(kept),
        "tagged_openings": sum(1 for d in kept if d["tag_status"] == "explicit"),
        "untagged_openings": sum(1 for d in kept if d["tag_status"] == "untagged"),
        "needs_review_count": sum(1 for d in kept if d["needs_review"]),
        "per_floor": per_floor,
        "m31_tags_total": len(det_tags),
        "m31_tags_matched_to_an_opening": assigned_tag_centers,
        "m31_tags_without_opening": missed_tags,
        "calibration": {
            "px_per_ft_x": round(pxft_x, 3) if pxft_x else None,
            "px_per_ft_y": round(pxft_y, 3) if pxft_y else None,
            "source": calib_source,
            "px_per_ft_floor_lines": round(pxft_floor, 3) if pxft_floor else None,
            "px_per_ft_openings_x": round(pxft_op_x, 3) if pxft_op_x else None,
            "px_per_ft_openings_y": round(pxft_op_y, 3) if pxft_op_y else None,
            "clean_calib_instances": {"width": n_x, "height": n_y},
            "scale_note": scale,
            "scale_paper_in_per_ft": paper_in_ft,
            "effective_dpi_crosscheck": eff_dpi,
        },
        "discovered_elements": discovered_elements,
        "openings": kept,
        "llm_cost_usd": totals["cost_usd"],
        "llm_time_s": totals.get("duration_s", 0.0),
        "llm_tokens": {k: totals[k] for k in
                       ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens")},
    }
    out_json = out_dir / f"m3_2_{args.direction}_result.json"
    out_json.write_text(json.dumps(out, indent=2))
    out_png = out_dir / f"m3_2_{args.direction}_overlay.png"
    draw_overlay(crop_png, out_png, kept)

    # ── Summary ────────────────────────────────────────────────────────────────
    print(f"[m3.2] detected {out['total_openings']} openings "
          f"({out['tagged_openings']} tagged, {out['untagged_openings']} untagged, "
          f"{out['needs_review_count']} need review); cost=${totals['cost_usd']:.6f}")
    print(f"[m3.2] M3.1 tags matched to an opening: "
          f"{assigned_tag_centers}/{len(det_tags)}"
          + (f"  MISSED: {[m['tag'] for m in missed_tags]}" if missed_tags else ""))
    print("[per-floor]")
    for fname, s in per_floor.items():
        print(f"   {fname:16} total={s['total']:3}  tagged={s['tagged']:3} "
              f"untagged={s['untagged']:3}  win={s['windows']} door={s['doors']} "
              f"review={s['needs_review']}")
    print(f"[written] {out_json}")
    print(f"[written] {out_png}")
    return out


def _png_uri(img: Image.Image) -> str:
    import io
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode()


if __name__ == "__main__":
    main()
