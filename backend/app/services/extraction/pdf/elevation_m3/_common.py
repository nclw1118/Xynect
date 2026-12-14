"""Shared helpers for the M3 elevation stages."""
from __future__ import annotations

from typing import Optional

from app.services.extraction.pdf.cost_tracker import CostTracker


def stage_tracker(session_id: str, model: str, parent: Optional[CostTracker]) -> CostTracker:
    """Per-stage CostTracker whose calls are also mirrored into `parent`.

    Each stage reports its own totals (llm_cost_usd / llm_time_s in its result
    JSON) from the local tracker, while the service-level tracker still sees every
    call immediately — so spend lands in llm_cost.json even if a later stage fails.
    """
    local = CostTracker(session_id=session_id, model=model)
    if parent is not None:
        local_record = local.record

        def record(**kwargs) -> None:
            local_record(**kwargs)
            parent.record(**kwargs)

        local.record = record  # type: ignore[method-assign]
    return local
