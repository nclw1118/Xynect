"""Config for the PDF extraction algorithm. Values come from app settings."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PDFExtractionConfig:
    # Rendering DPIs
    render_dpi: int
    crop_dpi: int
    overlay_dpi: int

    # Crop tuning
    crop_expand_ratio: float
    max_crop_regions_per_page: int
    min_crop_area_ratio: float
    max_crop_area_ratio: float

    # Candidate page selection
    strong_title_threshold: float
    top_native_text_backup_pages: int
    max_candidate_pages_sent_to_llm: int

    # Fast deterministic page routing (pre-analyzer)
    fast_router_enabled: bool

    # Debug
    debug_output_dir: str
    save_debug_artifacts: bool

    # LLM
    openai_api_key: str
    llm_model: str

    # Per-stage reasoning effort (all stages share llm_model).
    project_info_effort: str
    crop_plan_effort: str
    schedule_extract_effort: str
    elevation_crop_plan_effort: str

    # M3 elevation extraction (opt-in; see settings.pdf_elevation_m3_enabled)
    elevation_m3_enabled: bool = False

    # Max concurrent LLM calls per extraction (see settings.pdf_llm_max_concurrency)
    llm_max_concurrency: int = 8
    llm_short_timeout_s: float = 30.0
    llm_extract_timeout_s: float = 120.0
    llm_max_retries: int = 2

    @classmethod
    def from_settings(cls) -> "PDFExtractionConfig":
        from app.core.config import settings

        return cls(
            render_dpi=settings.pdf_render_dpi,
            crop_dpi=settings.pdf_crop_dpi,
            overlay_dpi=settings.pdf_overlay_dpi,
            crop_expand_ratio=settings.pdf_crop_expand_ratio,
            max_crop_regions_per_page=settings.pdf_max_crop_regions_per_page,
            min_crop_area_ratio=settings.pdf_min_crop_area_ratio,
            max_crop_area_ratio=settings.pdf_max_crop_area_ratio,
            strong_title_threshold=settings.pdf_strong_title_threshold,
            top_native_text_backup_pages=settings.pdf_top_native_text_backup_pages,
            max_candidate_pages_sent_to_llm=settings.pdf_max_candidate_pages_sent_to_llm,
            fast_router_enabled=settings.pdf_fast_router_enabled,
            debug_output_dir=settings.pdf_debug_output_dir,
            save_debug_artifacts=settings.pdf_save_debug_artifacts,
            openai_api_key=settings.openai_api_key,
            llm_model=settings.llm_model,
            project_info_effort=settings.pdf_project_info_reasoning_effort,
            crop_plan_effort=settings.pdf_crop_plan_reasoning_effort,
            schedule_extract_effort=settings.pdf_schedule_extract_reasoning_effort,
            elevation_crop_plan_effort=settings.pdf_elevation_crop_plan_reasoning_effort,
            elevation_m3_enabled=settings.pdf_elevation_m3_enabled,
            llm_max_concurrency=settings.pdf_llm_max_concurrency,
            llm_short_timeout_s=settings.pdf_llm_short_timeout_s,
            llm_extract_timeout_s=settings.pdf_llm_extract_timeout_s,
            llm_max_retries=settings.pdf_llm_max_retries,
        )
